"""What a live-transcription adapter looks like to the session core.

An adapter owns one upstream live connection (or one per turn) and speaks that
upstream's protocol. The core knows only these shapes, so the limits, the
back-pressure and the metering are written once.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol


@dataclass(frozen=True, slots=True)
class Delta:
    """Append-only text for the turn in progress."""

    text: str


@dataclass(frozen=True, slots=True)
class Completed:
    """The whole transcript of the oldest committed turn."""

    text: str


@dataclass(frozen=True, slots=True)
class Failed:
    """The oldest committed turn could not be transcribed; the session goes on."""

    message: str
    code: str | None = None


@dataclass(frozen=True, slots=True)
class Usage:
    """What the upstream says the session cost (a Pystino upstream only)."""

    cost: Decimal
    currency: str


class UpstreamFailure(Exception):
    """The upstream connection failed: the session ends with an ``error`` and a 1011 close."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


Event = Delta | Completed | Failed | Usage


class LiveUpstream(Protocol):
    """One session's worth of upstream live transcription."""

    async def audio(self, pcm: bytes) -> None:
        """Send PCM16 mono audio (the session's rate), opening the upstream if needed."""

    async def commit(self) -> None:
        """End the current turn: its transcript is wanted."""

    async def clear(self) -> None:
        """Drop the current turn's audio."""

    async def end(self) -> Usage | None:
        """Finish gracefully; return the upstream's reported charge if it gives one."""

    async def aclose(self) -> None:
        """Release the connection(s) now, whatever state they are in."""

    def events(self) -> AsyncIterator[Event]:
        """Translated upstream events, until the adapter is closed.

        Raises :class:`UpstreamFailure` when the upstream breaks.
        """
