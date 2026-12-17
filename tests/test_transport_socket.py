"""The controller's local protocol: framing, then the transport over a socket."""
from __future__ import annotations

import json

from custom_components.i3_atom.transport_socket import MessageSplitter, encode_message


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
