"""How the integration reaches a controller.

A transport carries topics and payloads and nothing else. Which topics exist,
what they mean and when a controller counts as live are the hub's and the
model's business; the same topic tree is served over MQTT and over the
controller's own local socket, so none of that depends on which one is used.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from homeassistant.core import CALLBACK_TYPE


@dataclass(frozen=True)
class Message:
    """One message received, its payload already decoded and stripped."""

    topic: str
    payload: str


def as_text(payload) -> str:
    if isinstance(payload, bytes):
        return payload.decode("utf-8", "replace").strip()
    return str(payload).strip()


class Transport(Protocol):
    #: The id the model's topic functions build the topic root from.
    client_id: str

    async def async_start(self) -> None:
        """Make the transport usable; raise ConfigEntryNotReady if it is not."""

    async def async_stop(self) -> None: ...

    async def async_subscribe(
        self, topic: str, callback: Callable[[Message], None]
    ) -> CALLBACK_TYPE: ...

    async def async_publish(self, topic: str, payload: str) -> None: ...

    def on_connection(self, callback: Callable[[bool], None]) -> CALLBACK_TYPE:
        """Call `callback(connected)` whenever the link goes up or down."""

    @property
    def connected(self) -> bool: ...
