"""The controller reached through Home Assistant's MQTT integration."""
from __future__ import annotations

from collections.abc import Callable

from homeassistant.components import mqtt
from homeassistant.components.mqtt.const import (
    CONF_DISCOVERY_PREFIX,
    DEFAULT_DISCOVERY,
    DEFAULT_PREFIX,
)
from homeassistant.const import CONF_DISCOVERY
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady

from .transport import Message, as_text


class MqttTransport:
    def __init__(self, hass: HomeAssistant, client_id: str) -> None:
        self.hass = hass
        self.client_id = client_id

    async def async_start(self) -> None:
        if not await mqtt.async_wait_for_mqtt_client(self.hass):
            raise ConfigEntryNotReady("the MQTT integration is not available")

    async def async_stop(self) -> None:
        """Nothing to close: the MQTT integration owns the connection."""

    @property
    def connected(self) -> bool:
        return mqtt.is_connected(self.hass)

    async def async_subscribe(
        self, topic: str, callback: Callable[[Message], None]
    ) -> CALLBACK_TYPE:
        return await self.async_subscribe_raw(topic, callback, qos=0)

    async def async_publish(self, topic: str, payload: str) -> None:
        await self.async_publish_raw(topic, payload, qos=0, retain=False)

    def on_connection(self, callback: Callable[[bool], None]) -> CALLBACK_TYPE:
        return mqtt.async_subscribe_connection_status(self.hass, callback)

    # ── what only MQTT has: quality of service, retained messages, discovery ──

    async def async_subscribe_raw(
        self, topic: str, handler: Callable[[Message], None], qos: int
    ) -> CALLBACK_TYPE:
        @callback
        def handle(msg) -> None:
            handler(Message(msg.topic, as_text(msg.payload)))

        return await mqtt.async_subscribe(self.hass, topic, handle, qos=qos)

    async def async_publish_raw(
        self, topic: str, payload: str, qos: int, retain: bool
    ) -> None:
        await mqtt.async_publish(self.hass, topic, payload, qos=qos, retain=retain)

    def discovery_prefix(self) -> str | None:
        """Where Home Assistant's own MQTT integration listens for discovery.

        None when it consumes none, or is not set up: nothing can then be
        duplicated. Read when called; after changing the MQTT integration's
        discovery settings, reload this integration too.
        """
        entries = self.hass.config_entries.async_entries(mqtt.DOMAIN)
        if not entries:
            return None
        conf = {**entries[0].data, **entries[0].options}
        if not conf.get(CONF_DISCOVERY, DEFAULT_DISCOVERY):
            return None
        return conf.get(CONF_DISCOVERY_PREFIX, DEFAULT_PREFIX)
