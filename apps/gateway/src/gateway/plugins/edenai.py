"""Eden AI: a unified gateway to many model vendors behind an OpenAI-shaped API.

Read from Eden AI's documentation and its public model lists on 2026-12-03
(sources in ``catalogue_data/providers.d/edenai.yaml``). **Not measured with an
account key**: no Eden AI key was available, so request and response behaviour
on the key-protected routes is as documented, not as observed. What was observed
is the unauthenticated ``GET /v3/models`` family, which answers without a key.

Findings that drive the code:

* **The base URL is ``https://api.edenai.run/v3``.** Chat completions, embeddings,
  ``/audio/transcriptions``, ``/images/generations`` and ``/rerank`` hang off it
  in the OpenAI (rerank: Cohere v2) shape, Bearer auth, so the generic request
  handling applies unchanged. An EU host, ``https://api.eu.edenai.run/v3``, is
  the same API with the same key, restricted to EU-cleared providers.
* **The model list is not OpenAI's.** ``GET /v3/models`` answers
  ``{"object": "list", "data": [...]}`` but each entry carries ``pricing`` in **USD
  per token** (``input_cost_per_token``), ``capabilities`` (``supports_*`` flags
  and modalities), ``context_length`` and ``max_output_tokens``, and the chat,
  embedding and transcription models are on separate lists. The default parser
  would read none of the prices (wrong key names, wrong unit), so ``fetch_catalogue``
  reshapes them. A model id is a routable name (``gpt-5.6-sol``, ``~claude-sonnet-latest``,
  Eden picks the provider) or ``provider/model`` (pins one); discovery lists the
  routable names, priced at the **cheapest** endpoint's rate.
* **Cost is not read.** Eden says every response carries a ``cost`` in USD, but
  its OpenAPI schema defines no such field in a chat ``usage`` block and it was not
  observed, so the gateway bills from the configured prices, as for Melious.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any

from gateway.plugins.generic import GenericOpenAIPlugin

if TYPE_CHECKING:
    import httpx

#: USD per token to USD per million tokens, and per second to per minute.
_PER_MTOK = Decimal(1_000_000)
_PER_MINUTE = Decimal(60)

#: Each list's path under the base URL and what its models are. Chat is the
#: primary list; a failure of the others only leaves their models out.
_EMBEDDING_PATH = "/embeddings/models"
_TRANSCRIPTION_PATH = "/audio/transcriptions/models"


def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value))
    except (ArithmeticError, ValueError, TypeError):
        return None


def _rate(value: Any, factor: Decimal) -> str | None:
    amount = _decimal(value)
    return None if amount is None or amount < 0 else format(amount * factor, "f")


def _entry(model: dict[str, Any], mode: str) -> dict[str, Any] | None:
    """One Eden AI list entry as ``parse_catalogue`` reads it."""
    model_id = model.get("id")
    if not isinstance(model_id, str) or not model_id or model_id.startswith("policy/"):
        # A routing policy of the caller's own: not a model with a price.
        return None
    quoted = model.get("pricing")
    quoted = quoted if isinstance(quoted, dict) else {}
    capabilities = model.get("capabilities")
    capabilities = capabilities if isinstance(capabilities, dict) else {}

    entry: dict[str, Any] = {"id": model_id}
    pricing: dict[str, Any] = {"currency": "USD"}
    if mode == "chat":
        # Chat-mode models answer text on /chat/completions; an image model has
        # its own list and route and is not discovered here.
        entry["output_modalities"] = ["text"]
    elif mode == "embedding":
        entry["output_modalities"] = ["embeddings"]
    else:
        entry["tags"] = ["Transcription"]
    if isinstance(capabilities.get("input_modalities"), list) and mode == "chat":
        entry["input_modalities"] = capabilities["input_modalities"]
    for key in ("context_length", "max_output_tokens"):
        if isinstance(model.get(key), int) and not isinstance(model[key], bool):
            entry[key] = model[key]

    if mode == "transcription":
        per_minute = _rate(quoted.get("input_cost_per_second"), _PER_MINUTE)
        if per_minute is None:
            return None
        pricing["per_minute"] = per_minute
    else:
        input_rate = _rate(quoted.get("input_cost_per_token"), _PER_MTOK)
        if input_rate is None:
            return None
        pricing["input"] = input_rate
        # An embedding model is billed on input only.
        pricing["output"] = _rate(quoted.get("output_cost_per_token"), _PER_MTOK) or "0"
        cache_read = _rate(quoted.get("cache_read_input_token_cost"), _PER_MTOK)
        if cache_read is not None:
            pricing["cache_read"] = cache_read
    entry["pricing"] = pricing

    if mode == "chat":
        features = []
        if capabilities.get("supports_function_calling"):
            features.append("tools")
        if capabilities.get("supports_response_schema"):
            features.append("json_mode")
        if capabilities.get("supports_reasoning"):
            features.append("reasoning")
        if features:
            entry["supported_features"] = features
    return entry


class EdenAIPlugin(GenericOpenAIPlugin):
    """Eden AI: OpenAI-compatible, billed from the configured prices."""

    name = "edenai"
    label = "Eden AI"
    description = (
        "Eden AI, a gateway to many model vendors, OpenAI-compatible. Billed from the "
        "configured prices, which discovery reads from its public model lists (USD)."
    )
    default_base_url: str | None = "https://api.edenai.run/v3"
    #: The two hosts Eden AI documents; the EU one serves EU-cleared providers only.
    base_url_options: tuple[tuple[str, str], ...] = (
        ("https://api.edenai.run/v3", "api.edenai.run: global (default)"),
        ("https://api.eu.edenai.run/v3", "api.eu.edenai.run: EU-cleared providers only"),
    )

    async def fetch_catalogue(
        self, http: httpx.AsyncClient, url: str, api_key: str | None
    ) -> dict[str, Any]:
        """The chat list at ``url``, plus embedding and transcription models.

        The embedding and transcription lists are other paths under the same
        base; a failure there leaves those models out rather than failing the
        discovery of the chat models.
        """
        from gateway.pricing import CatalogueUnavailable, fetch_catalogue

        entries: list[dict[str, Any]] = []
        base = url.removesuffix("/models")
        for path, mode in (
            ("/models", "chat"),
            (_EMBEDDING_PATH, "embedding"),
            (_TRANSCRIPTION_PATH, "transcription"),
        ):
            try:
                payload = await fetch_catalogue(http, f"{base}{path}", api_key)
            except CatalogueUnavailable:
                if mode == "chat":
                    raise
                continue
            items = payload.get("data") if isinstance(payload, dict) else None
            for item in items if isinstance(items, list) else []:
                if isinstance(item, dict) and (entry := _entry(item, mode)) is not None:
                    entries.append(entry)
        return {"data": entries}
