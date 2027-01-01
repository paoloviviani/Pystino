"""Self-hosted OpenAI-compatible servers: vLLM, SGLang, llama.cpp and Ollama.

A provider's *type* is its protocol, and all four speak the OpenAI one, so none
is a new type: each is a catalogue entry (``catalogue_data/providers.d/``) whose
plugin names the vendor's quirks, the way Cortecs and Melious do.

What they have in common, and what separates them from a hosted API:

* **No price.** The hardware is the administrator's own, so every model the
  server lists is imported free (zero rates). The ledger still counts tokens, so
  quotas and usage reports work.
* **No address of their own.** The administrator types the server's URL.
* **A key is optional.** A server started without ``--api-key`` needs none.
* **Capabilities depend on the server or model** (tool-call and reasoning
  parsers, ``--jinja``, or Ollama's ``/api/show`` manifest), so the console
  probes the server when its models are listed or imported
  (``gateway/server_probe.py``) and proposes what it found.

The plugin only declares the facts: the flavour the probe should speak, how to
enrich Ollama's bare ``/v1/models`` list from ``/api/show``, and where an
upstream needs the request shaped differently (SGLang's DeepSeek V4).
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

from gateway.models import ApiSurface
from gateway.plugins.base import REALTIME_TRANSCRIPTION, ProbeResult
from gateway.plugins.generic import GenericOpenAIPlugin
from gateway.server_probe import (
    LLAMACPP,
    OLLAMA,
    OLLAMA_SHOW_CONCURRENCY,
    SGLANG,
    VLLM,
    fetch_ollama_show,
    parse_ollama_show,
    root_url,
)
from gateway.upstream import UpstreamError

if TYPE_CHECKING:
    import httpx

    from gateway.upstream import OpenAICompatibleUpstream


class SelfHostedPlugin(GenericOpenAIPlugin):
    """The shared base: free models, an optional key, probe-able."""

    #: Read with ``getattr`` by the discovery and import code: models this
    #: provider lists are imported at zero rates, and its server is probed.
    self_hosted = True
    requires_api_key = False
    default_base_url: str | None = None
    #: Which server the probe should speak to. Set by each subclass.
    flavour: str = ""


class VllmPlugin(SelfHostedPlugin):
    name = "vllm"
    label = "vLLM"
    description = (
        "A vLLM server you run yourself, OpenAI-compatible. Models are free to the "
        "gateway; tools and reasoning need the server's parser flags."
    )
    flavour = VLLM
    #: vLLM's live transcription WebSocket (``/v1/realtime``: Voxtral Mini 4B
    #: Realtime), translated to the OpenAI Realtime transcription contract by
    #: ``gateway.realtime.vllm`` (ADR 0146).
    realtime_transcription = "vllm"

    def supports_realtime_transcription(
        self, upstream_model: str, stored_features: tuple[str, ...]
    ) -> bool:
        """Live when the administrator marked the model so.

        Nothing in vLLM's ``/v1/models`` says which served model has the live
        route (it exists for streaming architectures only), and the name cannot
        tell, so the model carries the ``realtime_transcription`` feature the
        operator set on it (the model's "Other features" in the console), as
        ``tool_images`` is set. The flag only counts on a ``transcription``
        model of this provider type: a server with no such route answers the
        upgrade with an error the session reports.
        """
        return REALTIME_TRANSCRIPTION in stored_features


class LlamaCppPlugin(SelfHostedPlugin):
    name = "llamacpp"
    label = "llama.cpp"
    description = (
        "A llama.cpp llama-server you run yourself, OpenAI-compatible. Models are free "
        "to the gateway; tools need the server's --jinja flag."
    )
    flavour = LLAMACPP


#: A served name that is DeepSeek V4 (``deepseek-ai/DeepSeek-V4-Flash`` and the
#: like). Matched on the name because SGLang's DeepSeek V4 path is chosen by the
#: server's parsers, which the gateway cannot see.
_DEEPSEEK_V4 = re.compile(r"deepseek[-_ ]?v4", re.IGNORECASE)


class SglangPlugin(SelfHostedPlugin):
    name = "sglang"
    label = "SGLang"
    description = (
        "An SGLang server you run yourself, OpenAI-compatible. Models are free to the "
        "gateway; tools and reasoning need the server's parser flags."
    )
    flavour = SGLANG

    def prepare_payload(self, payload: dict[str, Any], *, surface: ApiSurface) -> dict[str, Any]:
        """Usage on streams, and DeepSeek V4's thinking switch.

        SGLang serves DeepSeek V4 through its own chat encoding, which thinks only
        when ``chat_template_kwargs.thinking`` is true (server default: off). The
        effort itself is passed through unchanged (a live DeepSeek V4 on SGLang
        accepts ``medium`` and reasons), so for an effort, whether the client's or
        the model's gateway-side default:

        * ``none`` turns thinking off and sends no effort;
        * any other effort switches ``thinking`` on, and is sent as it is.

        Only for a model whose name says DeepSeek V4. A client's own
        ``chat_template_kwargs.thinking`` is never overwritten.
        """
        payload = super().prepare_payload(payload, surface=surface)
        if surface is not ApiSurface.CHAT_COMPLETIONS:
            return payload
        if not _DEEPSEEK_V4.search(str(payload.get("model") or "")):
            return payload
        effort = payload.get("reasoning_effort")
        if not isinstance(effort, str):
            return payload
        kwargs = dict(payload.get("chat_template_kwargs") or {})
        kwargs.setdefault("thinking", effort != "none")
        payload["chat_template_kwargs"] = kwargs
        if effort == "none":
            payload.pop("reasoning_effort")
        return payload


def _ollama_root_from_catalogue_url(url: str) -> str:
    """Derive Ollama's root URL from a ``.../v1/models`` catalogue URL."""
    parts = urlsplit(url.strip())
    path = parts.path.rstrip("/")
    if path.endswith("/models"):
        path = path[: -len("/models")]
    return root_url(urlunsplit((parts.scheme, parts.netloc, path, "", "")))


class OllamaSelfHostedPlugin(SelfHostedPlugin):
    name = "ollama-self-hosted"
    label = "Ollama (self-hosted)"
    description = (
        "An Ollama server you run yourself, OpenAI-compatible. Models are free to the "
        "gateway; context length, task and capabilities are read from /api/show."
    )
    flavour = OLLAMA

    async def fetch_catalogue(
        self, http: httpx.AsyncClient, url: str, api_key: str | None
    ) -> dict[str, Any]:
        """Fetch ``/v1/models`` and enrich each entry from ``POST /api/show``.

        Ollama's ``/v1/models`` returns bare ids with ``owned_by: "library"``
        and no task, context length or capabilities, which causes embedding
        models without ``embed`` in the name (``bge-m3``, ``all-minilm``) to
        land as chat models. ``/api/show`` reads the manifest without loading
        the model into VRAM; failures degrade quietly to the bare listing.
        """
        from gateway.pricing import _catalogue_entries, fetch_catalogue

        payload = await fetch_catalogue(http, url, api_key)
        entries = [entry for entry in _catalogue_entries(payload) if isinstance(entry, dict)]
        root = _ollama_root_from_catalogue_url(url)

        gate = asyncio.Semaphore(OLLAMA_SHOW_CONCURRENCY)
        show_by_id: dict[str, dict[str, Any] | None] = {}

        async def enrich(raw: dict[str, Any]) -> dict[str, Any]:
            entry = dict(raw)
            model_id = entry.get("id")
            if not isinstance(model_id, str) or not model_id:
                return entry
            async with gate:
                show = await fetch_ollama_show(http, root, api_key, model_id)
            show_by_id[model_id] = show
            if show is None:
                return entry
            info = parse_ollama_show(show)
            if info.context_window is not None:
                entry.setdefault("context_length", info.context_window)
            if info.capabilities is not None:
                input_modalities = list(info.input_modalities)
                if info.is_embedding:
                    entry["input_modalities"] = input_modalities
                    entry["output_modalities"] = ["embeddings"]
                elif "decision" in info.capabilities:
                    tags = entry.get("tags")
                    entry["tags"] = [*(tags if isinstance(tags, list) else []), "decision"]
                    entry["input_modalities"] = input_modalities
                    entry["output_modalities"] = ["text"]
                elif "speech" in info.capabilities:
                    tags = entry.get("tags")
                    entry["tags"] = [*(tags if isinstance(tags, list) else []), "speech"]
                    entry["input_modalities"] = input_modalities
                    entry["output_modalities"] = ["audio"]
                elif "image" in info.capabilities:
                    entry["input_modalities"] = input_modalities
                    entry["output_modalities"] = ["image"]
                else:
                    entry["input_modalities"] = input_modalities
                    entry["output_modalities"] = ["text"]
                    features = [
                        feature
                        for feature, supported in (
                            ("tools", info.tools),
                            ("reasoning", info.reasoning),
                        )
                        if supported
                    ]
                    if features:
                        entry["supported_features"] = features
                blocked: list[str] = []
                if info.unsupported_capabilities:
                    blocked.append(
                        "Ollama capability "
                        + ", ".join(info.unsupported_capabilities)
                        + " is not supported by this provider integration"
                    )
                if info.has_unsupported_task:
                    blocked.append(
                        "Ollama did not declare exactly one completion or embedding task"
                    )
                if blocked:
                    entry["blocked_reason"] = "; ".join(blocked) + "."
            return entry

        enriched = list(await asyncio.gather(*(enrich(entry) for entry in entries)))
        return {"data": enriched, "_ollama_show": show_by_id}

    async def probe(
        self, upstream: OpenAICompatibleUpstream, client: httpx.AsyncClient
    ) -> ProbeResult:
        """Test ``/models``, and when ``/v1`` was omitted check if Ollama answers at root."""
        result = await upstream.default_probe()
        if result.ok or result.status_code != 404:
            return result
        base = upstream.base_url.rstrip("/")
        if base.endswith("/v1"):
            return result
        try:
            ver = await upstream.get_json("/api/version")
            version = (ver.payload or {}).get("version") if ver.ok else None
            if isinstance(version, str) and version.strip():
                return ProbeResult(
                    ok=False,
                    status_code=404,
                    detail=(
                        f"Ollama {version} is running here, but /models answered 404 — "
                        f"add /v1 to the base URL (e.g. {base}/v1)"
                    ),
                )
            root_resp = await upstream.get_json("/")
            if root_resp.ok and b"ollama is running" in root_resp.raw.lower():
                return ProbeResult(
                    ok=False,
                    status_code=404,
                    detail=(
                        "Ollama is running here, but /models answered 404 — "
                        f"add /v1 to the base URL (e.g. {base}/v1)"
                    ),
                )
        except UpstreamError:
            pass
        return result
