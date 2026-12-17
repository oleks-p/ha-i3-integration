"""The MQTT transport on its own, against the harness's mocked broker."""
from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.exceptions import ConfigEntryNotReady
from pytest_homeassistant_custom_component.common import async_fire_mqtt_message

from custom_components.i3_atom.transport import Message
from custom_components.i3_atom.transport_mqtt import MqttTransport

EVENT = "/devices/i3/events/A1B2/out/9/value"
COMMAND = "/devices/i3/commands/A1B2/out/9/set"


async def test_subscribe_delivers_decoded_payload(hass, mqtt_mock):
    transport = MqttTransport(hass, "i3")
    await transport.async_start()
    seen: list[Message] = []
    await transport.async_subscribe(EVENT, seen.append)
    async_fire_mqtt_message(hass, EVENT, b" 1\n")
    await hass.async_block_till_done()
    assert seen == [Message(EVENT, "1")]


async def test_publish_is_qos0_not_retained(hass, mqtt_mock):
    transport = MqttTransport(hass, "i3")
    await transport.async_start()
    await transport.async_publish(COMMAND, "1")
    assert mqtt_mock.async_publish.call_args.args == (COMMAND, "1", 0, False)


async def test_start_without_mqtt_is_not_ready(hass):
    transport = MqttTransport(hass, "i3")
    with patch("custom_components.i3_atom.transport_mqtt.mqtt.async_wait_for_mqtt_client",
               return_value=False):
        with pytest.raises(ConfigEntryNotReady):
            await transport.async_start()


async def test_connection_callback_fires_on_status_change(hass, mqtt_mock):
    transport = MqttTransport(hass, "i3")
    await transport.async_start()
    seen: list[bool] = []
    captured = {}

    def fake_subscribe(_hass, cb):
        captured["cb"] = cb
        return lambda: None

    with patch("custom_components.i3_atom.transport_mqtt.mqtt.async_subscribe_connection_status",
               side_effect=fake_subscribe):
        transport.on_connection(seen.append)
    captured["cb"](True)
    assert seen == [True]


@pytest.mark.parametrize("mqtt_config_entry_options", [{"birth_message": {}, "discovery": False}])
async def test_discovery_off_means_no_prefix(hass, mqtt_mock):
    assert MqttTransport(hass, "i3").discovery_prefix() is None


@pytest.mark.parametrize("mqtt_config_entry_options",
                         [{"birth_message": {}, "discovery": True, "discovery_prefix": "hvacpro"}])
async def test_a_custom_prefix_is_home_assistants_own(hass, mqtt_mock):
    assert MqttTransport(hass, "i3").discovery_prefix() == "hvacpro"
