"""The controller's local protocol: framing, then the transport over a socket."""
from __future__ import annotations

import asyncio
import json

import pytest
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError

from custom_components.i3_atom import transport_socket
from custom_components.i3_atom.transport import Message
from custom_components.i3_atom.transport_socket import (
    MessageSplitter,
    SocketCheckError,
    SocketTransport,
    check_socket,
    encode_message,
)

VALUE = "/devices/socket/events/A1B2/out/9/value"
COMMAND = "/devices/socket/commands/A1B2/out/9/set"


def _frame(topic: str, payload) -> bytes:
    return json.dumps({"topic": topic, "payload": payload}).encode()


def test_encode_ends_with_one_nul():
    data = encode_message("/devices/socket/commands/A1B2/out/9/set", "1")
    assert data.endswith(b"}\x00") and data.count(b"\x00") == 1
    assert json.loads(data[:-1]) == {
        "topic": "/devices/socket/commands/A1B2/out/9/set", "payload": "1"}


def test_two_objects_in_one_read():
    assert MessageSplitter().feed(b'{"a":1}{"b":2}') == [{"a": 1}, {"b": 2}]


def test_an_object_split_across_reads():
    splitter = MessageSplitter()
    assert splitter.feed(b'{"topic":"x","pay') == []
    assert splitter.feed(b'load":"1"}') == [{"topic": "x", "payload": "1"}]


def test_braces_inside_strings_do_not_split():
    raw = json.dumps({"payload": '{"a":"}"}'}).encode()
    assert MessageSplitter().feed(raw) == [{"payload": '{"a":"}"}'}]


def test_an_escaped_quote_inside_a_string():
    raw = json.dumps({"payload": 'say "}" now'}).encode()
    assert MessageSplitter().feed(raw) == [{"payload": 'say "}" now'}]


def test_nul_and_whitespace_between_objects_are_skipped():
    assert MessageSplitter().feed(b'\x00 {"a":1}\x00\n{"b":2}\x00') == [{"a": 1}, {"b": 2}]


def test_invalid_json_is_dropped_and_the_next_object_still_parses():
    assert MessageSplitter().feed(b'{not json}{"b":2}') == [{"b": 2}]


def test_a_multibyte_character_split_across_reads():
    raw = json.dumps({"payload": "кухня"}, ensure_ascii=False).encode()
    splitter = MessageSplitter()
    assert splitter.feed(raw[:12]) == []
    assert splitter.feed(raw[12:]) == [{"payload": "кухня"}]


# ── the transport over a real TLS socket ────────────────────────────────────

@pytest.fixture(autouse=True)
def quick_backoff(monkeypatch):
    monkeypatch.setattr(transport_socket, "BACKOFF_MIN", 0.01)
    monkeypatch.setattr(transport_socket, "BACKOFF_MAX", 0.05)
    monkeypatch.setattr(transport_socket, "START_GRACE", 0.2)
    monkeypatch.setattr(transport_socket, "PUBLISH_WAIT", 0.3)


@pytest.fixture
async def transport(hass, fake_controller):
    t = SocketTransport(hass, "127.0.0.1", fake_controller.port,
                        fake_controller.cert_path, fake_controller.key_path)
    await t.async_start()
    yield t
    await t.async_stop()


