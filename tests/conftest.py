"""Home Assistant with a mocked MQTT broker, and the integration's clocks."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.i3_atom.const import DOMAIN


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def own_config_dir(hass, tmp_path):
    """Each test gets its own config folder. The harness's is shared, and a file
    one test writes there (a site's names, a stored certificate) would otherwise
    be found by the next."""
    hass.config.config_dir = str(tmp_path)


@pytest.fixture
async def mqtt_mock(hass: HomeAssistant, mqtt_mock):
    """The harness's MQTT mock, minus the timer it leaves behind.

    The mocked client keeps the real one's one-second misc loop running after
    the test, and the harness's own lingering-timer check then fails on it - a
    test that requests nothing but `mqtt_mock` does it, with this integration
    not loaded at all.
    """
    yield mqtt_mock
    client = getattr(hass.data.get("mqtt"), "client", None)
    if client is not None and client._misc_timer is not None:
        client._misc_timer.cancel()
        client._misc_timer = None


@dataclass
class Clock:
    """The monotonic and wall clocks the hub judges liveness and boots by."""

    now: float = 1_000.0
    wall: float = 1_760_000_000.0

    def advance(self, seconds: float) -> None:
        self.now += seconds
        self.wall += seconds


@pytest.fixture
def clock(monkeypatch) -> Clock:
    c = Clock()
    monkeypatch.setattr("custom_components.i3_atom._now", lambda: c.now)
    monkeypatch.setattr("custom_components.i3_atom._wall", lambda: c.wall)
    return c


@pytest.fixture
async def setup_i3(
    hass: HomeAssistant, mqtt_mock, clock
) -> Callable[[dict], Awaitable[ConfigEntry]]:
    """Set the integration up from an `i3_atom:` block, as YAML would."""

    async def _setup(conf: dict) -> ConfigEntry:
        assert await async_setup_component(hass, DOMAIN, {DOMAIN: conf})
        if not hass.config_entries.async_entries(DOMAIN):
            result = await hass.config_entries.flow.async_init(
                DOMAIN, context={"source": "user"})
            await hass.config_entries.flow.async_configure(
                result["flow_id"], {"transport": "mqtt"})
        await hass.async_block_till_done()
        entries = hass.config_entries.async_entries(DOMAIN)
        assert len(entries) == 1
        return entries[0]

    return _setup


class FakeTransport:
    """A transport with no wire: what the hub subscribes to is kept, what it
    publishes is recorded, and a test delivers a controller's message by hand."""

    client_id = "socket"

    def __init__(self) -> None:
        self.subscriptions: dict[str, list] = {}
        self.published: list[tuple[str, str]] = []
        self.started = False
        self.stopped = False
        self._connection: list = []
        self.connected = True

    async def async_start(self) -> None:
        self.started = True

    async def async_stop(self) -> None:
        self.stopped = True

    async def async_subscribe(self, topic, callback):
        self.subscriptions.setdefault(topic, []).append(callback)
        return lambda: self.subscriptions[topic].remove(callback)

    async def async_publish(self, topic: str, payload: str) -> None:
        self.published.append((topic, payload))

    def on_connection(self, callback):
        self._connection.append(callback)
        return lambda: self._connection.remove(callback)

    def deliver(self, topic: str, payload: str) -> None:
        from custom_components.i3_atom.transport import Message
        for callback in list(self.subscriptions.get(topic, ())):
            callback(Message(topic, payload))

    def set_connected(self, connected: bool) -> None:
        self.connected = connected
        for callback in list(self._connection):
            callback(connected)


@pytest.fixture
def fake_transport(monkeypatch) -> FakeTransport:
    transport = FakeTransport()
    monkeypatch.setattr(
        "custom_components.i3_atom._build_transport", lambda *_args: transport)
    return transport


# ── a controller's local socket, for the socket transport ──────────────────

def _make_cert(common_name: str, tmp_path, stem: str) -> tuple[str, str]:
    """A throwaway self-signed certificate and key, written under tmp_path.

    Generated per test run and never committed."""
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .sign(key, hashes.SHA256()))
    cert_path = tmp_path / f"{stem}.pem"
    key_path = tmp_path / f"{stem}.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption()))
    return str(cert_path), str(key_path)


class FakeController:
    """A TLS server that wants a client certificate, like the controller."""

    def __init__(self, cert_path: str, key_path: str) -> None:
        self.cert_path, self.key_path = cert_path, key_path   # the client's pair
        self.port = 0
        self.received: list[bytes] = []                       # one per NUL-terminated frame
        self.connections = 0
        self._writers: list = []
        self._server = None
        self._buffer = b""
        self.close_on_connect = False       # how a controller treats a key it does not hold

    async def start(self, server_cert: tuple[str, str], trusted_client_cert: str, port: int = 0):
        self._start_args = (server_cert, trusted_client_cert)
        import asyncio
        import ssl

        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*server_cert)
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(trusted_client_cert)
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", port, ssl=ctx)
        # A client whose certificate is refused is an expected event here, but
        # asyncio reports it as an error that fails the test; pass on only it.
        loop = asyncio.get_running_loop()
        self._previous_handler = loop.get_exception_handler()

        def handler(lp, context):
            if isinstance(context.get("exception"), ssl.SSLError):
                return
            if self._previous_handler is not None:
                self._previous_handler(lp, context)
            else:
                lp.default_exception_handler(context)

        loop.set_exception_handler(handler)
        self.port = self._server.sockets[0].getsockname()[1]

    async def _handle(self, reader, writer) -> None:
        self.connections += 1
        if self.close_on_connect:
            writer.close()
            return
        self._writers.append(writer)
        try:
            while data := await reader.read(65536):
                self._buffer += data
                *frames, self._buffer = self._buffer.split(b"\x00")
                self.received.extend(frames)
        except (ConnectionError, OSError):
            pass

    async def send(self, data: bytes) -> None:
        for writer in list(self._writers):
            if writer.is_closing():
                self._writers.remove(writer)
                continue
            try:
                writer.write(data)
                await writer.drain()
            except ConnectionError:
                self._writers.remove(writer)

    async def drop(self) -> None:
        """Close every connection, as a rebooting controller does."""
        for writer in self._writers:
            writer.close()
        self._writers.clear()

    async def restart(self) -> None:
        """Listen again on the same port, after `stop`."""
        server_cert, trusted = self._start_args
        await self.start(server_cert, trusted, port=self.port)

    async def stop(self) -> None:
        import asyncio
        asyncio.get_running_loop().set_exception_handler(self._previous_handler)
        await self.drop()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()


@pytest.fixture
async def fake_controller(tmp_path, socket_enabled):
    client = _make_cert("Self-Signed ESP32 TCP SSL", tmp_path, "client")
    server = _make_cert("i3engineering", tmp_path, "server")
    controller = FakeController(*client)
    await controller.start(server, trusted_client_cert=client[0])
    yield controller
    await controller.stop()
