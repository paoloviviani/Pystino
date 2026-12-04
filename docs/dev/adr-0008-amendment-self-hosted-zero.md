# ADR 0008 amendment (draft): a known zero from a self-hosted provider is a real price

Status: draft, for the next release. Amends ADR 0008 (accounting model), "never
silently report zero".

## Context

ADR 0008 forbids recording zero where the truth is unknown: zero usage from a
provider that did not report it, or a missing price shown as free. That rule exists
because an unknown cost recorded as 0 reads exactly like a free model.

A server the administrator runs (vLLM, SGLang, llama.cpp, speaches, ...) has no
invoice. Its price is not unknown; it is zero, and the administrator knows it. Until
now the gateway wrote that zero as a "catalogue price hint" for chat, left other
units blank, and refused transcription on it as "no per-minute price".

## Decision

1. "Never report zero" means never turn an **unknown** cost into 0. A **known** 0 is a
   price like any other.
2. For a self-hosted provider (`provider_self_hosted`), unpriced fields default to an
   explicit 0 on import and discovery, and a new price row with a unit left blank
   stores 0 for it. The row's `source` is `self_hosted_default`, so the console and the
   ledger can say "free (self-hosted)". The ledger row still references the price row,
   so a cost of 0 stays distinguishable from `price_id IS NULL` (no price at all).
3. Paid providers are unchanged. A missing price blocks import; a blank unit stays
   blank; transcription with neither a per-minute nor a token price is refused
   ("... has no per-minute price, and its token prices are zero. An administrator needs
   to set a rate per minute of audio on the model.").
4. Usage is unaffected: tokens and seconds are still counted and still follow the
   `usage_source` rules, so quotas and reports work on free models.

## Consequences

- A model's zero price is explainable: "free (self-hosted)" versus "not priced".
- `self_hosted_default` is a new `price_source` value; the column is a plain VARCHAR,
  so no migration is needed.
- If a self-hosted endpoint is later pointed at a paid service, its zeros would stay;
  the provider type decides, so change the provider, not the prices.
