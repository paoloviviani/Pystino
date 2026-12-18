"""The adapter each plugin names with ``realtime_transcription``."""

from __future__ import annotations

from gateway.realtime.mistral import MistralLive
from gateway.realtime.openai import OpenAILive
from gateway.realtime.pystino import PystinoLive
from gateway.realtime.vllm import VllmLive

ADAPTERS: dict[str, type[MistralLive] | type[PystinoLive] | type[VllmLive]] = {
    "mistral": MistralLive,
    "openai": OpenAILive,
    "pystino": PystinoLive,
    "vllm": VllmLive,
}
