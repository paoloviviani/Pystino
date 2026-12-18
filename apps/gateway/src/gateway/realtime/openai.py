"""OpenAI's own Realtime transcription session, as a pass-through (ADR 0146).

OpenAI's ``wss://api.openai.com/v1/realtime?intent=transcription`` is the
contract this gateway serves (ADR 0146, "Public surface"), so the adapter is the
Pystino one (``PystinoLive``: the same events both ways, ``session.update`` with
``type: transcription``, base64 PCM16) minus what only another Pystino speaks:
the model goes in ``session.update`` and not in the URL, there is no
``keywords`` field and no end-of-session usage event. The session is billed on
the audio received, from this gateway's own price.

**Not run against OpenAI.** It is written from OpenAI's guide as read on
2026-12-17 (see ADR 0146) and tested against an in-process fake of it; no
OpenAI key was available to run it for real. The model name OpenAI wants
(``gpt-live-transcribe``, ``gpt-transcribe``) is the model row's upstream name.
"""

from __future__ import annotations

from gateway.realtime.pystino import PystinoLive


class OpenAILive(PystinoLive):
    model_in_query = False
    pystino_extensions = False