async def _until(predicate, timeout: float = 10.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_messages_from_the_controller_reach_subscribers(transport, fake_controller):
    seen: list[Message] = []
    await transport.async_subscribe(VALUE, seen.append)
    await fake_controller.send(_frame(VALUE, "1"))
    await _until(lambda: seen)
    assert seen == [Message(VALUE, "1")]


async def test_a_json_payload_is_passed_on_as_json_text(transport, fake_controller):
    seen: list[Message] = []
    await transport.async_subscribe(VALUE, seen.append)
    await fake_controller.send(_frame(VALUE, {"a": 1}))
    await _until(lambda: seen)
    assert json.loads(seen[0].payload) == {"a": 1}


async def test_publish_arrives_nul_terminated(transport, fake_controller):
    await transport.async_publish(COMMAND, "1")
    await _until(lambda: fake_controller.received)
    assert json.loads(fake_controller.received[0]) == {"topic": COMMAND, "payload": "1"}


async def test_a_snapshot_burst_in_one_read_is_delivered_in_order(transport, fake_controller):
    seen: list[str] = []
    await transport.async_subscribe(VALUE, lambda m: seen.append(m.payload))
    await fake_controller.send(b"".join(_frame(VALUE, str(n)) for n in range(5)))
    await _until(lambda: len(seen) == 5)
    assert seen == ["0", "1", "2", "3", "4"]


async def test_a_message_split_across_reads_is_delivered_once(transport, fake_controller):
    seen: list[Message] = []
    await transport.async_subscribe(VALUE, seen.append)
    raw = _frame(VALUE, "1")
    await fake_controller.send(raw[:20])
    await asyncio.sleep(0.05)
    assert seen == []
    await fake_controller.send(raw[20:])
    await _until(lambda: seen)
    assert len(seen) == 1


async def test_a_message_that_came_before_the_subscription_is_not_lost(transport, fake_controller):
    await fake_controller.send(_frame(VALUE, "1"))
    await asyncio.sleep(0.1)
    seen: list[Message] = []
    await transport.async_subscribe(VALUE, seen.append)
    assert seen == [Message(VALUE, "1")]


async def test_losing_the_connection_reports_false_then_reconnects_and_reports_true(
    transport, fake_controller
):
    states: list[bool] = []
    transport.on_connection(states.append)
    await fake_controller.drop()
    await _until(lambda: states[-1:] == [True] and len(states) >= 2)
    assert states[0] is False
    assert fake_controller.connections == 2
    assert transport.connected


async def test_start_with_nothing_listening_is_not_ready(hass, fake_controller):
    await fake_controller.stop()
    t = SocketTransport(hass, "127.0.0.1", fake_controller.port,
                        fake_controller.cert_path, fake_controller.key_path)
    with pytest.raises(ConfigEntryNotReady):
        await t.async_start()


async def test_check_socket_passes_when_the_controller_speaks(fake_controller):
    async def speak():
        await _until(lambda: fake_controller.connections)
        await fake_controller.send(_frame(VALUE, "1"))

    task = asyncio.create_task(speak())
    await check_socket("127.0.0.1", fake_controller.port,
                       fake_controller.cert_path, fake_controller.key_path)
    await task


async def test_check_socket_refused_is_cannot_connect(fake_controller):
    await fake_controller.stop()
    with pytest.raises(SocketCheckError) as err:
        await check_socket("127.0.0.1", fake_controller.port,
                           fake_controller.cert_path, fake_controller.key_path)
    assert err.value.reason == "cannot_connect"


async def test_check_socket_with_an_unknown_certificate_is_bad_certificate(
    fake_controller, tmp_path
):
    from tests.conftest import _make_cert
    other = _make_cert("someone else", tmp_path, "other")
    with pytest.raises(SocketCheckError) as err:
        await check_socket("127.0.0.1", fake_controller.port, *other)
    assert err.value.reason == "bad_certificate"


async def test_check_socket_with_an_unreadable_key_is_bad_certificate(fake_controller, tmp_path):
    junk = tmp_path / "junk.pem"
    junk.write_text("not a certificate")
    with pytest.raises(SocketCheckError) as err:
        await check_socket("127.0.0.1", fake_controller.port, str(junk), str(junk))
    assert err.value.reason == "bad_certificate"


async def test_check_socket_with_a_silent_controller_is_no_snapshot(
    fake_controller, monkeypatch
):
    monkeypatch.setattr(transport_socket, "SNAPSHOT_TIMEOUT", 0.3)
    with pytest.raises(SocketCheckError) as err:
        await check_socket("127.0.0.1", fake_controller.port,
                           fake_controller.cert_path, fake_controller.key_path)
    assert err.value.reason == "no_snapshot"


async def test_a_controller_that_closes_at_once_is_not_ready(hass, fake_controller):
    fake_controller.close_on_connect = True
    t = SocketTransport(hass, "127.0.0.1", fake_controller.port,
                        fake_controller.cert_path, fake_controller.key_path)
    with pytest.raises(ConfigEntryNotReady):
        await t.async_start()
    assert t.connected is False


async def test_a_controller_that_keeps_closing_is_asked_less_and_less_often(
    hass, fake_controller, monkeypatch
):
    """Accepting and then closing is how a controller refuses a key it does not
    hold; a link that opens is not a link that works, so the delay must grow."""
    monkeypatch.setattr(transport_socket, "BACKOFF_MIN", 0.05)
    monkeypatch.setattr(transport_socket, "BACKOFF_MAX", 0.4)
    t = SocketTransport(hass, "127.0.0.1", fake_controller.port,
                        fake_controller.cert_path, fake_controller.key_path)
    await t.async_start()
    fake_controller.close_on_connect = True
    await fake_controller.drop()
    try:
        await asyncio.sleep(1.5)
        # 0.05 s forever would be about thirty connections.
        assert fake_controller.connections <= 10
    finally:
        await t.async_stop()


async def _down(transport, fake_controller) -> None:
    await fake_controller.stop()
    await _wait(lambda: not transport.connected)


async def _wait(predicate, timeout: float = 10.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_publishing_with_no_link_fails_as_a_home_assistant_error(transport, fake_controller):
    await _down(transport, fake_controller)
    with pytest.raises(HomeAssistantError):
        await transport.async_publish(COMMAND, "1")


async def test_a_command_waits_for_the_link_to_come_back(transport, fake_controller):
    await _down(transport, fake_controller)
    task = asyncio.create_task(transport.async_publish(COMMAND, "1"))
    await asyncio.sleep(0.1)
    await fake_controller.restart()
    await task
    await _wait(lambda: fake_controller.received)
    assert json.loads(fake_controller.received[0])["payload"] == "1"


async def test_a_write_that_fails_is_a_home_assistant_error_not_an_os_error(transport):
    class Dead:
        def write(self, data): ...
        async def drain(self): raise ConnectionResetError("reset")
        def is_closing(self): return False
        def close(self): ...

    transport._writer = Dead()
    with pytest.raises(HomeAssistantError):
        await transport.async_publish(COMMAND, "1")


async def test_an_unexpected_error_in_the_reader_means_reconnect_not_silence(
    transport, fake_controller, monkeypatch
):
    seen: list[Message] = []
    await transport.async_subscribe(VALUE, seen.append)
    real_feed = MessageSplitter.feed
    calls = {"n": 0}

    def flaky(self, data):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("surprise")
        return real_feed(self, data)

    monkeypatch.setattr(MessageSplitter, "feed", flaky)
    await fake_controller.send(_frame(VALUE, "0"))
    await _wait(lambda: fake_controller.connections == 2)
    await fake_controller.send(_frame(VALUE, "1"))
    await _wait(lambda: seen)
    assert seen[-1].payload == "1"


async def test_stopping_during_the_reconnect_stops_the_connecting(
    transport, fake_controller
):
    await _down(transport, fake_controller)
    await transport.async_stop()
    await fake_controller.restart()
    await asyncio.sleep(0.2)
    assert fake_controller.connections == 1          # only the first, never a second


def test_a_frame_that_never_closes_is_reported_not_buffered_for_ever(monkeypatch):
    monkeypatch.setattr(transport_socket, "MAX_BUFFER", 64)
    splitter = MessageSplitter()
    assert splitter.feed(b'{"a":"' + b"x" * 100) == []
    assert splitter.overflowed is True


async def test_a_lost_frame_boundary_means_a_fresh_connection(
    transport, fake_controller, monkeypatch
):
    monkeypatch.setattr(transport_socket, "MAX_BUFFER", 64)
    await fake_controller.send(b'{"a":"' + b"x" * 100)
    await _wait(lambda: fake_controller.connections == 2)


async def test_a_link_that_goes_silent_is_replaced(hass, fake_controller, monkeypatch):
    """A router that drops a connection without a word: only silence tells."""
    monkeypatch.setattr(transport_socket, "IDLE_TIMEOUT", 0.6)   # past START_GRACE
    t = SocketTransport(hass, "127.0.0.1", fake_controller.port,
                        fake_controller.cert_path, fake_controller.key_path)
    await t.async_start()
    try:
        await _wait(lambda: fake_controller.connections >= 2)
    finally:
        await t.async_stop()
