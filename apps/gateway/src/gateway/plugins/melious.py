"""Melious: an EU inference network behind one OpenAI-compatible endpoint.

Everything here was **measured against the live API** (2026-11-06,
``scripts/check_melious_live.py``), not read from documentation alone.

Three findings drive the code:

* **``GET /v1/models?include_meta=true`` is the real catalogue.** The plain list
  is ids only, and one list mixes chat, embedding, image, speech-to-text,
  reranking, guardrail and decision models. With ``include_meta`` each entry
  carries ``_meta``: its ``type``, modalities, context length, capabilities and
  **its EUR prices** (per million tokens, per image, per minute). So discovery
  reads kinds, limits and prices from the provider itself; no hand-kept price
  table. ``fetch_catalogue`` reshapes the entries for ``parse_catalogue``.
* **Decision models are served on ``/v1/systemone`` only**, in the System One
  form (``state`` and a ``questions`` object whose choice and score questions
  carry ``criteria``). ``POST /v1/decisions`` is a 404 there. Callers such as
  Cerea's reviewer send the ``input`` form (``input`` and a ``questions`` array
  of predicate, choice and score questions); the plugin only declares the
  ``systemone`` dialect, and ``gateway.translate.decisions`` translates the
  ``input`` form to it and the answer back.
* **Reranking is ``POST /v1/rerank``** and is discovered as kind ``rerank``
  (``type: "reranker"``, priced ``input_cost_per_million_eur``). Its reply
  carries ``usage: null`` and the token count in ``meta.billed_units`` /
  ``meta.tokens``; ``gateway.rerank`` reads it from there.

Chat, streaming (usage on the last frame without asking), tool calls, reasoning
(``reasoning_content``), embeddings, images (base64 only) and
``/v1/audio/transcriptions`` all take the OpenAI shape unchanged.

Chat, embeddings and rerank responses carry ``billing_cost`` beside ``usage``
(top level; on a stream, on the final usage chunk): ``energy`` (energy units) and
``credits`` (the EUR equivalent), both decimal strings, 10,000 energy to 1 EUR at
the time of writing (https://melious.ai/docs/reference/chat-completions,
read 2026-12-14). ``read_reported_cost`` reads ``credits`` as EUR. The recorder
hands it the sibling object under ``usage["billing_cost"]``, because the plugin
contract passes only the usage object. A response without it (a stream that was
cut, decisions, Responses and Messages) reports nothing and is billed from the
configured prices: "absent" is not a zero charge.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any

from gateway.plugins.base import (
    DIALECT_SYSTEMONE,
    DecisionSupport,
    ProviderKind,
    ReportedCost,
)
from gateway.plugins.generic import GenericOpenAIPlugin

if TYPE_CHECKING:
    import httpx

#: Melious's ``_meta.type`` to what the catalogue parser reads. Anything it
#: adds later stays out until someone has measured what it is.
_TEXT, _EMBED, _IMAGE, _RERANK = ["text"], ["embeddings"], ["image"], ["rerank"]
_OUTPUT_BY_TYPE: dict[str, list[str]] = {
    "chat": _TEXT,
    "guardrail": _TEXT,  # answers on /chat/completions ("Safety: Safe")
    "embeddings": _EMBED,
    "image": _IMAGE,
    "reranker": _RERANK,
}
_TAGS_BY_TYPE = {"audio": ["Transcription"], "decision": ["Decision"]}


def _catalogue_entry(model: dict[str, Any]) -> dict[str, Any] | None:
    """One ``/v1/models?include_meta=true`` entry as ``parse_catalogue`` reads it."""
    meta = model.get("_meta")
    meta = meta if isinstance(meta, dict) else {}
    kind = str(meta.get("type") or "chat")
    if kind not in _OUTPUT_BY_TYPE and kind not in _TAGS_BY_TYPE:
        return None
    entry: dict[str, Any] = {"id": model["id"]}
    if kind in _OUTPUT_BY_TYPE:
        entry["output_modalities"] = _OUTPUT_BY_TYPE[kind]
    if kind in _TAGS_BY_TYPE:
        entry["tags"] = _TAGS_BY_TYPE[kind]
    if isinstance(meta.get("input_modalities"), list):
        entry["input_modalities"] = meta["input_modalities"]
    if isinstance(meta.get("context_length"), int):
        entry["context_length"] = meta["context_length"]
    if isinstance(meta.get("max_output_tokens"), int):
        entry["max_output_tokens"] = meta["max_output_tokens"]

    capabilities = meta.get("capabilities")
    capabilities = capabilities if isinstance(capabilities, dict) else {}
    features = []
    if capabilities.get("function_calling"):
        features.append("tools")
    if capabilities.get("structured_output") or capabilities.get("json_schema"):
        features.append("json_mode")
    if meta.get("reasoning_type") in ("reasoning", "hybrid"):
        features.append("reasoning")
    if features:
        entry["supported_features"] = features

    quoted = meta.get("pricing")
    if isinstance(quoted, dict):
        pricing: dict[str, Any] = {"currency": quoted.get("currency") or "EUR"}
        if quoted.get("input_cost_per_million_eur") is not None:
            pricing["input"] = quoted["input_cost_per_million_eur"]
            # Embedding and decision models are billed per input token only.
            pricing["output"] = quoted.get("output_cost_per_million_eur") or 0
        if quoted.get("cache_read_cost_per_million_eur") is not None:
            pricing["cache_read"] = quoted["cache_read_cost_per_million_eur"]
        if quoted.get("image_cost_per_image_eur") is not None:
            pricing["cost_per_image"] = quoted["image_cost_per_image_eur"]
        if quoted.get("audio_cost_per_minute_eur") is not None:
            pricing["per_minute"] = quoted["audio_cost_per_minute_eur"]
        entry["pricing"] = pricing
    return entry


class MeliousPlugin(GenericOpenAIPlugin):
    """Melious: OpenAI-compatible router, priced from the configured prices."""

    name = "melious"
    label = "Melious"
    description = (
        "Melious, a router over a network of inference providers, OpenAI-compatible. "
        "Billed from the "
        "configured prices (which discovery reads from its catalogue) or, if chosen, "
        "from the EUR cost it reports."
    )
    kind = ProviderKind.ROUTER
    default_base_url: str | None = "https://api.melious.ai/v1"
    #: ``billing_cost.credits`` is the cost it settled, in EUR, so a deployment
    #: may choose pass-through billing (``billing_mode: provider_reported``).
    reports_authoritative_cost = True
    #: Melious takes a correlation id as the body parameter ``request_id`` and
    #: echoes it in ``X-Request-ID`` (docs read 2026-12-18, not yet measured
    #: live). Sent on chat completions so its logs carry our request id.
    request_id_body_field = "request_id"
    #: System One only upstream (``/decisions`` is a 404 on Melious): it speaks
    #: only the ``systemone`` dialect, and the gateway translates a ``decisions``
    #: request to it and back. Melious documents no routing fields (its routing
    #: is its own), so none are refused.
    decisions = DecisionSupport(paths={DIALECT_SYSTEMONE: "/systemone"})

    def read_reported_cost(self, usage: dict[str, Any] | None) -> ReportedCost | None:
        """``billing_cost.credits`` in EUR, or nothing when it is absent or unreadable."""
        billing = usage.get("billing_cost") if usage else None
        if not isinstance(billing, dict):
            return None
        raw = billing.get("credits")
        if raw is None or isinstance(raw, bool):
            return None
        try:
            # Via `str`: they send decimal strings, and a float must not bring its
            # binary rounding into a money column.
            amount = Decimal(str(raw))
        except (ArithmeticError, TypeError, ValueError):
            return None
        if not amount.is_finite() or amount < 0:
            return None
        details = {k: v for k, v in billing.items() if k != "credits" and v is not None}
        return ReportedCost(amount=amount, currency="EUR", authoritative=True, details=details)

    async def fetch_catalogue(
        self, http: httpx.AsyncClient, url: str, api_key: str | None
    ) -> dict[str, Any]:
        """``GET /models?include_meta=true``, each entry reshaped for the parser."""
        from gateway.pricing import fetch_catalogue

        payload = await fetch_catalogue(http, f"{url}?include_meta=true", api_key)
        items = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return {"data": []}
        entries = (
            _catalogue_entry(item) for item in items if isinstance(item, dict) and item.get("id")
        )
        return {"data": [entry for entry in entries if entry is not None]}
