"""Choosing the transport when the integration is first set up, and later."""
from __future__ import annotations

import contextlib
import os
import pathlib
import uuid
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
from tests.conftest import _make_cert
from tests.test_integration import RELAY, _conf

CHECK = "custom_components.i3_atom.config_flow.check_socket"
UPLOAD = "custom_components.i3_atom.config_flow.process_uploaded_file"


@pytest.fixture
async def yaml_present(hass, mqtt_mock):
    assert await async_setup_component(hass, DOMAIN, {DOMAIN: _conf(RELAY)})
    await hass.async_block_till_done()


class Uploads:
    """The files a browser would have uploaded, by the id Home Assistant gives them."""

    def __init__(self) -> None:
        self._files: dict[str, pathlib.Path] = {}

    def add(self, path) -> str:
        file_id = str(uuid.uuid4())
        self._files[file_id] = pathlib.Path(path)
        return file_id

    def path(self, file_id: str) -> pathlib.Path:
        return self._files[file_id]


@pytest.fixture(autouse=True)
def uploads():
    registry = Uploads()

    @contextlib.contextmanager
    def fake(_hass, file_id):
        yield registry.path(file_id)

    with patch(UPLOAD, fake):
        yield registry


@pytest.fixture
def pair(tmp_path, uploads):
    """A certificate and its key, as the ids a browser upload would have."""
    (tmp_path / "up").mkdir()
    cert, key = _make_cert("Self-Signed ESP32 TCP SSL", tmp_path / "up", "client")
    return {"cert_file": uploads.add(cert), "key_file": uploads.add(key)}


def _stored(hass) -> list[str]:
    where = pathlib.Path(hass.config.path(".storage", "i3_atom"))
    return sorted(os.listdir(where)) if where.exists() else []


def _socket_input(pair, **extra) -> dict:
    return {CONF_HOST: "192.0.2.10", CONF_PORT: 12345, **pair, **extra}


async def _start(hass):
    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})


async def _to_socket_step(hass):
    result = await _start(hass)
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TRANSPORT: TRANSPORT_SOCKET})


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


async def test_choosing_socket_asks_for_the_address_and_the_certificate_files(hass, yaml_present):
    result = await _to_socket_step(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "socket"
    assert {CONF_HOST, CONF_PORT, "cert_file", "key_file"} <= set(result["data_schema"].schema)


async def test_a_good_upload_is_stored_privately_and_the_entry_remembers_where(
    hass, yaml_present, pair, fake_transport, uploads
):
    result = await _to_socket_step(hass)
    with patch(CHECK, AsyncMock()) as check:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _socket_input(pair))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data[CONF_TRANSPORT] == TRANSPORT_SOCKET and data[CONF_HOST] == "192.0.2.10"
    assert pathlib.Path(data[CONF_CERT_PATH]).read_bytes() == uploads.path(pair["cert_file"]).read_bytes()
    assert pathlib.Path(data[CONF_KEY_PATH]).read_bytes() == uploads.path(pair["key_file"]).read_bytes()
    assert os.stat(data[CONF_KEY_PATH]).st_mode & 0o077 == 0
    check.assert_awaited_once_with("192.0.2.10", 12345, data[CONF_CERT_PATH], data[CONF_KEY_PATH])
    assert "cert_file" not in data and "key_file" not in data


@pytest.mark.parametrize("reason", ["cannot_connect", "bad_certificate", "no_snapshot"])
async def test_a_socket_that_does_not_work_saves_and_keeps_nothing(hass, yaml_present, pair, reason):
    result = await _to_socket_step(hass)
    with patch(CHECK, AsyncMock(side_effect=SocketCheckError(reason))):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _socket_input(pair))
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": reason}
    assert hass.config_entries.async_entries(DOMAIN) == []
    assert _stored(hass) == []


async def test_a_file_that_is_not_a_certificate_is_named_before_connecting(
    hass, yaml_present, pair, tmp_path, uploads
):
    junk = tmp_path / "junk.pem"
    junk.write_text("nothing")
    result = await _to_socket_step(hass)
    with patch(CHECK, AsyncMock()) as check:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _socket_input({**pair, "cert_file": uploads.add(junk)}))
    assert result["errors"] == {"base": "unreadable_certificate"}
    check.assert_not_awaited()
    assert _stored(hass) == []


async def test_a_key_of_another_certificate_is_a_mismatch(
    hass, yaml_present, pair, tmp_path, uploads
):
    (tmp_path / "other").mkdir()
    _, other_key = _make_cert("Self-Signed ESP32 TCP SSL", tmp_path / "other", "x")
    result = await _to_socket_step(hass)
    with patch(CHECK, AsyncMock()) as check:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _socket_input({**pair, "key_file": uploads.add(other_key)}))
    assert result["errors"] == {"base": "key_mismatch"}
    check.assert_not_awaited()


