"""Enrolling a client certificate over BluFi, against a scripted fake controller."""
from __future__ import annotations

import asyncio
import logging

import pytest

from custom_components.i3_atom import ble

PIN = "4821"            # a placeholder PIN, never a real one
CERT = "-----BEGIN CERTIFICATE-----\n" + ("MIIB" + "A" * 60 + "\n") * 20 + "-----END CERTIFICATE-----\n"


class FakeCharacteristic:
    max_write_without_response_size = 125          # an MTU of 128


class FakeServices:
    def get_characteristic(self, uuid):
        return FakeCharacteristic()


class FakeController:
    """A BluFi peer that locks, unlocks, lists keys and enrolls, as the real one does."""

    def __init__(self, *, locked=True, keys=None, enroll_status=0, silent=False):
        self.locked = locked
        self.keys = list(keys if keys is not None else [("homekey0000001", "Home")])
        self.enroll_status = enroll_status
        self.silent = silent
        self.unlock_attempts = 0
        self.enrolled: list[tuple[str, str, str]] = []
        self.is_connected = True
        self.services = FakeServices()
        self._notify = None
        self._incoming = b""
        self._seq = 0

    # the client's side of the GATT API
    async def start_notify(self, char, callback):
        assert char == ble.NOTIFY_CHAR
        self._notify = callback

    async def stop_notify(self, char):
        self._notify = None

    async def write_gatt_char(self, char, data, response=True):
        assert char == ble.WRITE_CHAR
        frame = bytes(data)
        logging.getLogger("bleak.backends.bluezdbus.client").debug(
            "Write Characteristic %s | %s: %s", char, "x", frame)
        ftype, fc, _seq, length = frame[0], frame[1], frame[2], frame[3]
        assert ftype == (ble.SUBTYPE_CUSTOM << 2 | ble.PKG_DATA)
        body = frame[4:4 + length]
        if fc & ble.FC_FRAG:
            body = body[2:]
        self._incoming += body
        if not fc & ble.FC_FRAG:
            message, self._incoming = self._incoming, b""
            self._handle(message)

    # the controller's side
    def _reply(self, payload: bytes) -> None:
        if self.silent or self._notify is None:
            return
        for frame in ble.build_frames(self._seq, ble.PKG_DATA, ble.SUBTYPE_CUSTOM, payload):
            self._seq += 1
            self._notify(None, bytearray(frame))

    def _handle(self, message: bytes) -> None:
        opcode = message[0]
        if opcode == ble.UNLOCK:
            self.unlock_attempts += 1
            pin = message[2:2 + message[1]].decode()
            ok = pin == PIN
            self.locked = self.locked and not ok
            self._reply(bytes([ble.UNLOCK, 0 if ok else 1]))
        elif self.locked:
            self._reply(bytes([ble.LOCKED]))
        elif opcode == ble.LIST_KEYS:
            body = b"".join(ble.encode_string(u) + ble.encode_string(n) for u, n in self.keys)
            self._reply(bytes([ble.LIST_KEYS, len(self.keys)]) + body)
        elif opcode == ble.ENROLL:
            # uuid and name carry a one-byte length; the certificate, which is
            # always longer than 127, a two-byte one (little endian)
            strings, off = [], 1
            for width in (1, 1, 2):
                n = int.from_bytes(message[off:off + width], "little")
                strings.append(message[off + width:off + width + n - 1].decode())
                off += width + n
            if self.enroll_status == 0:
                self.keys.append((strings[0], strings[1]))
            self.enrolled.append(tuple(strings))
            self._reply(bytes([ble.ENROLL, self.enroll_status]))


# ── framing, against what the working tool is known to send ─────────────────

def test_a_string_is_length_prefixed_and_nul_terminated():
    assert ble.encode_string("abc") == b"\x04abc\x00"


def test_a_long_string_has_a_two_byte_length():
    encoded = ble.encode_string("x" * 200)
    assert encoded[:2] == (201).to_bytes(2, "little") and encoded.endswith(b"\x00")


def test_unlock_is_the_opcode_the_length_and_the_pin():
    assert ble.unlock_message("4821") == bytes([0x07, 4]) + b"4821"


def test_a_long_message_is_fragmented_and_never_leaves_a_tiny_tail():
    frames = ble.build_frames(0, ble.PKG_DATA, ble.SUBTYPE_CUSTOM, bytes(range(256)) * 2, 118)
    assert all(f[1] & ble.FC_FRAG for f in frames[:-1]) and not frames[-1][1] & ble.FC_FRAG
    assert [f[2] for f in frames] == list(range(len(frames)))
    assert all(len(f[4:]) - 2 <= 118 for f in frames[:-1])
    assert len(frames[-1][4:]) > 2


def test_keys_are_read_back_from_a_list_reply():
    reply = bytes([ble.LIST_KEYS, 2]) + b"".join(
        ble.encode_string(x) for x in ("uuid1", "Home", "uuid2", "HA"))
    assert ble.parse_keys(reply) == [("uuid1", "Home"), ("uuid2", "HA")]


