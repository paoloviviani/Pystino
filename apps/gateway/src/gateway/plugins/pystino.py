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
* **Reported cost: what that gateway charged us.** Every response to an
  authenticated caller carries ``usage.cost`` (a number) and
  ``usage.cost_currency`` (an ISO 4217 code): the upstream's own computed charge
  for this request, in its billing currency, the figure on its ledger row. It is
  authoritative in this scenario (ADR 0145 amendment): this gateway bills from
  it (``billing_mode: provider_reported``, the default offered for this
  entry) and never looks past it, to how the upstream is itself billed. A
  response without it (a refused request, one the upstream could not price, a
  route that has no usage object) reports nothing and is billed from the
  configured price, if there is one. A currency other than this gateway's is
  converted at the day's rate like any reported cost (``cost_fx_rate``).
* **Everything else passes unchanged**: streaming (usage on the last chunk),
  tool calls, ``reasoning_content``, images in and out, embeddings, rerank,
  OCR, transcription, search and the Decisions forms, each on the route the
  upstream serves them on.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from gateway.plugins.base import (
    DIALECT_DECISIONS,
    DIALECT_SYSTEMONE,
    REALTIME_TRANSCRIPTION,
    DecisionSupport,
    ReportedCost,
)
from gateway.plugins.generic import GenericOpenAIPlugin


class PystinoPlugin(GenericOpenAIPlugin):
    """Another Pystino gateway: OpenAI-compatible, billed from the cost it reports."""

    name = "pystino"
    label = "Pystino"
    description = (
        "Another Pystino gateway, through its OpenAI-compatible /v1. Discovery reads each "
        "model's kind, limits, modalities, features and reasoning settings from the upstream. "
        "Each response reports what that gateway charged, and this one bills from it; a price "
        "you type is only used when nothing is reported."
    )
    #: The other gateway's charge is the cost here, so a new provider of this
    #: type starts on pass-through billing (the operator can still choose otherwise).
    default_billing_mode = "provider_reported"
    #: A model of this type is imported with no price: its cost comes from the
    #: other gateway. A price typed anyway is a fallback for a response that
    #: reports no cost, never the figure billed while one is reported.
    prices_optional = True
    reports_authoritative_cost = True
    #: Read with ``getattr`` by discovery and import: this provider's listing
    #: carries ``display_name``, ``description``, the reasoning efforts and the
    #: input cap, which become the model's own.
    carries_model_metadata = True
    #: The deployment's own address; there is no public one to pre-fill.
    default_base_url: str | None = None
    #: It serves both Decisions forms natively (``POST /v1/decisions`` and
    #: ``POST /v1/systemone``, translating whichever the model's provider lacks),
    #: so a request is forwarded in the form it arrived in.
    realtime_transcription = "pystino"

    def supports_realtime_transcription(
        self, upstream_model: str, stored_features: tuple[str, ...]
    ) -> bool:
        """Live when the other gateway's own listing said so (ADR 0145, 0146).

        Discovery and the model page's probe keep every feature a Pystino
        listing states, so ``realtime_transcription`` is stored from there and
        never typed; it is the upstream's word that the model is live over there.
        """
        return REALTIME_TRANSCRIPTION in stored_features

    decisions = DecisionSupport(
        paths={DIALECT_DECISIONS: "/decisions", DIALECT_SYSTEMONE: "/systemone"}
    )

    def read_reported_cost(self, usage: dict[str, Any] | None) -> ReportedCost | None:
        """``usage.cost`` in ``usage.cost_currency``, or nothing when either is missing.

        A figure with no currency is not believed: a number labelled ``cost`` is
        micro-EUR from one counterparty and credits from another, and here the
        currency is part of the contract.
        """
        if not usage:
            return None
        raw, currency = usage.get("cost"), usage.get("cost_currency")
        if raw is None or isinstance(raw, bool) or not isinstance(currency, str):
            return None
        code = currency.strip().upper()
        if len(code) != 3 or not code.isalpha():
            return None
        try:
            # Via `str`: a float must not bring its binary rounding into a money column.
            amount = Decimal(str(raw))
        except (ArithmeticError, TypeError, ValueError):
            return None
        if not amount.is_finite() or amount < 0:
            return None
        return ReportedCost(amount=amount, currency=code, authoritative=True)
