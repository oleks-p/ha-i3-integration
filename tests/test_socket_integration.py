"""The integration running against a controller's local socket.

The same behaviours as over MQTT, through the real socket transport and a fake
controller that speaks the local protocol.
"""
from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.i3_atom import transport_socket
from custom_components.i3_atom.const import (
    CONF_CERT_PATH,
    CONF_HOST,
    CONF_KEY_PATH,
    CONF_PORT,
    CONF_TRANSPORT,
    DOMAIN,
    TRANSPORT_SOCKET,
)
from tests.test_integration import ONLINE, RELAY, _conf

ROOT = "/devices/socket"


@pytest.fixture(autouse=True)
def quick_backoff(monkeypatch):
    monkeypatch.setattr(transport_socket, "BACKOFF_MIN", 0.01)
    monkeypatch.setattr(transport_socket, "BACKOFF_MAX", 0.05)
    monkeypatch.setattr(transport_socket, "START_GRACE", 0.2)


@pytest.fixture
async def setup_socket(hass, fake_controller, clock):
    entries = []

    async def _setup(conf: dict):
        entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data={
            CONF_TRANSPORT: TRANSPORT_SOCKET, CONF_HOST: "127.0.0.1",
            CONF_PORT: fake_controller.port,
            CONF_CERT_PATH: fake_controller.cert_path, CONF_KEY_PATH: fake_controller.key_path})
        entry.add_to_hass(hass)
        entries.append(entry)
        assert await async_setup_component(hass, DOMAIN, {DOMAIN: conf})
        await hass.async_block_till_done()
        return entry

    yield _setup
    for entry in entries:
        await hass.config_entries.async_unload(entry.entry_id)


async def _until(hass, predicate, timeout: float = 10.0) -> None:
    async with asyncio.timeout(timeout):
        while True:
            await hass.async_block_till_done()
            if predicate():
                return
            await asyncio.sleep(0.02)


async def _send(controller, point: str, payload) -> None:
    await controller.send(json.dumps(
        {"topic": f"{ROOT}/events/{point}", "payload": payload}).encode())


async def test_a_light_follows_a_value_from_the_socket(hass, setup_socket, fake_controller):
    await setup_socket(_conf(RELAY))
    await _send(fake_controller, "A1B2/out/9/value", "1")
    await _until(hass, lambda: hass.states.get("light.hall_sconce").state == STATE_ON)
    await _send(fake_controller, "A1B2/out/9/value", "0")
    await _until(hass, lambda: hass.states.get("light.hall_sconce").state == STATE_OFF)


async def test_a_command_is_sent_to_the_socket(hass, setup_socket, fake_controller):
    await setup_socket(_conf(RELAY))
    await _send(fake_controller, "A1B2/out/9/value", "0")
    await _until(hass, lambda: hass.states.get("light.hall_sconce").state == STATE_OFF)
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": "light.hall_sconce"}, blocking=True)
    await _until(hass, lambda: fake_controller.received)
    assert json.loads(fake_controller.received[0]) == {
        "topic": f"{ROOT}/commands/A1B2/out/9/set", "payload": "1"}


async def test_a_heartbeat_over_the_socket_keeps_the_controller_live(
    hass, setup_socket, fake_controller, clock
):
    entry = await setup_socket(_conf(RELAY, ONLINE))
    health = entry.runtime_data.controllers["A1B2"]
    # A controller never heard from reads as live, so wait for the beat itself.
    await _send(fake_controller, "A1B2/system/1/uptime", "500")
    await _until(hass, lambda: health.last_seen is not None)

    clock.advance(241)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await _until(hass, lambda: hass.states.get("light.hall_sconce").state == STATE_UNAVAILABLE)

    await _send(fake_controller, "A1B2/system/1/uptime", "741")
    await _until(hass, lambda: hass.states.get("light.hall_sconce").state != STATE_UNAVAILABLE)
    assert hass.states.get("binary_sensor.i3_a1b2_online").state == STATE_ON


async def test_a_snapshot_after_reconnect_refreshes_state(hass, setup_socket, fake_controller):
    await setup_socket(_conf(RELAY))
    await _send(fake_controller, "A1B2/out/9/value", "1")
    await _until(hass, lambda: hass.states.get("light.hall_sconce").state == STATE_ON)

    await fake_controller.drop()
    await _until(hass, lambda: fake_controller.connections == 2)
    await _send(fake_controller, "A1B2/out/9/value", "0")
    await _until(hass, lambda: hass.states.get("light.hall_sconce").state == STATE_OFF)
