"""Kokoro-compatible text-to-speech providers.

Kokoro-FastAPI exposes the OpenAI speech shape at ``/audio/speech`` and voices
at ``/audio/voices``. The gateway does not load the model or depend on PyTorch:
the provider row names the HTTP service, and the generic OpenAI plugin already
carries authentication, payload shaping and response facts. This type exists so
the console can offer the integration explicitly and operators do not have to
choose the generic provider type for a speech endpoint.
"""

from __future__ import annotations

from gateway.plugins.base import ProbeResult
from gateway.plugins.generic import GenericOpenAIPlugin


class KokoroPlugin(GenericOpenAIPlugin):
    name = "kokoro"
    label = "Kokoro"
    description = (
        "A Kokoro-compatible speech service, such as Kokoro-FastAPI. Models are "
        "priced on the input text; the service returns an audio file."
    )
    # The service is operator-run in the intended deployment. Its API key is
    # optional, as it is in Kokoro-FastAPI; a provider row may still add one.
    self_hosted = True
    requires_api_key = False

    async def probe(self, upstream, _client) -> ProbeResult:
        """Check the documented voices route, which needs no model-list endpoint."""
        try:
            response = await upstream.get_json("/audio/voices")
        except Exception as exc:
            return ProbeResult(ok=False, detail=f"could not reach {upstream.base_url}: {exc}")
        if response.status_code >= 400:
            return ProbeResult(
                ok=False,
                status_code=response.status_code,
                detail=f"the provider answered {response.status_code}",
            )
        voices = (response.payload or {}).get("voices") or []
        if not isinstance(voices, list):
            return ProbeResult(ok=False, detail="the provider returned an invalid voice list")
        ids = tuple(
            str(entry.get("id")) if isinstance(entry, dict) else entry
            for entry in voices
            if isinstance(entry, str) or (isinstance(entry, dict) and entry.get("id"))
        )
        return ProbeResult(
            ok=True,
            status_code=response.status_code,
            detail=f"reachable; the provider offers {len(ids)} voice(s)",
            sample=ids[:5],
        )
