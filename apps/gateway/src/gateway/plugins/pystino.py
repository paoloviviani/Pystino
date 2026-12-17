"""Pystino as an upstream of Pystino.

A Pystino gateway speaks the OpenAI protocol on ``/v1``, so this is a quirk of
the OpenAI-compatible type and not a type of its own (provider type is the
protocol; vendor specifics live in the catalogue entry and the plugin).

What is specific to it, **measured against this repository's own routers**:

* **``GET /v1/models`` is rich and has no prices.** Each entry carries ``kind``,
  ``context_window``, ``max_output_tokens``, ``max_input_tokens``,
  ``input_modalities``, ``output_modalities``, ``supported_features``,
  ``display_name``, ``description``, ``default_reasoning_effort``,
  ``reasoning_efforts``, ``decision_forms``, ``ocr`` and ``search`` — and, by
  design (ADR 0081, the list is public), no price, grant or usage. So a
  downstream operator types the price they charge, as for any provider that
  publishes none. Discovery reads the metadata (``pricing.facts_by_id`` for the
  facts every OpenAI-compatible listing may carry, ``pricing.pystino_extras_by_id``
  for the Pystino-only ones).
* **No reported cost.** A Pystino response carries ``usage`` with token counts
  and nothing like Melious's ``billing_cost`` or OpenRouter's ``usage.cost``, so
  the downstream bills from its own configured prices (``own_prices``). The
  plugin therefore does not claim authoritative cost.
* **Everything else passes unchanged**: streaming (usage on the last chunk),
  tool calls, ``reasoning_content``, images in and out, embeddings, rerank,
  OCR, transcription, search and the Decisions forms, each on the route the
  upstream serves them on.
"""

from __future__ import annotations

from gateway.plugins.base import DIALECT_DECISIONS, DIALECT_SYSTEMONE, DecisionSupport
from gateway.plugins.generic import GenericOpenAIPlugin


class PystinoPlugin(GenericOpenAIPlugin):
    """Another Pystino gateway: OpenAI-compatible, billed from the configured prices."""

    name = "pystino"
    label = "Pystino"
    description = (
        "Another Pystino gateway, through its OpenAI-compatible /v1. Discovery reads each "
        "model's kind, limits, modalities, features and reasoning settings from the upstream; "
        "its list carries no prices, so you set the price you charge."
    )
    #: Read with ``getattr`` by discovery and import: this provider's listing
    #: carries ``display_name``, ``description``, the reasoning efforts and the
    #: input cap, which become the model's own.
    carries_model_metadata = True
    #: The deployment's own address; there is no public one to pre-fill.
    default_base_url: str | None = None
    #: It serves both Decisions forms natively (``POST /v1/decisions`` and
    #: ``POST /v1/systemone``, translating whichever the model's provider lacks),
    #: so a request is forwarded in the form it arrived in.
    decisions = DecisionSupport(
        paths={DIALECT_DECISIONS: "/decisions", DIALECT_SYSTEMONE: "/systemone"}
    )
