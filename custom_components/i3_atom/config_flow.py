"""The config entry: which transport reaches the controllers, and how.

The entity list is YAML and stays there: it is long, often generated, and a
form is the wrong place to edit it. What the entry holds is only how to reach
the controllers - MQTT through Home Assistant's own integration (nothing more
to say), or the controller's local socket (a host and a client certificate).

The certificate is never typed as a path. Either Home Assistant makes one and
enrolls it on the controller over Bluetooth (where it has an adapter), or one
is uploaded. Either way it is stored privately by this integration and the
entry remembers where.

Adding the integration needs the `i3_atom:` block to exist already, since an
entry without one has nothing to load.
"""
from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any

import voluptuous as vol
from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigFlow, ConfigFlowResult
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.selector import (
    FileSelector,
    FileSelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from . import DATA_YAML
from .ble import SERVICE, BleError, KeyLimit, PinRefused, enroll_over_ble, new_uuid
from .certs import CertError, generate_pair, remove_pair, store_pair, validate_pair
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

#: Fields that carry an upload's id for the length of the form. Never stored.
CONF_CERT_FILE = "cert_file"
CONF_KEY_FILE = "key_file"
CONF_BLE_ADDRESS = "ble_address"
CONF_PIN = "pin"
CONF_KEY_NAME = "name"
DEFAULT_KEY_NAME = "Home Assistant"

_FILES = FileSelector(FileSelectorConfig(accept=".pem,.crt,.cer,.key"))


# ── Bluetooth, as far as setting up needs it ───────────────────────────────

def _bluetooth_scanners(hass: HomeAssistant) -> int:
    """How many Bluetooth adapters or proxies Home Assistant can connect through."""
    if "bluetooth" not in hass.config.components:
        return 0
    from homeassistant.components import bluetooth
    try:
        return bluetooth.async_scanner_count(hass, connectable=True)
    except Exception:                           # noqa: BLE001 - absent is not an error here
        return 0


def _ble_devices(hass: HomeAssistant) -> list[tuple[str, str]]:
    """The controllers in range: (address, label), strongest first."""
    from homeassistant.components import bluetooth
    found = [i for i in bluetooth.async_discovered_service_info(hass, connectable=True)
             if SERVICE in [u.lower() for u in i.service_uuids]]
    found.sort(key=lambda i: i.rssi, reverse=True)
    return [(i.address, f"{i.address} ({i.rssi} dBm)") for i in found]


@contextlib.asynccontextmanager
async def _ble_connect(hass: HomeAssistant, address: str) -> AsyncIterator[Any]:
    """A connected Bluetooth client for the controller at `address`."""
    from bleak.exc import BleakError
    from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
    from homeassistant.components import bluetooth

    device = bluetooth.async_ble_device_from_address(hass, address, connectable=True)
    if device is None:
        raise BleError("the controller is not in range")
    try:
        client = await establish_connection(
            BleakClientWithServiceCache, device, "i3 Atom", max_attempts=3)
    except BleakError as exc:
        raise BleError(f"could not connect: {exc}") from exc
    try:
        yield client
    finally:
        with contextlib.suppress(Exception):
            await client.disconnect()


# ── the forms ───────────────────────────────────────────────────────────────

def _transport_schema(default: str) -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_TRANSPORT, default=default): SelectSelector(
            SelectSelectorConfig(
                options=[TRANSPORT_MQTT, TRANSPORT_SOCKET],
                translation_key=CONF_TRANSPORT,
                mode=SelectSelectorMode.LIST)),
    })


def _address_fields(defaults: dict[str, Any]) -> dict:
    return {
        vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, vol.UNDEFINED)): cv.string,
        vol.Required(CONF_PORT, default=defaults.get(CONF_PORT, DEFAULT_SOCKET_PORT)): cv.port,
    }


def _upload_schema(defaults: dict[str, Any], have_pair: bool) -> vol.Schema:
    """With a certificate already stored, uploading is optional: leaving both
    empty keeps it."""
    marker = vol.Optional if have_pair else vol.Required
    return vol.Schema({
        **_address_fields(defaults),
        marker(CONF_CERT_FILE): _FILES,
        marker(CONF_KEY_FILE): _FILES,
    })


def _enroll_schema(defaults: dict[str, Any], devices: list[tuple[str, str]]) -> vol.Schema:
    return vol.Schema({
        **_address_fields(defaults),
        vol.Required(CONF_BLE_ADDRESS, default=devices[0][0] if devices else vol.UNDEFINED):
            SelectSelector(SelectSelectorConfig(
                options=[SelectOptionDict(value=a, label=label) for a, label in devices],
                mode=SelectSelectorMode.DROPDOWN)),
        vol.Required(CONF_PIN): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        vol.Required(CONF_KEY_NAME, default=DEFAULT_KEY_NAME): cv.string,
    })