# ── the enrollment ──────────────────────────────────────────────────────────

async def test_a_certificate_is_enrolled_whole_across_several_frames():
    controller = FakeController()
    uuid = await ble.enroll_over_ble(controller, PIN, "Home Assistant", CERT)
    assert controller.enrolled == [(uuid, "Home Assistant", CERT)]
    assert len(CERT) > 118 * 4                      # it really was fragmented
    assert ("Home Assistant" in dict((n, u) for u, n in controller.keys))


async def test_the_pin_is_tried_once_and_a_refusal_stops_everything():
    controller = FakeController()
    with pytest.raises(ble.PinRefused):
        await ble.enroll_over_ble(controller, "0000", "Home Assistant", CERT)
    assert controller.unlock_attempts == 1
    assert controller.enrolled == []


async def test_a_locked_controller_without_a_pin_is_refused_not_guessed():
    controller = FakeController()
    with pytest.raises(ble.PinRefused):
        await ble.enroll_over_ble(controller, None, "Home Assistant", CERT)
    assert controller.unlock_attempts == 0


async def test_an_unlocked_controller_needs_no_pin():
    controller = FakeController(locked=False)
    await ble.enroll_over_ble(controller, None, "Home Assistant", CERT)
    assert len(controller.enrolled) == 1


async def test_a_controller_with_five_keys_is_not_asked_for_a_sixth():
    controller = FakeController(keys=[(f"key{i}", f"K{i}") for i in range(5)])
    with pytest.raises(ble.KeyLimit):
        await ble.enroll_over_ble(controller, PIN, "Home Assistant", CERT)
    assert controller.enrolled == []


async def test_a_refused_enrollment_is_reported():
    controller = FakeController(enroll_status=1)
    with pytest.raises(ble.EnrollFailed):
        await ble.enroll_over_ble(controller, PIN, "Home Assistant", CERT)


async def test_a_silent_controller_is_a_timeout_not_a_hang():
    controller = FakeController(silent=True)
    with pytest.raises(ble.EnrollFailed):
        await asyncio.wait_for(
            ble.enroll_over_ble(controller, PIN, "Home Assistant", CERT, timeout=0.2), 3)


async def test_a_private_key_is_never_sent():
    with pytest.raises(ValueError):
        await ble.enroll_over_ble(
            FakeController(), PIN, "Home Assistant",
            CERT + "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n")


async def test_the_pin_never_reaches_a_log(caplog):
    caplog.set_level(logging.DEBUG)
    controller = FakeController()
    await ble.enroll_over_ble(controller, PIN, "Home Assistant", CERT)
    assert PIN not in caplog.text


async def test_a_key_id_already_on_the_controller_is_not_enrolled_again():
    """The first attempt may have landed and only its reply been lost."""
    controller = FakeController(keys=[("homekey0000001", "Home"), ("lostreply00001", "Home Assistant")])
    got = await ble.enroll_over_ble(
        controller, PIN, "Home Assistant", CERT, uuid="lostreply00001")
    assert got == "lostreply00001"
    assert controller.enrolled == []


async def test_an_enrollment_goes_in_under_the_id_it_was_given():
    controller = FakeController()
    got = await ble.enroll_over_ble(controller, PIN, "Home Assistant", CERT, uuid="chosenid000001")
    assert got == "chosenid000001"
    assert controller.enrolled[0][0] == "chosenid000001"


async def test_whatever_goes_wrong_on_the_link_is_a_ble_error():
    class Broken(FakeController):
        async def write_gatt_char(self, char, data, response=True):
            raise RuntimeError("the link dropped")

    with pytest.raises(ble.BleError):
        await ble.enroll_over_ble(Broken(), PIN, "Home Assistant", CERT)


async def test_a_garbled_key_list_is_a_ble_error_not_an_index_error():
    class Garbled(FakeController):
        def _handle(self, message):
            if message[0] == ble.LIST_KEYS:
                self.locked = False
                self._reply(bytes([ble.LIST_KEYS, 3, 200]))      # claims 3 keys, has none
            else:
                super()._handle(message)

    with pytest.raises(ble.BleError):
        await ble.enroll_over_ble(Garbled(), PIN, "Home Assistant", CERT)


async def test_the_pin_stays_out_of_bleaks_own_debug_log(caplog):
    """bleak logs every payload it writes at DEBUG, and the unlock frame is the
    PIN in plain text: the logger is quieted for that write only."""
    caplog.set_level(logging.DEBUG)
    bleak_log = logging.getLogger("bleak")
    bleak_log.setLevel(logging.DEBUG)
    try:
        await ble.enroll_over_ble(FakeController(), PIN, "Home Assistant", CERT)
        assert PIN.encode() not in caplog.text.encode()
        assert f"{PIN.encode()}" not in caplog.text
        assert bleak_log.level == logging.DEBUG                   # and put back
    finally:
        bleak_log.setLevel(logging.NOTSET)
