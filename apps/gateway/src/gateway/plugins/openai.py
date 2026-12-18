"""The first-party OpenAI API."""

from __future__ import annotations

from gateway.plugins.base import REALTIME_TRANSCRIPTION
from gateway.plugins.generic import GenericOpenAIPlugin


class OpenAIPlugin(GenericOpenAIPlugin):
    """OpenAI's own API.

    The whole difference from the generic plugin is the endpoint to pre-fill:
    the wire shape, the bearer auth, and the ask-for-usage-on-streams behaviour
    are the ones every other OpenAI-compatible endpoint copied in the first
    place. It reports tokens, never a charge, so billing is from the configured
    prices — the same rule the generic plugin states.
    """

    name = "openai"
    label = "OpenAI (direct)"
    description = (
        "OpenAI's own API. Billed from the configured prices — the API reports "
        "tokens, not a charge."
    )
    default_base_url: str | None = "https://api.openai.com/v1"
    #: OpenAI's own Realtime transcription session (``/v1/realtime?intent=
    #: transcription``), the contract this gateway serves, passed through
    #: (``gateway.realtime.openai``, ADR 0146).
    realtime_transcription = "openai"

    def supports_realtime_transcription(
        self, upstream_model: str, stored_features: tuple[str, ...]
    ) -> bool:
        """Live when the administrator marked the model so.

        Which OpenAI transcription models take a live session is OpenAI's to
        change (``gpt-live-transcribe`` and ``gpt-transcribe`` do; ``whisper-1``
        does not) and its listing carries no flag, so the model row says it,
        through the ``realtime_transcription`` feature.
        """
        return REALTIME_TRANSCRIPTION in stored_features
