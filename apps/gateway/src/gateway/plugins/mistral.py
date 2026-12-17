"""The first-party Mistral API."""

from __future__ import annotations

from gateway.plugins.generic import GenericOpenAIPlugin


class MistralPlugin(GenericOpenAIPlugin):
    """Mistral's own API: an OpenAI-compatible endpoint with its own host.

    Bearer auth, standard usage reporting, no vendor quirks worth a plugin
    beyond the address — which is exactly why it subclasses the generic plugin
    instead of copying it.
    """

    name = "mistral"
    label = "Mistral (direct)"
    description = "Mistral's own API, OpenAI-compatible. Billed from the configured prices."
    default_base_url: str | None = "https://api.mistral.ai/v1"
    #: Mistral's native live transcription WebSocket
    #: (``/audio/transcriptions/realtime``), translated to the OpenAI Realtime
    #: transcription contract by ``gateway.realtime.mistral`` (ADR 0146).
    realtime_transcription = "mistral"

    def supports_realtime_transcription(
        self, upstream_model: str, stored_features: tuple[str, ...]
    ) -> bool:
        """Only the ``...-realtime-...`` Voxtral models have the live socket.

        The same key serves batch models (``voxtral-mini-latest``) that do not,
        and Mistral publishes no listing flag for it, so the name decides; no
        stored feature can turn a batch model live.
        """
        return "realtime" in upstream_model.lower()
