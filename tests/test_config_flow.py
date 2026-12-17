"""Choosing the transport when the integration is first set up, and later."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.setup import async_setup_component

from custom_components.i3_atom.const import (
    CONF_CERT_PATH,
    CONF_HOST,
    CONF_KEY_PATH,
    CONF_PORT,
    CONF_TRANSPORT,
    DOMAIN,
    TRANSPORT_MQTT,
    TRANSPORT_SOCKET,
)
from custom_components.i3_atom.transport_socket import SocketCheckError
from tests.test_integration import RELAY, _conf

CHECK = "custom_components.i3_atom.config_flow.check_socket"


@pytest.fixture
async def yaml_present(hass, mqtt_mock):
    assert await async_setup_component(hass, DOMAIN, {DOMAIN: _conf(RELAY)})
    await hass.async_block_till_done()


@pytest.fixture
def files(tmp_path):
    cert, key = tmp_path / "client.pem", tmp_path / "client.key"
    cert.write_text("cert")
    key.write_text("key")
    return {CONF_CERT_PATH: str(cert), CONF_KEY_PATH: str(key)}


def _socket_input(files, **extra) -> dict:
    return {CONF_HOST: "192.0.2.10", CONF_PORT: 12345, **files, **extra}


async def _start(hass):
    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})


async def test_the_first_step_asks_for_the_transport(hass, yaml_present):
    result = await _start(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
    assert CONF_TRANSPORT in result["data_schema"].schema


async def test_choosing_mqtt_creates_an_entry_with_that_transport(hass, yaml_present):
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TRANSPORT: TRANSPORT_MQTT})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_TRANSPORT: TRANSPORT_MQTT}


async def test_choosing_socket_asks_for_the_connection(hass, yaml_present):
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TRANSPORT: TRANSPORT_SOCKET})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "socket"
    assert {CONF_HOST, CONF_PORT, CONF_CERT_PATH, CONF_KEY_PATH} <= set(
        result["data_schema"].schema)


async def test_a_good_socket_creates_the_entry(hass, yaml_present, files, fake_transport):
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TRANSPORT: TRANSPORT_SOCKET})
    with patch(CHECK, AsyncMock()) as check:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _socket_input(files))
    check.assert_awaited_once_with("192.0.2.10", 12345, files[CONF_CERT_PATH], files[CONF_KEY_PATH])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_TRANSPORT: TRANSPORT_SOCKET, **_socket_input(files)}


@pytest.mark.parametrize("reason", ["cannot_connect", "bad_certificate", "no_snapshot"])
async def test_a_socket_that_does_not_work_saves_nothing(hass, yaml_present, files, reason):
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TRANSPORT: TRANSPORT_SOCKET})
    with patch(CHECK, AsyncMock(side_effect=SocketCheckError(reason))):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _socket_input(files))
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": reason}
    assert hass.config_entries.async_entries(DOMAIN) == []


async def test_a_missing_certificate_file_is_named_before_connecting(
    hass, yaml_present, files, tmp_path
):
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TRANSPORT: TRANSPORT_SOCKET})
    files[CONF_KEY_PATH] = str(tmp_path / "nope.key")
    with patch(CHECK, AsyncMock()) as check:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _socket_input(files))
    assert result["errors"] == {"base": "file_not_found"}
    check.assert_not_awaited()


async def test_without_yaml_the_flow_says_so(hass, mqtt_mock):
    result = await _start(hass)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "yaml_missing"


async def test_a_second_entry_is_refused(hass, setup_i3):
    await setup_i3(_conf(RELAY))
    result = await _start(hass)
    assert result["type"] is FlowResultType.ABORT


async def test_reconfigure_changes_the_transport_in_place(
    hass, setup_i3, files, fake_transport
):
    entry = await setup_i3(_conf(RELAY))
    entry_id = entry.entry_id
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry_id})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TRANSPORT: TRANSPORT_SOCKET})
    with patch(CHECK, AsyncMock()):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _socket_input(files))
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    updated = hass.config_entries.async_entries(DOMAIN)
    assert [e.entry_id for e in updated] == [entry_id]
    assert updated[0].data[CONF_TRANSPORT] == TRANSPORT_SOCKET


async def test_a_yaml_block_with_no_entry_offers_to_set_up(hass, yaml_present):
    """Nothing is created behind the user's back, but nothing is silent either."""
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == ["integration_discovery"]
    result = await hass.config_entries.flow.async_configure(flows[0]["flow_id"])
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"


async def test_finishing_the_flow_by_hand_closes_the_offer(hass, yaml_present):
    result = await _start(hass)
    await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TRANSPORT: TRANSPORT_MQTT})
    await hass.async_block_till_done()
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []


async def test_an_unexpected_error_while_checking_is_unknown_not_a_crash(
    hass, yaml_present, files
):
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TRANSPORT: TRANSPORT_SOCKET})
    with patch(CHECK, AsyncMock(side_effect=RuntimeError("surprise"))):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _socket_input(files))
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unknown"}


async def test_choosing_mqtt_without_the_mqtt_integration_is_refused(hass):
    assert await async_setup_component(hass, DOMAIN, {DOMAIN: _conf(RELAY)})
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TRANSPORT: TRANSPORT_MQTT})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "mqtt_missing"}
    assert hass.config_entries.async_entries(DOMAIN) == []
