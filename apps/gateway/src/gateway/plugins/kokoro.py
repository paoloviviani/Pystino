"""Kokoro-compatible text-to-speech providers.

Kokoro-FastAPI exposes the OpenAI speech shape at ``/audio/speech`` and voices
at ``/audio/voices``. The gateway does not load the model or depend on PyTorch:
the provider row names the HTTP service, and the generic OpenAI plugin already
carries authentication, payload shaping and response facts. This type exists so
the console can offer the integration explicitly and operators do not have to
choose the generic provider type for a speech endpoint.
"""

from __future__ import annotations

from typing import Any

import httpx

from gateway.models import ApiSurface
from gateway.plugins.base import ProbeResult
from gateway.plugins.generic import GenericOpenAIPlugin
from gateway.upstream import OpenAICompatibleUpstream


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

    def prepare_payload(self, payload: dict[str, Any], *, surface: ApiSurface) -> dict[str, Any]:
        """Ask for the whole file: Kokoro-FastAPI streams unless told not to, and
        a stream that fails part way has already answered 200."""
        payload = super().prepare_payload(payload, surface=surface)
        if surface is ApiSurface.SPEECH:
            payload["stream"] = False
        return payload

    async def fetch_catalogue(
        self, http: httpx.AsyncClient, url: str, api_key: str | None
    ) -> dict[str, Any]:
        """The service's models, each stated to be text to speech.

        Kokoro-FastAPI lists bare ids (``kokoro``, ``tts-1``), which discovery
        would otherwise offer as chat models.
        """
        from gateway.pricing import fetch_catalogue

        payload = await fetch_catalogue(http, url, api_key)
        listed = payload.get("data") if isinstance(payload, dict) else None
        return {
            "data": [
                {**entry, "task": "text-to-speech"}
                for entry in (listed if isinstance(listed, list) else [])
                if isinstance(entry, dict)
            ]
        }

    async def probe(
        self, upstream: OpenAICompatibleUpstream, client: httpx.AsyncClient
    ) -> ProbeResult:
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
