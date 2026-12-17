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
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "upload"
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


# ── enrolling over Bluetooth ────────────────────────────────────────────────

BLE = "custom_components.i3_atom.config_flow"
ADDRESS = "AA:BB:CC:00:11:22"                    # a placeholder, not a real device
PIN = "4821"                                     # a placeholder PIN


@pytest.fixture
def bluetooth_present():
    """Home Assistant with an adapter and one controller in range."""
    with patch(f"{BLE}._bluetooth_scanners", return_value=1), \
         patch(f"{BLE}._ble_devices", return_value=[(ADDRESS, f"{ADDRESS} (-58 dBm)")]):
        yield


@pytest.fixture
def ble_link():
    """The Bluetooth connection and the enrollment, both faked."""
    @contextlib.asynccontextmanager
    async def connect(_hass, address):
        assert address == ADDRESS
        yield object()

    with patch(f"{BLE}._ble_connect", connect), \
         patch(f"{BLE}.enroll_over_ble", AsyncMock(return_value="newkeyid0000001")) as enroll:
        yield enroll


async def _to_menu(hass):
    return await _to_socket_step(hass)


def _enroll_input(**extra) -> dict:
    return {CONF_HOST: "192.0.2.10", CONF_PORT: 12345, "ble_address": ADDRESS,
            "pin": PIN, "name": "Home Assistant", **extra}


async def _to_enroll_form(hass):
    result = await _to_menu(hass)
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "enroll"})


async def test_without_bluetooth_the_choice_goes_straight_to_the_upload(hass, yaml_present):
    result = await _to_socket_step(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "upload"


async def test_with_bluetooth_the_choice_is_enroll_or_upload(hass, yaml_present, bluetooth_present):
    result = await _to_socket_step(hass)
    assert result["type"] is FlowResultType.MENU
    assert set(result["menu_options"]) == {"enroll", "upload"}


async def test_an_enrollment_makes_and_stores_a_pair_and_connects(
    hass, yaml_present, bluetooth_present, ble_link, fake_transport
):
    result = await _to_enroll_form(hass)
    assert result["step_id"] == "enroll"
    with patch(CHECK, AsyncMock()) as check:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _enroll_input())
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data[CONF_TRANSPORT] == TRANSPORT_SOCKET and data[CONF_HOST] == "192.0.2.10"
    assert os.stat(data[CONF_KEY_PATH]).st_mode & 0o077 == 0
    check.assert_awaited_once_with("192.0.2.10", 12345, data[CONF_CERT_PATH], data[CONF_KEY_PATH])
    ble_link.assert_awaited_once()
    client, pin, name, cert_pem = ble_link.await_args.args
    assert (pin, name) == (PIN, "Home Assistant")
    assert "BEGIN CERTIFICATE" in cert_pem and "PRIVATE KEY" not in cert_pem
    assert pathlib.Path(data[CONF_CERT_PATH]).read_text() == cert_pem
    assert PIN not in repr(data)


async def test_a_refused_pin_is_not_tried_again(hass, yaml_present, bluetooth_present, ble_link):
    from custom_components.i3_atom.ble import PinRefused
    ble_link.side_effect = PinRefused("no")
    result = await _to_enroll_form(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], _enroll_input())
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": "pin_refused"}
    assert ble_link.await_count == 1
    assert _stored(hass) == []


@pytest.mark.parametrize(("raised", "reason"), [
    ("KeyLimit", "key_limit"), ("EnrollFailed", "ble_failed"), ("BleError", "ble_failed"),
    ("TimeoutError", "ble_failed")])
async def test_an_enrollment_that_fails_says_why_and_keeps_nothing(
    hass, yaml_present, bluetooth_present, ble_link, raised, reason
):
    from custom_components.i3_atom import ble
    ble_link.side_effect = TimeoutError() if raised == "TimeoutError" else getattr(ble, raised)("x")
    result = await _to_enroll_form(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], _enroll_input())
    assert result["errors"] == {"base": reason}
    assert _stored(hass) == []


async def test_a_controller_that_is_not_in_range_is_named(hass, yaml_present, bluetooth_present):
    from custom_components.i3_atom.ble import BleError

    @contextlib.asynccontextmanager
    async def gone(_hass, _address):
        raise BleError("out of range")
        yield

    result = await _to_enroll_form(hass)
    with patch(f"{BLE}._ble_connect", gone):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], _enroll_input())
    assert result["errors"] == {"base": "ble_failed"}


async def test_an_enrolled_key_whose_connection_fails_is_tested_again_not_enrolled_again(
    hass, yaml_present, bluetooth_present, ble_link, fake_transport
):
    """The certificate is on the controller now and holds one of its few slots:
    a failed connection test must not cost another."""
    result = await _to_enroll_form(hass)
    with patch(CHECK, AsyncMock(side_effect=SocketCheckError("cannot_connect"))):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], _enroll_input())
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "verify"
    assert result["errors"] == {"base": "cannot_connect"}
    assert len(_stored(hass)) == 2                          # kept for the retry
    with patch(CHECK, AsyncMock()):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.0.2.11", CONF_PORT: 12345})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == "192.0.2.11"
    assert ble_link.await_count == 1


async def test_abandoning_after_an_enrollment_removes_the_stored_pair(
    hass, yaml_present, bluetooth_present, ble_link
):
    result = await _to_enroll_form(hass)
    with patch(CHECK, AsyncMock(side_effect=SocketCheckError("cannot_connect"))):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], _enroll_input())
    assert len(_stored(hass)) == 2
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()
    assert _stored(hass) == []


async def test_the_enroll_form_lists_the_controllers_in_range(hass, yaml_present, bluetooth_present):
    result = await _to_enroll_form(hass)
    assert {"ble_address", "pin", "name", CONF_HOST, CONF_PORT} <= set(result["data_schema"].schema)


