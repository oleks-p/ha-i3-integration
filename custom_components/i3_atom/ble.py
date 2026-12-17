"""Putting a client certificate on a controller, over Bluetooth.

A controller accepts connections on its local socket only from a client whose
certificate it holds, and that certificate is put there over Bluetooth, through
the BluFi protocol its Wi-Fi chip speaks. These are custom-data frames with no
encryption and no checksum, which is how the controller's own app sends them.

The controller locks its Bluetooth behind a PIN. The PIN is tried ONCE: it is
never guessed, never retried and never logged, because a controller may lock
itself after failures and the PIN is the owner's.

MTU is read from the write characteristic. Nothing here asks the BlueZ backend
to acquire it explicitly: that call crashed `bluetoothd` on a Raspberry Pi.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets

_LOGGER = logging.getLogger(__name__)

SERVICE = "0000ffff-0000-1000-8000-00805f9b34fb"
WRITE_CHAR = "0000ff01-0000-1000-8000-00805f9b34fb"
NOTIFY_CHAR = "0000ff02-0000-1000-8000-00805f9b34fb"

PKG_CTRL, PKG_DATA = 0, 1
SUBTYPE_CUSTOM = 0x13
FC_ENCRYPTED, FC_CHECKSUM, FC_DIR_TO_PHONE, FC_REQUIRE_ACK, FC_FRAG = 1, 2, 4, 8, 16
APP_FRAME_DATA = 118                    # the app's size: MTU 128 - 4 - 6

LOCKED, UNLOCK = 0x06, 0x07
ENROLL, LIST_KEYS = 0x27, 0x2A
MAX_KEYS = 5                            # the app's own limit
UUID_ALPHABET = "AaBbCcDdEeFfGgHhIiJjKkLlMmNnOoPpQqRrSsTtUuVvWwXxYyZz1234567890-"

_CRC_TABLE = []
for _i in range(256):
    _c = _i << 8
    for _ in range(8):
        _c = ((_c << 1) ^ 0x1021) if _c & 0x8000 else (_c << 1)
    _CRC_TABLE.append(_c & 0xFFFF)


#: Loggers that write out the payload of every GATT write when set to DEBUG.
#: The unlock frame is the PIN as plain text.
_CHATTY = ("bleak", "habluetooth", "bleak_retry_connector")


@contextlib.contextmanager
def _without_payload_logging():
    """Keep what is written out of the log for the length of a block.

    bleak's BlueZ backend logs each characteristic write at DEBUG, so someone
    troubleshooting Bluetooth would otherwise find the controller's PIN in
    their log file. Levels are put back exactly as they were.
    """
    loggers = [logging.getLogger(name) for name in _CHATTY]
    saved = [(lg, lg.level) for lg in loggers]
    for lg in loggers:
        if lg.getEffectiveLevel() < logging.INFO:
            lg.setLevel(logging.INFO)
    try:
        yield
    finally:
        for lg, level in saved:
            lg.setLevel(level)


class BleError(Exception):
    """Something went wrong talking to the controller."""


class PinRefused(BleError):
    """The controller is locked and the PIN did not open it (or none was given)."""


class KeyLimit(BleError):
    """The controller already holds as many keys as it may."""


class EnrollFailed(BleError):
    """The controller did not take the certificate."""


def crc16(data: bytes, crc: int = 0) -> int:
    """BluFi's checksum: CCITT table, inverted in and out."""
    crc = ~crc & 0xFFFF
    for b in data:
        crc = ((crc << 8) ^ _CRC_TABLE[b ^ (crc >> 8)]) & 0xFFFF
    return ~crc & 0xFFFF


def build_frames(seq_start: int, pkg_type: int, subtype: int, data: bytes,
                 max_data: int = APP_FRAME_DATA) -> list[bytes]:
    """Plain frames, fragmented the way the app does it."""
    frames, seq, rest = [], seq_start, data
    while True:
        chunk, rest = rest[:max_data], rest[max_data:]
        if 0 < len(rest) <= 2:          # the app never leaves a 1-2 byte tail
            chunk, rest = chunk + rest, b""
        fc = 0
        if rest:
            fc |= FC_FRAG
            chunk = (len(chunk) + len(rest)).to_bytes(2, "little") + chunk
        frames.append(bytes([subtype << 2 | pkg_type, fc, seq & 0xFF, len(chunk)]) + chunk)
        seq += 1
        if not rest:
            return frames


def encode_string(text: str) -> bytes:
    """A string as the controller reads it: length (with the NUL), bytes, NUL."""
    raw = text.encode("utf-8")
    n = len(raw) + 1
    head = bytes([n]) if n <= 0x7F else bytes([n & 0xFF, (n >> 8) & 0xFF])
    return head + raw + b"\0"


def unlock_message(pin: str) -> bytes:
    raw = pin.encode("utf-8")
    return bytes([UNLOCK, len(raw)]) + raw


def enroll_message(uuid: str, name: str, cert_pem: str) -> bytes:
    return bytes([ENROLL]) + encode_string(uuid) + encode_string(name) + encode_string(cert_pem)


def new_uuid(length: int = 14) -> str:
    """An identifier for the key, in the alphabet and length the app uses."""
    return "".join(secrets.choice(UUID_ALPHABET) for _ in range(length))


