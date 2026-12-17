"""Wire shapes of the public contract (OpenAI Realtime transcription).

Source, read 2026-12-17: developers.openai.com/api/docs/guides/realtime-transcription.
Events this gateway sends: ``session.created``, ``session.updated``,
``input_audio_buffer.committed``, ``input_audio_buffer.cleared``,
``conversation.item.input_audio_transcription.delta`` / ``.completed`` /
``.failed``, ``error``, and one extension, ``pystino.transcription.usage``
(what the session cost, sent once just before the close).
"""

from __future__ import annotations

import uuid
from typing import Any


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:24]}"


def event(type_: str, **fields: Any) -> dict[str, Any]:
    return {"type": type_, "event_id": new_id("event"), **fields}


def error_event(
    code: str, message: str, *, kind: str = "invalid_request_error", param: str | None = None
) -> dict[str, Any]:
    return event("error", error={"type": kind, "code": code, "message": message, "param": param})


#: The code of the error sent for a model with no native live mode.
UNAVAILABLE_CODE = "realtime_transcription_unavailable"
UNAVAILABLE_MESSAGE = (
    "Live transcription isn't available for this model. Use POST /v1/audio/transcriptions "
    "to transcribe a recording."
)