# ── discovery ───────────────────────────────────────────────────────────────

async def test_a_controller_found_on_the_network_fills_in_its_address(hass, yaml_present):
    from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
    info = ZeroconfServiceInfo(
        ip_address="192.0.2.50", ip_addresses=["192.0.2.50"], hostname="atom.local.",
        name="Atom_000000000001._i3connect._tcp.local.", port=12345,
        properties={"protocol": "1"}, type="_i3connect._tcp.local.")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "zeroconf"}, data=info)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "discovery_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "upload"
    host_key = next(k for k in result["data_schema"].schema if k == CONF_HOST)
    assert host_key.default() == "192.0.2.50"


async def test_discovery_without_yaml_is_not_offered(hass, mqtt_mock):
    from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
    info = ZeroconfServiceInfo(
        ip_address="192.0.2.50", ip_addresses=["192.0.2.50"], hostname="atom.local.",
        name="Atom_000000000001._i3connect._tcp.local.", port=12345,
        properties={}, type="_i3connect._tcp.local.")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "zeroconf"}, data=info)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "yaml_missing"


# ── an enrollment must never cost a second slot, nor leave a key behind ─────

async def test_a_lost_reply_is_retried_with_the_same_key_and_not_a_new_one(
    hass, yaml_present, bluetooth_present, ble_link, fake_transport
):
    """The controller may have taken the certificate and only the reply been
    lost. Resubmitting must offer the same certificate under the same id, so
    that a controller which did take it is recognized and not given another."""
    from custom_components.i3_atom.ble import EnrollFailed
    ble_link.side_effect = [EnrollFailed("no reply"), "newkeyid0000001"]
    result = await _to_enroll_form(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], _enroll_input())
    assert result["errors"] == {"base": "ble_failed"}
    assert _stored(hass) == []                              # not stored: not known to be on it
    with patch(CHECK, AsyncMock()):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], _enroll_input())
    assert result["type"] is FlowResultType.CREATE_ENTRY
    first, second = ble_link.await_args_list
    assert first.args[3] == second.args[3]                  # the same certificate
    assert first.kwargs["uuid"] == second.kwargs["uuid"]    # under the same id
    assert pathlib.Path(result["data"][CONF_CERT_PATH]).read_text() == first.args[3]


async def test_a_refused_pin_starts_the_next_attempt_afresh(
    hass, yaml_present, bluetooth_present, ble_link, fake_transport
):
    """A refused PIN never reached the enrollment: nothing is on the controller."""
    from custom_components.i3_atom.ble import PinRefused
    ble_link.side_effect = [PinRefused("no"), "newkeyid0000001"]
    result = await _to_enroll_form(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], _enroll_input())
    with patch(CHECK, AsyncMock()):
        await hass.config_entries.flow.async_configure(result["flow_id"], _enroll_input())
    first, second = ble_link.await_args_list
    assert first.args[3] != second.args[3]


async def test_a_second_submission_while_one_is_running_is_turned_away(
    hass, yaml_present, bluetooth_present, ble_link, fake_transport
):
    import asyncio
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(*_args, **_kwargs):
        started.set()
        await release.wait()
        return "newkeyid0000001"

    ble_link.side_effect = slow
    result = await _to_enroll_form(hass)
    flow_id = result["flow_id"]
    with patch(CHECK, AsyncMock()):
        first = asyncio.create_task(
            hass.config_entries.flow.async_configure(flow_id, _enroll_input()))
        await started.wait()
        second = await hass.config_entries.flow.async_configure(flow_id, _enroll_input())
        release.set()
        done = await first
    assert second["errors"] == {"base": "busy"}
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert ble_link.await_count == 1


async def test_closing_the_dialog_during_an_enrollment_leaves_no_key_behind(
    hass, yaml_present, bluetooth_present, ble_link
):
    from homeassistant.data_entry_flow import UnknownFlow
    result = await _to_enroll_form(hass)
    flow_id = result["flow_id"]

    async def close_then_succeed(*_args, **_kwargs):
        hass.config_entries.flow.async_abort(flow_id)           # the user closes the dialog
        return "newkeyid0000001"

    ble_link.side_effect = close_then_succeed
    with contextlib.suppress(UnknownFlow), patch(CHECK, AsyncMock()):
        await hass.config_entries.flow.async_configure(flow_id, _enroll_input())
    await hass.async_block_till_done()
    assert _stored(hass) == []
    assert hass.config_entries.async_entries(DOMAIN) == []


async def test_closing_the_dialog_during_the_connection_test_leaves_no_key_behind(
    hass, yaml_present, pair
):
    from homeassistant.data_entry_flow import UnknownFlow
    result = await _to_socket_step(hass)
    flow_id = result["flow_id"]

    async def close_then_pass(*_args, **_kwargs):
        hass.config_entries.flow.async_abort(flow_id)

    with contextlib.suppress(UnknownFlow), patch(CHECK, AsyncMock(side_effect=close_then_pass)):
        await hass.config_entries.flow.async_configure(flow_id, _socket_input(pair))
    await hass.async_block_till_done()
    assert _stored(hass) == []


async def test_switching_back_to_mqtt_removes_the_stored_certificate(
    hass, setup_i3, pair, fake_transport
):
    entry = await _socket_entry(hass, setup_i3, pair, fake_transport)
    assert len(_stored(hass)) == 2
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TRANSPORT: TRANSPORT_MQTT})
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert _stored(hass) == []


def test_a_discovered_controller_is_titled_by_its_address():
    import json
    strings = json.loads(
        (pathlib.Path(__file__).parent.parent / "custom_components" / "i3_atom" / "strings.json")
        .read_text())
    assert "{host}" in strings["config"]["flow_title"]