def _verify_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(_address_fields(defaults))


def _read_uploads(hass, cert_id: str, key_id: str) -> tuple[bytes, bytes]:
    with process_uploaded_file(hass, cert_id) as cert, process_uploaded_file(hass, key_id) as key:
        return cert.read_bytes(), key.read_bytes()


class I3AtomConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._discovered: dict[str, Any] = {}
        #: A pair that is already on the controller but not yet in an entry.
        self._pending: tuple[str, str] | None = None
        #: The certificate being enrolled, kept from before it is sent: a lost
        #: reply does not mean it did not land, and the next attempt must offer
        #: the same one under the same id rather than take another slot.
        self._attempt: dict[str, Any] | None = None
        self._busy = False                      # an enrollment is in flight
        self._removed = False                   # the dialog was closed

    # ── how the flow starts ────────────────────────────────────────────────

    async def async_step_integration_discovery(
        self, discovery_info: dict[str, Any]
    ) -> ConfigFlowResult:
        """The offer made when a YAML block has no entry: go straight to the choice."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        return await self.async_step_user()

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo) -> ConfigFlowResult:
        """A controller announced itself on the network: take its address."""
        if not self.hass.data.get(DATA_YAML):
            return self.async_abort(reason="yaml_missing")
        await self.async_set_unique_id(DOMAIN, raise_on_progress=False)
        self._abort_if_unique_id_configured()
        self._discovered = {CONF_HOST: str(discovery_info.ip_address),
                            CONF_PORT: discovery_info.port or DEFAULT_SOCKET_PORT}
        self.context["title_placeholders"] = {"host": self._discovered[CONF_HOST]}
        return await self.async_step_discovery_confirm()

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="discovery_confirm",
                description_placeholders={"host": self._discovered[CONF_HOST]})
        return await self.async_step_socket()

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
        return self._finish({CONF_TRANSPORT: TRANSPORT_MQTT}, self._existing())

    # ── the local connection: enroll, or upload ────────────────────────────

    async def async_step_socket(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Where a certificate comes from. Without Bluetooth there is no choice."""
        if _bluetooth_scanners(self.hass):
            return self.async_show_menu(step_id="socket", menu_options=["enroll", "upload"])
        return await self.async_step_upload()

    def _existing(self) -> dict[str, Any]:
        return (dict(self._get_reconfigure_entry().data)
                if self.source == SOURCE_RECONFIGURE else {})

    async def async_step_upload(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        existing = self._existing()
        have_pair = bool(existing.get(CONF_CERT_PATH) and existing.get(CONF_KEY_PATH))
        errors: dict[str, str] = {}
        if user_input is not None:
            errors, data = await self._connect(user_input, existing, have_pair)
            if not errors:
                return self._finish(data, existing)
        return self.async_show_form(
            step_id="upload", errors=errors,
            data_schema=_upload_schema(user_input or {**existing, **self._discovered}, have_pair))

    async def async_step_enroll(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        devices = _ble_devices(self.hass)
        defaults = {**self._existing(), **self._discovered}
        errors: dict[str, str] = {}
        if user_input is None and not devices:
            errors["base"] = "no_controller_in_range"
        if user_input is not None:
            if self._busy:
                # Nothing stops a second submission reaching a step that is
                # still waiting on Bluetooth, and it would enroll twice.
                return self.async_show_form(
                    step_id="enroll", errors={"base": "busy"},
                    data_schema=_enroll_schema(user_input, devices))
            self._busy = True
            try:
                errors = await self._enroll(user_input)
                if not errors:
                    return await self._verified(user_input)
            finally:
                self._busy = False
        return self.async_show_form(
            step_id="enroll", errors=errors,
            data_schema=_enroll_schema(user_input or defaults, devices))

    async def _enroll(self, conn: dict[str, Any]) -> dict[str, str]:
        """Make a pair here, put its certificate on the controller, keep the pair.

        The PIN is passed through and never stored or logged. A refused PIN is
        reported and not retried. The pair is kept from before the certificate
        is sent until it is stored, so that an attempt that fails ambiguously
        (the reply lost, the link dropped) is repeated with the SAME certificate
        and id, which a controller that did take it recognizes.
        """
        if self._attempt is None:
            cert_pem, key_pem = await self.hass.async_add_executor_job(generate_pair)
            self._attempt = {"cert": cert_pem, "key": key_pem, "uuid": new_uuid()}
        attempt = self._attempt
        try:
            async with _ble_connect(self.hass, conn[CONF_BLE_ADDRESS]) as client:
                await enroll_over_ble(client, conn[CONF_PIN], conn[CONF_KEY_NAME],
                                      attempt["cert"].decode(), uuid=attempt["uuid"])
        except (PinRefused, KeyLimit) as err:
            self._attempt = None                # it never got as far as enrolling
            return {"base": "pin_refused" if isinstance(err, PinRefused) else "key_limit"}
        except (BleError, TimeoutError, OSError):
            _LOGGER.debug("enrollment over Bluetooth failed", exc_info=True)
            return {"base": "ble_failed"}
        except Exception:                       # noqa: BLE001 - a form, not a traceback
            _LOGGER.exception("enrollment over Bluetooth failed unexpectedly")
            return {"base": "unknown"}
        try:
            paths = await self.hass.async_add_executor_job(
                store_pair, self.hass.config.config_dir, attempt["cert"], attempt["key"])
        except OSError:
            _LOGGER.exception("the enrolled certificate could not be stored")
            return {"base": "store_failed"}     # kept: the next attempt finds it listed
        self._attempt = None
        await self._unless_closed(paths)
        self._pending = paths
        return {}

    async def _unless_closed(self, paths: tuple[str, str] | None = None) -> None:
        """After anything that waited: if the dialog was closed meanwhile, take
        back what was stored for it and stop. Home Assistant has already
        removed the flow, so nothing else will."""
        if self._removed:
            if paths:
                await self.hass.async_add_executor_job(
                    remove_pair, self.hass.config.config_dir, list(paths))
            raise AbortFlow("flow_removed")

    async def _verified(self, conn: dict[str, Any]) -> ConfigFlowResult:
        """Test the connection with the pair just enrolled, and finish."""
        problem = await self._check(conn[CONF_HOST], conn[CONF_PORT], *self._pending)
        await self._unless_closed(self._pending)
        if problem:
            return self.async_show_form(
                step_id="verify", errors=problem, data_schema=_verify_schema(conn))
        return self._finish_pending(conn)

    async def async_step_verify(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The certificate is on the controller; only the connection is in doubt.

        Asking again here and not enrolling again matters: every enrollment
        takes one of the controller's few slots.
        """
        if user_input is None:
            return self.async_show_form(
                step_id="verify", data_schema=_verify_schema({**self._existing(), **self._discovered}))
        problem = await self._check(user_input[CONF_HOST], user_input[CONF_PORT], *self._pending)
        await self._unless_closed(self._pending)
        if problem:
            return self.async_show_form(
                step_id="verify", errors=problem, data_schema=_verify_schema(user_input))
        return self._finish_pending(user_input)

    def _finish_pending(self, conn: dict[str, Any]) -> ConfigFlowResult:
        paths, self._pending = self._pending, None
        return self._finish({CONF_TRANSPORT: TRANSPORT_SOCKET, CONF_HOST: conn[CONF_HOST],
                             CONF_PORT: conn[CONF_PORT], CONF_CERT_PATH: paths[0],
                             CONF_KEY_PATH: paths[1]}, self._existing())

    @callback
    def async_remove(self) -> None:
        """A flow that ends without an entry takes its stored certificate with it.

        Called when any flow is removed, finished ones too; a finished flow has
        already handed its pair to the entry and cleared `_pending`.
        """
        self._removed = True
        if self._pending:
            self._forget(list(self._pending))

    def _forget(self, paths: list[str]) -> None:
        """Delete stored files in the background, as a tracked task."""
        async def remove() -> None:
            await self.hass.async_add_executor_job(
                remove_pair, self.hass.config.config_dir, paths)

        self.hass.async_create_task(remove())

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
                return {"base": "unreadable_certificate"
                        if err.reason == "unreadable" else err.reason}, {}
            except (OSError, ValueError):
                return {"base": "unreadable_certificate"}, {}
            stored = await self.hass.async_add_executor_job(
                store_pair, self.hass.config.config_dir, cert_pem, key_pem)
            await self._unless_closed(stored)
            paths = stored
        elif cert_id or key_id or not have_pair:
            return {"base": "both_files"}, {}
        else:
            paths = (existing[CONF_CERT_PATH], existing[CONF_KEY_PATH])
        problem = await self._check(conn[CONF_HOST], conn[CONF_PORT], *paths)
        await self._unless_closed(stored)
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

    def _finish(
        self, data: dict[str, Any], existing: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self.source == SOURCE_RECONFIGURE:
            old = [existing.get(CONF_CERT_PATH), existing.get(CONF_KEY_PATH)] if existing else []
            replaced = [p for p in old if p and p not in (data.get(CONF_CERT_PATH),
                                                          data.get(CONF_KEY_PATH))]
            if replaced:
                self._forget(replaced)
            return self.async_update_reload_and_abort(
                self._get_reconfigure_entry(), data=data, reason="reconfigure_successful")
        return self.async_create_entry(title="i3 Atom", data=data)
