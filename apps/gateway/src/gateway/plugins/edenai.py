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
  Eden picks the provider) or ``provider/model`` (pins one). Each name's endpoints
  are nested in it, with their own rates. Discovery offers the pinned
  ``provider/model`` ids, priced exactly; bare names only on request
  (``?routed=true``), priced at the **highest** of their endpoints' rates.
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


def _top(values: list[Any]) -> Any:
    """The highest of the values that are numbers, or ``None``."""
    numbers = [v for v in values if (d := _decimal(v)) is not None and d >= 0]
    return max(numbers, key=lambda v: Decimal(str(v))) if numbers else None


def _routed(group: dict[str, Any]) -> dict[str, Any] | None:
    """A bare name or ``~`` alias as one entry that never under-prices a request.

    Eden AI chooses the serving endpoint, so the charge is one of the endpoints'
    rates and which one is not known in advance. The entry takes the **highest**
    rate of each kind among its endpoints, so the ledger never records less than
    Eden AI charges; the group's own ``pricing`` is the cheapest endpoint's and
    is never used. Limits and capabilities take the weakest endpoint's, so a
    model is not promised more than every endpoint can do.
    """
    endpoints = [e for e in group.get("endpoints") or [] if isinstance(e, dict)]
    if not endpoints or not all(isinstance(e.get("pricing"), dict) for e in endpoints):
        return None
    quotes = [e["pricing"] for e in endpoints]
    pricing = {
        key: top
        for key in (
            "input_cost_per_token",
            "output_cost_per_token",
            "cache_read_input_token_cost",
            "input_cost_per_second",
        )
        if (top := _top([q.get(key) for q in quotes])) is not None
    }
    caps: list[dict[str, Any]] = [
        c if isinstance(c := e.get("capabilities"), dict) else {} for e in endpoints
    ]
    flags = {
        key: all(c.get(key) for c in caps)
        for key in ("supports_function_calling", "supports_response_schema", "supports_reasoning")
    }
    modalities = [set(c.get("input_modalities") or []) for c in caps]
    merged: dict[str, Any] = {
        **flags,
        "input_modalities": sorted(set.intersection(*modalities)) if modalities else [],
    }
    floors = {}
    for key in ("context_length", "max_output_tokens"):
        known = [e[key] for e in endpoints if isinstance(e.get(key), int)]
        floors[key] = min(known) if known and len(known) == len(endpoints) else None
    return {"id": group.get("id"), "pricing": pricing, "capabilities": merged, **floors}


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
        """Pinned ``provider/model`` entries, and with ``?routed=true`` bare names too.

        Eden AI lists each routable name with its endpoints nested. Every endpoint
        is offered as its own ``provider/model`` model, priced exactly from its own
        rate. The bare names and ``~`` aliases, where Eden AI picks the provider
        and the charge is not known in advance, are offered only when the
        catalogue URL carries ``routed=true`` (the administrator's catalogue URL
        override), and are then priced at the highest of their endpoints' rates.

        Embedding and transcription lists are other paths under the same base; a
        failure there leaves those models out rather than failing the chat models.
        """
        from gateway.pricing import CatalogueUnavailable, fetch_catalogue

        address, _, query = url.partition("?")
        routed = "routed=true" in query.lower().split("&")
        base = address.removesuffix("/models")
        entries: dict[str, dict[str, Any]] = {}
        lists = (
            ("/models", "chat"),
            (_EMBEDDING_PATH, "embedding"),
            (_TRANSCRIPTION_PATH, "transcription"),
        )
        for path, mode in lists:
            try:
                payload = await fetch_catalogue(http, f"{base}{path}", api_key)
            except CatalogueUnavailable:
                if mode == "chat":
                    raise
                continue
            groups = payload.get("data") if isinstance(payload, dict) else None
            for group in groups if isinstance(groups, list) else []:
                if not isinstance(group, dict):
                    continue
                offered = [e for e in group.get("endpoints") or [] if isinstance(e, dict)]
                if routed and (merged := _routed(group)) is not None:
                    offered.append(merged)
                for item in offered:
                    entry = _entry(item, mode)
                    if entry is not None:
                        entries.setdefault(entry["id"], entry)
        return {"data": list(entries.values())}