async def test_the_form_will_not_take_one_file_on_a_first_setup(hass, yaml_present, pair):
    from homeassistant.data_entry_flow import InvalidData
    result = await _to_socket_step(hass)
    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.0.2.10", CONF_PORT: 12345,
                                "cert_file": pair["cert_file"]})


async def test_replacing_only_one_of_the_two_files_is_refused(hass, setup_i3, pair, fake_transport):
    entry = await _socket_entry(hass, setup_i3, pair, fake_transport)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TRANSPORT: TRANSPORT_SOCKET})
    with patch(CHECK, AsyncMock()) as check:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.0.2.10", CONF_PORT: 12345,
                                "key_file": pair["key_file"]})
    assert result["errors"] == {"base": "both_files"}
    check.assert_not_awaited()


async def test_an_unexpected_error_while_checking_is_unknown_not_a_crash(hass, yaml_present, pair):
    result = await _to_socket_step(hass)
    with patch(CHECK, AsyncMock(side_effect=RuntimeError("surprise"))):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _socket_input(pair))
    assert result["errors"] == {"base": "unknown"}
    assert _stored(hass) == []


async def test_without_yaml_the_flow_says_so(hass, mqtt_mock):
    result = await _start(hass)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "yaml_missing"


async def test_a_second_entry_is_refused(hass, setup_i3):
    await setup_i3(_conf(RELAY))
    result = await _start(hass)
    assert result["type"] is FlowResultType.ABORT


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


async def test_choosing_mqtt_without_the_mqtt_integration_is_refused(hass):
    assert await async_setup_component(hass, DOMAIN, {DOMAIN: _conf(RELAY)})
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TRANSPORT: TRANSPORT_MQTT})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "mqtt_missing"}
    assert hass.config_entries.async_entries(DOMAIN) == []


# ── reconfigure, and removing ───────────────────────────────────────────────

async def _socket_entry(hass, setup_i3, pair, fake_transport):
    entry = await setup_i3(_conf(RELAY))
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TRANSPORT: TRANSPORT_SOCKET})
    with patch(CHECK, AsyncMock()):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _socket_input(pair))
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    return hass.config_entries.async_entries(DOMAIN)[0]


async def test_reconfigure_changes_the_transport_in_place(hass, setup_i3, pair, fake_transport):
    entry = await setup_i3(_conf(RELAY))
    entry_id = entry.entry_id
    updated = await _socket_entry(hass, setup_i3, pair, fake_transport)
    assert updated.entry_id == entry_id
    assert updated.data[CONF_TRANSPORT] == TRANSPORT_SOCKET


async def test_reconfigure_keeps_the_stored_certificate_when_nothing_is_uploaded(
    hass, setup_i3, pair, fake_transport
):
    entry = await _socket_entry(hass, setup_i3, pair, fake_transport)
    before = (entry.data[CONF_CERT_PATH], entry.data[CONF_KEY_PATH])
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TRANSPORT: TRANSPORT_SOCKET})
    with patch(CHECK, AsyncMock()) as check:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.0.2.99", CONF_PORT: 12345})
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    now = hass.config_entries.async_entries(DOMAIN)[0]
    assert (now.data[CONF_CERT_PATH], now.data[CONF_KEY_PATH]) == before
    assert now.data[CONF_HOST] == "192.0.2.99"
    check.assert_awaited_once_with("192.0.2.99", 12345, *before)


async def test_reconfigure_with_a_new_pair_removes_the_old_one(
    hass, setup_i3, pair, fake_transport, tmp_path, uploads
):
    entry = await _socket_entry(hass, setup_i3, pair, fake_transport)
    old = {entry.data[CONF_CERT_PATH], entry.data[CONF_KEY_PATH]}
    (tmp_path / "second").mkdir()
    cert, key = _make_cert("Self-Signed ESP32 TCP SSL", tmp_path / "second", "client2")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TRANSPORT: TRANSPORT_SOCKET})
    with patch(CHECK, AsyncMock()):
        await hass.config_entries.flow.async_configure(
            result["flow_id"], _socket_input({"cert_file": uploads.add(cert), "key_file": uploads.add(key)}))
    await hass.async_block_till_done()
    assert not any(os.path.exists(p) for p in old)
    assert len(_stored(hass)) == 2


async def test_removing_the_entry_removes_its_certificate(hass, setup_i3, pair, fake_transport):
    entry = await _socket_entry(hass, setup_i3, pair, fake_transport)
    assert len(_stored(hass)) == 2
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert _stored(hass) == []