def parse_keys(data: bytes) -> list[tuple[str, str]]:
    """A list reply: opcode, count, then (uuid, name) as short strings."""
    keys, off = [], 2
    for _ in range(data[1] if len(data) > 1 else 0):
        pair = []
        for _ in range(2):
            n = data[off]
            pair.append(data[off + 1:off + n].rstrip(b"\0").decode("utf-8", "replace"))
            off += 1 + n
        keys.append((pair[0], pair[1]))
    return keys


class _Receiver:
    """Reassembles notification frames into whole messages."""

    def __init__(self) -> None:
        self.buffer = b""
        self.messages: asyncio.Queue[bytes] = asyncio.Queue()

    def feed(self, frame: bytes) -> None:
        if len(frame) < 4:
            return
        fc, length = frame[1], frame[3]
        if fc & FC_ENCRYPTED:
            _LOGGER.debug("an encrypted frame arrived and cannot be read")
            return
        data = frame[4:4 + length]
        if fc & FC_FRAG:
            data = data[2:]
        self.buffer += data
        if not fc & FC_FRAG:
            self.messages.put_nowait(self.buffer)
            self.buffer = b""


class _Session:
    def __init__(self, client, timeout: float) -> None:
        self.client, self.timeout, self.seq = client, timeout, 0
        self.receiver = _Receiver()
        self.max_data = APP_FRAME_DATA

    async def start(self) -> None:
        # Subscribe at once: the controller drops a link that stays idle.
        await self.client.start_notify(
            NOTIFY_CHAR, lambda _char, data: self.receiver.feed(bytes(data)))
        char = self.client.services.get_characteristic(WRITE_CHAR)
        mtu = (char.max_write_without_response_size + 3) if char else 23
        self.max_data = max(14, min(APP_FRAME_DATA, mtu - 4 - 6))

    async def send(self, payload: bytes) -> None:
        frames = build_frames(self.seq, PKG_DATA, SUBTYPE_CUSTOM, payload, self.max_data)
        for frame in frames:
            await self.client.write_gatt_char(WRITE_CHAR, frame, response=True)
            self.seq += 1
            if len(frames) > 1:
                await asyncio.sleep(0.01)       # as the app does between fragments

    async def reply(self, opcode: int) -> bytes | None:
        """The next reply to `opcode`, or a lone LOCKED; None if nothing comes."""
        try:
            async with asyncio.timeout(self.timeout):
                while True:
                    data = await self.receiver.messages.get()
                    if data[:1] == bytes([opcode]) or data == bytes([LOCKED]):
                        return data
        except TimeoutError:
            return None

    async def keys(self) -> list[tuple[str, str]]:
        await self.send(bytes([LIST_KEYS]))
        data = await self.reply(LIST_KEYS)
        if data == bytes([LOCKED]):
            raise PinRefused("the controller is locked")
        if not data or data[0] != LIST_KEYS:
            raise EnrollFailed("the controller did not list its keys")
        return parse_keys(data)


async def enroll_over_ble(client, pin: str | None, name: str, cert_pem: str,
                          *, uuid: str | None = None, timeout: float = 10.0) -> str:
    """Enroll `cert_pem` on the controller `client` is connected to; return its key id.

    `client` is a connected bleak-style client. With a PIN the controller is
    unlocked first, once. Refuses a private key in the certificate text, and a
    controller that already holds the most keys it may.

    `uuid` is the key's identifier, chosen by the caller so that it can be asked
    about again: an enrollment whose reply was lost may still have landed, and
    a controller that already lists this id is left alone and not given a second
    key. Every enrollment takes one of its few slots.

    Whatever goes wrong on the link is raised as a BleError.
    """
    if "BEGIN CERTIFICATE" not in cert_pem or "PRIVATE KEY" in cert_pem:
        raise ValueError("cert_pem must be a PEM certificate and nothing else")
    session = _Session(client, timeout)
    try:
        await session.start()
        if pin is not None:
            with _without_payload_logging():
                await session.send(unlock_message(pin))
            data = await session.reply(UNLOCK)
            if data is None:
                raise EnrollFailed("the controller did not answer")
            if len(data) != 2 or data[1] != 0:
                raise PinRefused("the controller did not accept the PIN")
        before = await session.keys()
        if uuid is not None and any(u == uuid for u, _ in before):
            return uuid                      # it landed the first time
        if len(before) >= MAX_KEYS:
            raise KeyLimit(f"the controller already holds {len(before)} keys")
        uuid = uuid or new_uuid()
        await session.send(enroll_message(uuid, name, cert_pem))
        data = await session.reply(ENROLL)
        if data is None or len(data) != 2 or data[1] != 0:
            raise EnrollFailed("the controller refused the certificate")
        if not any(u == uuid for u, _ in await session.keys()):
            raise EnrollFailed("the controller accepted it but does not list it")
        return uuid
    except (BleError, asyncio.CancelledError):
        raise
    except Exception as exc:
        raise BleError(f"the link to the controller failed: {type(exc).__name__}") from exc
    finally:
        if getattr(client, "is_connected", False):
            try:
                await client.stop_notify(NOTIFY_CHAR)
            except Exception:                   # noqa: BLE001 - the link may be gone
                _LOGGER.debug("could not stop notifications", exc_info=True)
