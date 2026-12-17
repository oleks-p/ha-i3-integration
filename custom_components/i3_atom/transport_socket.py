"""The controller reached over its own local socket.

The controller serves the same topic tree it publishes to MQTT on a TCP port
secured with mutual TLS, and sends a full snapshot of its state to every new
client. Messages are JSON objects. A message sent TO the controller must end
with a single NUL byte or it is silently ignored; messages FROM it are
concatenated objects with nothing between them, so they are split by
matching braces - ignoring any inside a string.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import ssl
from collections.abc import Callable

from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady, HomeAssistantError

from .transport import Message, as_text

_LOGGER = logging.getLogger(__name__)

#: Between a lost connection and the next attempt, doubling up to the cap.
BACKOFF_MIN = 1.0
BACKOFF_MAX = 60.0
CONNECT_TIMEOUT = 10.0
#: How long a new connection may take to start sending. The snapshot can begin
#: several seconds after connecting.
SNAPSHOT_TIMEOUT = 30.0
#: How long starting waits to learn whether the controller accepts us. A
#: controller refuses a key it does not hold by accepting the connection and
#: closing it, which is quick; one that is merely slow to send is not refused.
START_GRACE = 1.0
#: How long a command waits for the link to come back before it is refused.
PUBLISH_WAIT = 5.0
#: No bytes at all for this long means the link is dead without having said so.
#: Every unit sends a heartbeat each 60 s, so a live controller is never this
#: quiet; a router that dropped the connection silently is.
IDLE_TIMEOUT = 180.0

#: A message larger than this is not one: it means the framing is lost.
MAX_BUFFER = 1024 * 1024


def encode_message(topic: str, payload: str) -> bytes:
    body = json.dumps({"topic": topic, "payload": payload}, separators=(",", ":"))
    return body.encode("utf-8") + b"\x00"


class MessageSplitter:
    """Turns the byte stream from the controller into whole JSON objects."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._pos = 0               # next byte to look at
        self._start = 0             # where the current object began
        self._depth = 0
        self._in_string = False
        self._escaped = False
        #: Set when the buffer outgrew MAX_BUFFER and was thrown away. The
        #: place in the stream is then lost, so the connection should be too.
        self.overflowed = False

    def feed(self, data: bytes) -> list[dict]:
        self._buf += data
        found: list[dict] = []
        buf = self._buf
        i = self._pos
        while i < len(buf):
            byte = buf[i]
            if self._depth == 0:
                if byte == 0x7B:                        # {
                    self._start = i
                    self._depth = 1
                    self._in_string = self._escaped = False
            elif self._in_string:
                if self._escaped:
                    self._escaped = False
                elif byte == 0x5C:                      # backslash
                    self._escaped = True
                elif byte == 0x22:                      # "
                    self._in_string = False
            elif byte == 0x22:
                self._in_string = True
            elif byte == 0x7B:
                self._depth += 1
            elif byte == 0x7D:                          # }
                self._depth -= 1
                if self._depth == 0:
                    obj = self._decode(bytes(buf[self._start:i + 1]))
                    if obj is not None:
                        found.append(obj)
            i += 1
        if self._depth == 0:
            self._buf.clear()
            self._pos = 0
        else:
            del self._buf[:self._start]
            self._pos = i - self._start
            self._start = 0
            if len(self._buf) > MAX_BUFFER:
                self._buf.clear()
                self._pos = self._depth = 0
                self.overflowed = True
        return found

    @staticmethod
    def _decode(raw: bytes) -> dict | None:
        try:
            obj = json.loads(raw.decode("utf-8"))
        except ValueError:
            return None
        return obj if isinstance(obj, dict) else None


