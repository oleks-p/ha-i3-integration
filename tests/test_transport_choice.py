"""Which transport an entry uses, and what that does to what is loaded."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntryState
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.i3_atom import _build_transport
from custom_components.i3_atom.const import (
    CONF_CERT_PATH,
    CONF_HOST,
    CONF_KEY_PATH,
    CONF_PORT,
    CONF_TRANSPORT,
    DOMAIN,
    TRANSPORT_SOCKET,
)
from custom_components.i3_atom.transport_mqtt import MqttTransport
from custom_components.i3_atom.transport_socket import SocketTransport
from tests.test_integration import RELAY, _conf


async def test_an_entry_made_before_there_was_a_choice_is_mqtt(hass, mqtt_mock, clock):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data={})
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {DOMAIN: _conf(RELAY)})
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert isinstance(entry.runtime_data.transport, MqttTransport)


async def test_the_integration_loads_without_the_mqtt_integration(hass, fake_transport):
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=DOMAIN,
        data={CONF_TRANSPORT: TRANSPORT_SOCKET, CONF_HOST: "192.0.2.10"})
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {DOMAIN: _conf(RELAY)})
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert "mqtt" not in hass.config.components
    assert fake_transport.started
    assert "/devices/socket/events/A1B2/out/9/value" in fake_transport.subscriptions


async def test_a_socket_entry_builds_a_socket_transport(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={
        CONF_TRANSPORT: TRANSPORT_SOCKET, CONF_HOST: "192.0.2.10", CONF_PORT: 12345,
        CONF_CERT_PATH: "/config/i3/client.pem", CONF_KEY_PATH: "/config/i3/client.key"})
    transport = _build_transport(hass, entry, _conf(RELAY))
    assert isinstance(transport, SocketTransport)
    assert transport.client_id == "socket"


async def test_a_setup_that_fails_after_the_transport_started_lets_go_of_it(
    hass, fake_transport, monkeypatch
):
    """A socket left open holds one of the controller's few certificate slots."""
    async def boom(self):
        raise RuntimeError("the hub failed to start")

    monkeypatch.setattr("custom_components.i3_atom.Hub.async_start", boom)
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN,
                            data={CONF_TRANSPORT: TRANSPORT_SOCKET, CONF_HOST: "192.0.2.10"})
    entry.add_to_hass(hass)
    await async_setup_component(hass, DOMAIN, {DOMAIN: _conf(RELAY)})
    await hass.async_block_till_done()
    assert fake_transport.started and fake_transport.stopped
