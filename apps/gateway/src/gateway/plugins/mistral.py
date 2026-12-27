"""The first-party Mistral API."""

from __future__ import annotations

from typing import Any

from gateway.models import ApiSurface
from gateway.plugins.generic import GenericOpenAIPlugin
from gateway.protocols import REASONING_FIELDS


#: What clients put reasoning in on an assistant message: the plain-text fields,
#: and OpenRouter's structured copy of the same text, which is dropped.
_DROPPED_FIELDS = (*REASONING_FIELDS, "reasoning_details")


class MistralPlugin(GenericOpenAIPlugin):
    """Mistral's own API: an OpenAI-compatible endpoint with its own host.

    Bearer auth and standard usage reporting, so it subclasses the generic
    plugin. Its one quirk: unknown fields are refused with 422
    (``extra_forbidden``), including the ``reasoning_content`` that
    OpenAI-style clients send back on earlier assistant messages.
    """

    name = "mistral"
    label = "Mistral (direct)"
    description = "Mistral's own API, OpenAI-compatible. Billed from the configured prices."
    default_base_url: str | None = "https://api.mistral.ai/v1"
    #: Mistral's native live transcription WebSocket
    #: (``/audio/transcriptions/realtime``), translated to the OpenAI Realtime
    #: transcription contract by ``gateway.realtime.mistral`` (ADR 0146).
    realtime_transcription = "mistral"

    def prepare_payload(self, payload: dict[str, Any], *, surface: ApiSurface) -> dict[str, Any]:
        """Usage on streams, and earlier reasoning in Mistral's own shape."""
        payload = super().prepare_payload(payload, surface=surface)
        messages = payload.get("messages")
        if surface is ApiSurface.CHAT_COMPLETIONS and isinstance(messages, list):
            # A new list of new messages: the caller's are reused by failover.
            payload["messages"] = [_replay_reasoning(message) for message in messages]
        return payload

    def supports_realtime_transcription(
        self, upstream_model: str, stored_features: tuple[str, ...]
    ) -> bool:
        """Only the ``...-realtime-...`` Voxtral models have the live socket.

        The same key serves batch models (``voxtral-mini-latest``) that do not,
        and Mistral publishes no listing flag for it, so the name decides; no
        stored feature can turn a batch model live.
        """
        return "realtime" in upstream_model.lower()


def _replay_reasoning(message: Any) -> Any:
    """An assistant message with its reasoning as a ``thinking`` content part.

    That part, ahead of the text, is how Mistral documents replaying reasoning;
    its assistant message has no field for it. Run after redaction, which reads
    the reasoning fields and not the inside of a thinking part.
    """
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return message
    if not any(name in message for name in _DROPPED_FIELDS):
        return message
    rest = {name: value for name, value in message.items() if name not in _DROPPED_FIELDS}
    reasoning = next(
        (
            value
            for name in REASONING_FIELDS
            if isinstance(value := message.get(name), str) and value
        ),
        None,
    )
    if reasoning is None:
        return rest
    content = message.get("content")
    if content is None or content == "":
        parts = []
    elif isinstance(content, str):
        parts = [{"type": "text", "text": content}]
    elif isinstance(content, list) and not any(
        isinstance(part, dict) and part.get("type") == "thinking" for part in content
    ):
        parts = content
    else:
        return rest
    thinking = {"type": "thinking", "thinking": [{"type": "text", "text": reasoning}]}
    rest["content"] = [thinking, *parts]
    return rest
