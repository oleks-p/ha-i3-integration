"""The controller reached over its own local socket.

The controller serves the same topic tree it publishes to MQTT on a TCP port
secured with mutual TLS, and sends a full snapshot of its state to every new
client. Messages are JSON objects. A message sent TO the controller must end
with a single NUL byte or it is silently ignored; messages FROM it are
concatenated objects with nothing between them, so they are split by
matching braces - ignoring any inside a string.
"""
from __future__ import annotations

import json

#: A message larger than this is not one: it means the framing is lost.
MAX_BUFFER = 4 * 1024 * 1024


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
        return found

    @staticmethod
    def _decode(raw: bytes) -> dict | None:
        try:
            obj = json.loads(raw.decode("utf-8"))
        except ValueError:
            return None
        return obj if isinstance(obj, dict) else None
