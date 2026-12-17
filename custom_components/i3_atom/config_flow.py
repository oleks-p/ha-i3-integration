"""The config entry: which transport reaches the controllers, and how.

The entity list is YAML and stays there: it is long, often generated, and a
form is the wrong place to edit it. What the entry holds is only how to reach
the controllers - MQTT through Home Assistant's own integration (nothing more
to say), or the controller's local socket (a host and a client certificate).

Adding the integration needs the `i3_atom:` block to exist already, since an
entry without one has nothing to load.
"""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigFlow, ConfigFlowResult
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.selector import (
    FileSelector,
    FileSelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from . import DATA_YAML
from .certs import CertError, remove_pair, store_pair, validate_pair
from .const import (
    CONF_CERT_PATH,
    CONF_HOST,
    CONF_KEY_PATH,
    CONF_PORT,
    CONF_TRANSPORT,
    DEFAULT_SOCKET_PORT,
    DOMAIN,
    TRANSPORT_MQTT,
    TRANSPORT_SOCKET,
)
from .transport_socket import SocketCheckError, check_socket

_LOGGER = logging.getLogger(__name__)


def _transport_schema(default: str) -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_TRANSPORT, default=default): SelectSelector(
            SelectSelectorConfig(
                options=[TRANSPORT_MQTT, TRANSPORT_SOCKET],
                translation_key=CONF_TRANSPORT,
                mode=SelectSelectorMode.LIST)),
    })


#: Fields that carry an upload's id for the length of the form. Never stored.
CONF_CERT_FILE = "cert_file"
CONF_KEY_FILE = "key_file"

_FILES = FileSelector(FileSelectorConfig(accept=".pem,.crt,.cer,.key"))


def _socket_schema(defaults: dict[str, Any], have_pair: bool) -> vol.Schema:
    """The connection form. With a certificate already stored, uploading is
    optional: leaving both empty keeps it."""
    marker = vol.Optional if have_pair else vol.Required
    return vol.Schema({
        vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, vol.UNDEFINED)): cv.string,
        vol.Required(CONF_PORT, default=defaults.get(CONF_PORT, DEFAULT_SOCKET_PORT)): cv.port,
        marker(CONF_CERT_FILE): _FILES,
        marker(CONF_KEY_FILE): _FILES,
    })


def _read_uploads(hass, cert_id: str, key_id: str) -> tuple[bytes, bytes]:
    with process_uploaded_file(hass, cert_id) as cert, process_uploaded_file(hass, key_id) as key:
        return cert.read_bytes(), key.read_bytes()


class I3AtomConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_integration_discovery(
        self, discovery_info: dict[str, Any]
    ) -> ConfigFlowResult:
        """The offer made when a YAML block has no entry: go straight to the choice."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        return await self.async_step_user()

    # ── first setup ────────────────────────────────────────────────────────

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if not self.hass.data.get(DATA_YAML):
            return self.async_abort(reason="yaml_missing")
        # Not raise_on_progress: the offer above is the same setup, and finishing
        # either closes the other.
        await self.async_set_unique_id(DOMAIN, raise_on_progress=False)
        self._abort_if_unique_id_configured()
        return await self._choose("user", user_input, TRANSPORT_MQTT)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        current = self._get_reconfigure_entry().data
        return await self._choose(
            "reconfigure", user_input, current.get(CONF_TRANSPORT, TRANSPORT_MQTT))

    async def _choose(
        self, step_id: str, user_input: dict[str, Any] | None, default: str
    ) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(step_id=step_id, data_schema=_transport_schema(default))
        if user_input[CONF_TRANSPORT] == TRANSPORT_SOCKET:
            return await self.async_step_socket()
        if not self.hass.config_entries.async_entries("mqtt"):
            # An entry for a transport that cannot start would only sit retrying.
            return self.async_show_form(
                step_id=step_id, data_schema=_transport_schema(TRANSPORT_MQTT),
                errors={"base": "mqtt_missing"})
        return self._finish({CONF_TRANSPORT: TRANSPORT_MQTT})

    async def async_step_socket(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        existing = (dict(self._get_reconfigure_entry().data)
                    if self.source == SOURCE_RECONFIGURE else {})
        have_pair = bool(existing.get(CONF_CERT_PATH) and existing.get(CONF_KEY_PATH))
        errors: dict[str, str] = {}
        if user_input is not None:
            errors, data = await self._connect(user_input, existing, have_pair)
            if not errors:
                return self._finish(data, existing)
        return self.async_show_form(
            step_id="socket", errors=errors,
            data_schema=_socket_schema(user_input or existing, have_pair))

    async def _connect(
        self, conn: dict[str, Any], existing: dict[str, Any], have_pair: bool
    ) -> tuple[dict[str, str], dict[str, Any]]:
        """Settle which certificate to use, then prove it connects.

        A certificate uploaded here is stored before the test and removed again
        if the test fails, so a failed attempt leaves nothing behind.
        """
        cert_id, key_id = conn.get(CONF_CERT_FILE), conn.get(CONF_KEY_FILE)
        stored: tuple[str, str] | None = None
        if cert_id and key_id:
            try:
                cert_pem, key_pem = await self.hass.async_add_executor_job(
                    _read_uploads, self.hass, cert_id, key_id)
                validate_pair(cert_pem, key_pem)
            except CertError as err:
                return {"base": f"{err.reason}_certificate"
                        if err.reason == "unreadable" else err.reason}, {}
            except (OSError, ValueError):
                return {"base": "unreadable_certificate"}, {}
            stored = await self.hass.async_add_executor_job(
                store_pair, self.hass.config.config_dir, cert_pem, key_pem)
            paths = stored
        elif cert_id or key_id or not have_pair:
            return {"base": "both_files"}, {}
        else:
            paths = (existing[CONF_CERT_PATH], existing[CONF_KEY_PATH])
        problem = await self._check(conn[CONF_HOST], conn[CONF_PORT], *paths)
        if problem:
            if stored:
                await self.hass.async_add_executor_job(
                    remove_pair, self.hass.config.config_dir, list(stored))
            return problem, {}
        return {}, {CONF_TRANSPORT: TRANSPORT_SOCKET, CONF_HOST: conn[CONF_HOST],
                    CONF_PORT: conn[CONF_PORT], CONF_CERT_PATH: paths[0],
                    CONF_KEY_PATH: paths[1]}

    async def _check(self, host: str, port: int, cert: str, key: str) -> dict[str, str]:
        try:
            await check_socket(host, port, cert, key)
        except SocketCheckError as err:
            return {"base": err.reason}
        except Exception:                       # noqa: BLE001 - a form, not a traceback
            _LOGGER.exception("checking the controller failed unexpectedly")
            return {"base": "unknown"}
        return {}

    def _finish(self, data: dict[str, Any], existing: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self.source == SOURCE_RECONFIGURE:
            old = [existing.get(CONF_CERT_PATH), existing.get(CONF_KEY_PATH)] if existing else []
            replaced = [p for p in old if p and p not in (data.get(CONF_CERT_PATH),
                                                          data.get(CONF_KEY_PATH))]
            if replaced:
                self.hass.async_add_executor_job(
                    remove_pair, self.hass.config.config_dir, replaced)
            return self.async_update_reload_and_abort(
                self._get_reconfigure_entry(), data=data, reason="reconfigure_successful")
        return self.async_create_entry(title="i3 Atom", data=data)
