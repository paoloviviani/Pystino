"""The adapter each plugin names with ``realtime_transcription``."""

from __future__ import annotations

from gateway.realtime.mistral import MistralLive
from gateway.realtime.pystino import PystinoLive

ADAPTERS: dict[str, type[MistralLive] | type[PystinoLive]] = {
    "mistral": MistralLive,
    "pystino": PystinoLive,
}
