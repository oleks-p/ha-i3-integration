"""The config entry: which transport reaches the controllers, and how.

The entity list is YAML and stays there: it is long, often generated, and a
form is the wrong place to edit it. What the entry holds is only how to reach
the controllers - MQTT through Home Assistant's own integration (nothing more
to say), or the controller's local socket (a host and a client certificate).

Adding the integration needs the `i3_atom:` block to exist already, since an
entry without one has nothing to load.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigFlow, ConfigFlowResult
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from . import DATA_YAML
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


def _socket_schema(current: dict[str, Any]) -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_HOST, default=current.get(CONF_HOST, vol.UNDEFINED)): cv.string,
        vol.Required(CONF_PORT, default=current.get(CONF_PORT, DEFAULT_SOCKET_PORT)): cv.port,
        vol.Required(CONF_CERT_PATH, default=current.get(CONF_CERT_PATH, vol.UNDEFINED)): cv.string,
        vol.Required(CONF_KEY_PATH, default=current.get(CONF_KEY_PATH, vol.UNDEFINED)): cv.string,
    })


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
        current = (self._get_reconfigure_entry().data
                   if self.source == SOURCE_RECONFIGURE else {})
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = await self._check(user_input)
            if not errors:
                return self._finish({CONF_TRANSPORT: TRANSPORT_SOCKET, **user_input})
            current = user_input
        return self.async_show_form(
            step_id="socket", data_schema=_socket_schema(current), errors=errors)

    async def _check(self, conn: dict[str, Any]) -> dict[str, str]:
        files = (conn[CONF_CERT_PATH], conn[CONF_KEY_PATH])
        found = await asyncio.gather(
            *(self.hass.async_add_executor_job(os.path.isfile, path) for path in files))
        if not all(found):
            return {"base": "file_not_found"}
        try:
            await check_socket(conn[CONF_HOST], conn[CONF_PORT], *files)
        except SocketCheckError as err:
            return {"base": err.reason}
        except Exception:                       # noqa: BLE001 - a form, not a traceback
            _LOGGER.exception("checking the controller failed unexpectedly")
            return {"base": "unknown"}
        return {}

    def _finish(self, data: dict[str, Any]) -> ConfigFlowResult:
        if self.source == SOURCE_RECONFIGURE:
            return self.async_update_reload_and_abort(
                self._get_reconfigure_entry(), data=data, reason="reconfigure_successful")
        return self.async_create_entry(title="i3 Atom", data=data)