def _client_context(cert_path: str, key_path: str) -> ssl.SSLContext:
    """The context for a controller: it presents our certificate and is not
    verified. Its certificate is self-signed and the same on every device, so
    there is nothing to verify it against; what protects the link is that the
    controller only talks to a client whose certificate it holds."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.load_cert_chain(cert_path, key_path)
    return ctx


async def _open(host: str, port: int, ctx: ssl.SSLContext):
    async with asyncio.timeout(CONNECT_TIMEOUT):
        return await asyncio.open_connection(host, port, ssl=ctx)


class SocketTransport:
    client_id = "socket"

    def __init__(
        self, hass: HomeAssistant, host: str, port: int, cert_path: str, key_path: str
    ) -> None:
        self.hass = hass
        self._host, self._port = host, port
        self._cert_path, self._key_path = cert_path, key_path
        self._ctx: ssl.SSLContext | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task | None = None
        self._subscribers: dict[str, list[Callable[[Message], None]]] = {}
        self._connection: list[Callable[[bool], None]] = []
        # The last payload of every topic. The controller sends its whole
        # state as soon as it is connected, which can be before the hub has
        # said what it wants; a subscription is given what it missed.
        self._last: dict[str, str] = {}
        self._first = asyncio.Event()       # the first connection spoke or ended
        self._first_spoke = False
        self._warned = False                # one warning per outage, not per attempt
        self._up = asyncio.Event()          # set while there is a link to write to

    @property
    def connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def async_start(self) -> None:
        try:
            self._ctx = await self.hass.async_add_executor_job(
                _client_context, self._cert_path, self._key_path)
        except (OSError, ssl.SSLError) as exc:
            raise ConfigEntryError(
                f"the client certificate or key cannot be read: {exc}") from exc
        try:
            reader, self._writer = await _open(self._host, self._port, self._ctx)
            self._up.set()
        except (OSError, TimeoutError) as exc:
            raise ConfigEntryNotReady(
                f"cannot reach the controller at {self._host}:{self._port}: {exc}") from exc
        self._task = self.hass.async_create_background_task(
            self._run(reader), name="i3_atom socket")
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(START_GRACE):
                await self._first.wait()
        if self._first.is_set() and not self._first_spoke:
            await self.async_stop()
            raise ConfigEntryNotReady(
                "the controller closed the connection at once; is this client "
                "certificate enrolled on it, and is there a free slot?")

    async def async_stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                try:
                    await self._task
                except Exception:               # noqa: BLE001 - it is going away anyway
                    _LOGGER.debug("the reader had already failed", exc_info=True)
            self._task = None
        self._close()

    async def async_subscribe(
        self, topic: str, callback: Callable[[Message], None]
    ) -> CALLBACK_TYPE:
        callbacks = self._subscribers.setdefault(topic, [])
        callbacks.append(callback)
        if topic in self._last:
            self._deliver(callback, Message(topic, self._last[topic]))

        def remove() -> None:
            if callback in callbacks:
                callbacks.remove(callback)

        return remove

    async def async_publish(self, topic: str, payload: str) -> None:
        """Send one message, waiting a little for the link if it is down.

        A write that fails is retried once, on the link that replaces the dead
        one. Whatever still goes wrong is a HomeAssistantError, which is what
        a service call can show; a raw socket error would be a traceback.
        """
        data = encode_message(topic, payload)
        failure: OSError | None = None
        for _attempt in range(2):
            writer = await self._wait_for_link()
            try:
                writer.write(data)
                await writer.drain()
                return
            except OSError as exc:
                failure = exc
                self._up.clear()
                writer.close()          # the reader sees it end and reconnects
        raise HomeAssistantError(f"the command could not be sent: {failure}") from failure

    async def _wait_for_link(self) -> asyncio.StreamWriter:
        if not self.connected:
            try:
                async with asyncio.timeout(PUBLISH_WAIT):
                    await self._up.wait()
            except TimeoutError as exc:
                raise HomeAssistantError("the controller is not connected") from exc
        return self._writer

    def on_connection(self, callback: Callable[[bool], None]) -> CALLBACK_TYPE:
        self._connection.append(callback)

        def remove() -> None:
            if callback in self._connection:
                self._connection.remove(callback)

        return remove

    # ── the connection ─────────────────────────────────────────────────────

    def _close(self) -> None:
        self._up.clear()
        if self._writer is not None:
            self._writer.close()
            self._writer = None

    def _tell(self, connected: bool) -> None:
        for callback in list(self._connection):
            self._deliver(callback, connected)

    @staticmethod
    def _deliver(callback: Callable, arg) -> None:
        try:
            callback(arg)
        except Exception:                       # noqa: BLE001 - one bad listener
            _LOGGER.exception("a listener raised on %r", arg)

    async def _run(self, reader: asyncio.StreamReader) -> None:
        """Read, and when the link ends for any reason, reconnect - for ever.

        Nothing short of being cancelled ends this: a reader that died quietly
        would leave the entry looking loaded while every value went stale.
        """
        backoff = BACKOFF_MIN
        while True:
            try:
                spoke = await self._read(reader)
            except Exception:                   # noqa: BLE001 - see above
                _LOGGER.exception("reading from the controller failed unexpectedly")
                spoke = False
            self._first.set()
            self._close()
            self._tell(False)
            # A link that opened and said nothing is not a link that works: the
            # delay is only forgiven once the controller has actually spoken.
            backoff = BACKOFF_MIN if spoke else min(backoff * 2, BACKOFF_MAX)
            if spoke or not self._warned:
                _LOGGER.warning(
                    "connection to the controller at %s:%s lost; reconnecting",
                    self._host, self._port)
                self._warned = True
            while True:
                await asyncio.sleep(backoff)
                try:
                    reader, self._writer = await _open(self._host, self._port, self._ctx)
                    break
                except Exception as exc:        # noqa: BLE001
                    if isinstance(exc, OSError | TimeoutError):
                        _LOGGER.debug("reconnect failed: %s", exc)
                    else:
                        _LOGGER.exception("reconnecting to the controller failed unexpectedly")
                    backoff = min(backoff * 2, BACKOFF_MAX)
            self._up.set()
            _LOGGER.debug("connection to the controller at %s:%s reopened",
                          self._host, self._port)
            self._tell(True)

    async def _read(self, reader: asyncio.StreamReader) -> bool:
        """Read until the connection ends, for any reason. True if it spoke."""
        splitter = MessageSplitter()
        spoke = False
        try:
            while True:
                try:
                    async with asyncio.timeout(IDLE_TIMEOUT):
                        data = await reader.read(65536)
                except TimeoutError:
                    _LOGGER.warning(
                        "nothing from the controller at %s:%s for %s s; dropping the link",
                        self._host, self._port, IDLE_TIMEOUT)
                    break
                if not data:
                    break
                if not spoke:
                    spoke = True
                    self._first_spoke = True
                    self._first.set()
                    if self._warned:
                        _LOGGER.info("connection to the controller at %s:%s restored",
                                     self._host, self._port)
                    self._warned = False
                for obj in splitter.feed(data):
                    self._dispatch(obj)
                if splitter.overflowed:
                    _LOGGER.warning("lost the message framing; dropping the link")
                    break
        except (OSError, ssl.SSLError) as exc:
            _LOGGER.debug("read ended: %s", exc)
        return spoke

    def _dispatch(self, obj: dict) -> None:
        topic = obj.get("topic")
        if not isinstance(topic, str):
            return
        raw = obj.get("payload")
        payload = as_text(raw) if isinstance(raw, str) else json.dumps(raw)
        self._last[topic] = payload
        for callback in list(self._subscribers.get(topic, ())):
            self._deliver(callback, Message(topic, payload))


class SocketCheckError(Exception):
    """A connection that does not work, with the reason a person can act on."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def check_socket(host: str, port: int, cert_path: str, key_path: str) -> None:
    """Connect as the integration would and wait for the controller to speak.

    Reasons: `cannot_connect` (refused, unreachable, timed out), `bad_certificate`
    (our certificate or key unreadable, or the controller does not accept it),
    `no_snapshot` (connected, and then nothing arrived).
    """
    loop = asyncio.get_running_loop()
    try:
        ctx = await loop.run_in_executor(None, _client_context, cert_path, key_path)
    except (OSError, ssl.SSLError) as exc:
        raise SocketCheckError("bad_certificate") from exc
    try:
        reader, writer = await _open(host, port, ctx)
    except ssl.SSLError as exc:
        raise SocketCheckError("bad_certificate") from exc
    except (OSError, TimeoutError) as exc:
        raise SocketCheckError("cannot_connect") from exc
    try:
        try:
            async with asyncio.timeout(SNAPSHOT_TIMEOUT):
                data = await reader.read(65536)
        except TimeoutError as exc:
            raise SocketCheckError("no_snapshot") from exc
        except (OSError, ssl.SSLError) as exc:
            # TLS 1.3 reports a rejected client certificate on the first read.
            raise SocketCheckError("bad_certificate") from exc
        if not data:
            # Closed straight after the handshake: how a controller treats a
            # key it does not hold.
            raise SocketCheckError("bad_certificate")
    finally:
        writer.close()
