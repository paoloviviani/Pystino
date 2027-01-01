"""Importing per-model prices from the Cortecs catalogue.

The endpoint is ``GET https://api.cortecs.ai/v1/models`` (auth optional; supplying
a key narrows the result to what your account can reach). Per model it returns a
pricing object with ``input_token`` and ``output_token`` as cost **per million
tokens**, a ``currency``, and optionally ``cache_read_cost`` / ``cache_write_cost``
on the same per-million basis.

Two deliberate design points:

* **Prices are append-only and effective-dated.** An import never mutates an
  existing row, so the cost already recorded against past requests can never be
  rewritten. A new row is written only when the price has actually changed —
  otherwise a nightly cron would append an identical row every night and make the
  history unreadable.
* **Currency mismatches are refused, not converted.** A model priced in USD when
  the gateway bills in EUR is skipped and reported. Applying an exchange rate here
  would produce invoices that look right and are wrong.

The *envelope* around the model list was not verified against a live response
while this was written, only the pricing fields were. The parser therefore accepts
the plausible shapes (``{"data": [...]}``, ``{"models": [...]}``, or a bare list)
and reports anything it cannot read rather than guessing.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.accounting.cost import select_price
from gateway.models import ModelDef, ModelKind, ModelPrice, PriceSource
from gateway.types import utcnow

logger = logging.getLogger(__name__)

DEFAULT_CATALOGUE_URL = "https://api.cortecs.ai/v1/models"

#: LiteLLM's community-maintained price file (MIT), the source for the
#: first-party APIs that publish no pricing of their own (ADR 0053).
LITELLM_CATALOGUE_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
)

#: models.dev's list of models and prices (MIT), kept by volunteers. Read, as
#: LiteLLM's file is, when the administrator asks for missing prices.
MODELS_DEV_URL = "https://models.dev/api.json"

# Keys the catalogue might plausibly use, in order of preference.
_LIST_KEYS = ("data", "models", "items")
_ID_KEYS = ("id", "name", "model", "model_id")
_PRICING_KEYS = ("pricing", "prices", "price")
_INPUT_KEYS = ("input_token", "input", "prompt", "input_per_mtok", "input_cost")
_OUTPUT_KEYS = ("output_token", "output", "completion", "output_per_mtok", "output_cost")
_CACHE_READ_KEYS = ("cache_read_cost", "cache_read", "cache_read_input_token")
_CACHE_WRITE_KEYS = ("cache_write_cost", "cache_write", "cache_write_input_token")
#: Per-thousand-pages OCR rates. `ocr_cost` is the standard one;
#: `ocr_annotated_cost` prices annotated pages and is deliberately *not* read —
#: it is a different service, and billing every page at the annotated rate would
#: overcharge every plain extraction.
_PAGE_KEYS = ("ocr_cost",)
#: Per-minute transcription rates. Only keys that carry the unit in the name:
#: a bare `transcription_cost` could be per second, minute or hour, and a model
#: whose rate is not recognised imports unpriced and takes a hand-typed rate
#: (the manual price in the discovery dialog) instead of a guessed one.
#: Cortecs's per-second audio rate, converted by the 60 below. Its own constant
#: because it is the one catalogue rate here whose unit differs from its name.
_AUDIO_SECOND_KEYS = ("audio_cost",)
SECONDS_PER_MINUTE = Decimal(60)
#: Per-image rates (Cortecs `output_cost_per_image`) and the extra charged per
#: megapixel above the first (`output_cost_per_additional_megapixel`). Both are
#: per image, in the catalogue currency: no divisor.
_IMAGE_KEYS = ("output_cost_per_image", "cost_per_image", "per_image", "image_cost")
_EXTRA_MEGAPIXEL_KEYS = (
    "output_cost_per_additional_megapixel",
    "cost_per_additional_megapixel",
    "per_extra_megapixel",
)
#: Per million characters, for speech models. Only a key that names the unit,
#: for the same reason as `_MINUTE_KEYS`.
_CHARACTER_KEYS = ("per_mchar",)
_MINUTE_KEYS = (
    "per_minute",
    "transcription_cost_per_minute",
    "audio_cost_per_minute",
    "transcription_per_minute",
)

#: What `ocr_cost` is quoted per, and the reason this constant has a name: the
#: token rates divide by a million four lines away, and a reader skimming for
#: "the divisor" would find the wrong one.
PAGES_PER_QUOTE = Decimal(1_000)


class CatalogueUnavailable(Exception):
    """The provider's catalogue could not be fetched or parsed."""


async def fetch_catalogue(client: httpx.AsyncClient, url: str, api_key: str | None = None) -> Any:
    """Fetch a provider catalogue.

    Takes the client rather than making one, so callers pass the *control-plane*
    client with a finite read timeout. Using the upstream streaming client here
    would inherit ``read=None`` and let a hung provider hang an admin page
    indefinitely.
    """
    headers = {"accept": "application/json"}
    if api_key:
        # Optional for Cortecs; supplying it narrows the catalogue to what this
        # account can actually reach, which is what you want to price.
        headers["authorization"] = f"Bearer {api_key}"
    try:
        response = await client.get(url, headers=headers)
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise CatalogueUnavailable(f"could not fetch {url}: {_why(exc)}") from exc


def _why(exc: Exception) -> str:
    """The failure for an administrator, without httpx's pointer to its docs."""
    return str(exc).split("\nFor more information", 1)[0]


async def fetch_models_dev(client: httpx.AsyncClient) -> Any:
    """Fetch models.dev's file. Nothing about the deployment or the user is sent.

    The file is about 7.6 MB, so it is decoded in a thread. The C decoder keeps
    the interpreter lock for a whole document; the two hooks are Python calls,
    which let the event loop run in between, and ``parse_float`` keeps every
    rate as the digits the file writes.
    """
    try:
        response = await client.get(MODELS_DEV_URL, headers={"accept": "application/json"})
        response.raise_for_status()
        return await asyncio.to_thread(
            json.loads,
            response.content,
            object_hook=lambda entry: entry,
            parse_float=lambda digits: digits,
        )
    except (httpx.HTTPError, ValueError, RecursionError) as exc:
        raise CatalogueUnavailable(f"could not fetch {MODELS_DEV_URL}: {_why(exc)}") from exc


@dataclass(frozen=True, slots=True)
class CataloguePrice:
    """One model's prices, per million tokens, as published."""

    model_id: str
    input_per_mtok: Decimal
    output_per_mtok: Decimal
    currency: str
    cache_read_per_mtok: Decimal | None = None
    cache_write_per_mtok: Decimal | None = None
    #: Per page read, for OCR models. Cortecs publishes `ocr_cost` per **1,000**
    #: processed pages, so this is that figure divided by a thousand — a
    #: different divisor from the token rates' million, sitting two fields away
    #: from them, which is exactly the shape of mistake ADR 0053's OpenRouter
    #: parser exists to prevent one order of magnitude up.
    per_page: Decimal | None = None
    #: Per minute of audio, for transcription models. Read only from keys whose
    #: name says the unit (`_MINUTE_KEYS`): a rate in an unstated unit is worse
    #: than none, the rule `usage_info.credits` is refused under.
    per_minute: Decimal | None = None
    #: Per million characters, for speech models (`_CHARACTER_KEYS`).
    per_mchar: Decimal | None = None
    #: Per generated image, for image models (Cortecs `output_cost_per_image`).
    per_image: Decimal | None = None
    #: Per megapixel above the first, per image (Cortecs
    #: `output_cost_per_additional_megapixel`); see `accounting.cost.image_rate`.
    per_extra_megapixel: Decimal | None = None
    context_window: int | None = None
    #: The most the model can generate in one reply, where the catalogue says.
    max_output_tokens: int | None = None
    # Chat unless the catalogue says otherwise. Cortecs reports it in
    # `output_modalities`; a catalogue that says nothing gets the safe default,
    # since every model catalogued before this existed was a chat model.
    kind: ModelKind = ModelKind.CHAT
    # What the model takes, produces and can do, as the catalogue reports it
    # (ADR 0031). Empty means "the catalogue did not say", not "cannot".
    input_modalities: tuple[str, ...] = ()
    output_modalities: tuple[str, ...] = ()
    supported_features: tuple[str, ...] = ()


#: The feature that says a model can be shown images a tool returned (the chat's
#: `look_doc`). It is this gateway's own vocabulary: no provider catalogue emits
#: it, so a catalogue entry can never state it either way.
TOOL_IMAGES = "tool_images"


def default_features(
    input_modalities: Sequence[str], supported_features: Sequence[str]
) -> list[str]:
    """The features a newly catalogued model starts with.

    A model that accepts images starts with `tool_images`, because most do
    handle them after a tool result and an operator should not have to visit
    every model before the chat's document tools work. Applied only where a row
    is *created* from a catalogue entry, never to a row that exists: an
    administrator who removed it keeps it removed, because nothing re-reads the
    catalogue into an existing model. A model with no image input is returned
    as it came.
    """
    features = list(supported_features)
    if "image" in input_modalities and TOOL_IMAGES not in features:
        features.append(TOOL_IMAGES)
    return sorted(features)


@dataclass
class ImportReport:
    """What an import did. Everything skipped is named, never silently dropped."""

    created: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    unknown_models: list[str] = field(default_factory=list)
    currency_mismatches: list[tuple[str, str]] = field(default_factory=list)
    unparsable: list[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = [
            f"{len(self.created)} price(s) written",
            f"{len(self.unchanged)} unchanged",
        ]
        if self.unknown_models:
            parts.append(f"{len(self.unknown_models)} not in our catalogue")
        if self.currency_mismatches:
            parts.append(f"{len(self.currency_mismatches)} wrong currency")
        if self.unparsable:
            parts.append(f"{len(self.unparsable)} unparsable")
        return ", ".join(parts)


def _first(mapping: dict[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _as_decimal(value: Any) -> Decimal | None:
    """Parse a published price without ever going through float."""
    if value is None or isinstance(value, bool):
        return None
    try:
        # str() first: Decimal(0.15) is not 0.15.
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    # Finite first: comparing a NaN raises, and an infinite rate is no rate.
    return parsed if parsed.is_finite() and parsed >= 0 else None


def parse_openrouter_catalogue(payload: Any) -> tuple[list[CataloguePrice], list[str]]:
    """OpenRouter's public catalogue: prices are strings of USD *per token*.

    Verified against the live endpoint on 2026-09-03: ``GET
    https://openrouter.ai/api/v1/models`` is public (no key), returns every
    model with ``pricing.prompt`` / ``pricing.completion`` /
    ``pricing.input_cache_read`` as decimal strings of USD per token, plus
    ``context_length`` and ``architecture.input/output_modalities``.

    The generic parser cannot read this: its keys would match (``prompt`` is in
    ``_INPUT_KEYS``) and then treat 0.0000025 as €2.50 per *million* tokens —
    exactly the "off by a factor of a million" failure the generic parser's own
    docstring warns about. The x1,000,000 here is the conversion the unit
    implies, not a currency conversion; the currency is USD because that is
    what OpenRouter quotes.
    """

    scale = Decimal(1_000_000)
    prices: list[CataloguePrice] = []
    unparsable: list[str] = []

    entries: Iterable[Any]
    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
        entries = payload["data"]
    elif isinstance(payload, list):
        entries = payload
    else:
        entries = []

    for entry in entries:
        if not isinstance(entry, dict):
            unparsable.append("<non-object entry>")
            continue
        model_id = entry.get("id")
        pricing = entry.get("pricing")
        if not isinstance(model_id, str) or not isinstance(pricing, dict):
            unparsable.append(str(model_id) if model_id else "<unidentified model>")
            continue

        input_rate = _as_decimal(pricing.get("prompt"))
        output_rate = _as_decimal(pricing.get("completion"))
        if input_rate is None or output_rate is None:
            # Free models report 0 and import fine; a missing field is a
            # non-text model (image generators have no token pricing) and is
            # named rather than silently dropped.
            unparsable.append(model_id)
            continue

        architecture = entry.get("architecture")
        arch = architecture if isinstance(architecture, dict) else {}

        prices.append(
            CataloguePrice(
                model_id=model_id,
                input_per_mtok=input_rate * scale,
                output_per_mtok=output_rate * scale,
                currency="USD",
                cache_read_per_mtok=(
                    cache_read * scale
                    if (cache_read := _as_decimal(pricing.get("input_cache_read"))) is not None
                    else None
                ),
                context_window=(
                    int(entry["context_length"]) if entry.get("context_length") else None
                ),
                input_modalities=_string_list(arch.get("input_modalities")),
                output_modalities=_string_list(arch.get("output_modalities")),
            )
        )

    return prices, unparsable


def parse_litellm_catalogue(
    payload: Any,
    providers: Sequence[str] | None = None,
) -> tuple[list[CataloguePrice], list[str]]:
    """LiteLLM's community-maintained price file: the source for the first-party
    APIs that do not publish one.

    Verified against the live file on 2026-09-03: entries carry
    ``input_cost_per_token`` / ``output_cost_per_token`` in USD **per token**,
    ``cache_read_input_token_cost`` where applicable, ``context_length``,
    ``mode`` and a ``litellm_provider`` tag. 3,500+ entries, covering every
    first-party API this gateway has a plugin for — OpenAI, Anthropic, Mistral
    and Nebius publish model lists but **no pricing API at all**, and this file
    is the pragmatic source the ecosystem converges on. It is MIT-licensed
    (licence-compatible, ADR 0001) and community-maintained, so it is an
    *import source with a review step* — the console's discovery-then-import
    flow — and not a trusted authority: a wrong figure here lands in the price
    history exactly as a hand-typed one would, and the append-only rows make
    both visible.

    ``providers`` filters on ``litellm_provider`` (e.g. ``anthropic``,
    ``mistral``, ``nebius``, ``openai``). Entry keys are the upstream model
    ids, which is what the import matches against, except that some providers'
    keys carry the tag in front (``mistral/mistral-large-latest``; every Mistral
    and Nebius key, checked 2026-12-26). The provider itself lists the bare id,
    so the tag is taken off when reading for one provider; a bare key for the same model wins.
    """

    scale = Decimal(1_000_000)
    wanted = {name.strip().lower() for name in providers} if providers else None

    prices: list[CataloguePrice] = []
    unparsable: list[str] = []

    entries: Iterable[Any]
    if isinstance(payload, dict):
        entries = [
            {**entry, "_id": key} for key, entry in payload.items() if isinstance(entry, dict)
        ]
    elif isinstance(payload, list):
        entries = payload
    else:
        entries = []

    for entry in entries:
        if not isinstance(entry, dict):
            unparsable.append("<non-object entry>")
            continue
        model_id = entry.get("_id") or _first(entry, _ID_KEYS)
        provider_tag = str(entry.get("litellm_provider", "")).lower()
        if wanted is not None and provider_tag not in wanted:
            continue

        if isinstance(model_id, str) and wanted is not None:
            bare = model_id.removeprefix(f"{provider_tag}/")
            if bare != model_id:
                twin = payload.get(bare) if isinstance(payload, dict) else None
                if isinstance(twin, dict) and twin.get("litellm_provider") == provider_tag:
                    continue
                model_id = bare

        input_rate = _as_decimal(entry.get("input_cost_per_token"))
        output_rate = _as_decimal(entry.get("output_cost_per_token"))
        if output_rate is None and str(entry.get("mode", "")).lower() == "embedding":
            # An embedding model has no output to price, and some entries leave
            # the rate out instead of writing a zero.
            output_rate = Decimal(0)
        if not model_id or input_rate is None or output_rate is None:
            unparsable.append(str(model_id) or "<unidentified model>")
            continue

        # `mode` maps to what the model produces: "chat" and "completion" are
        # chat models; "embedding" is an embedding model. Everything else
        # (audio, moderation) is imported as chat and deactivated by hand —
        # refused instead, because guessing an image model into existence is
        # how a route starts serving the wrong kind of endpoint.
        mode = str(entry.get("mode", "chat")).lower()
        kind = {"embedding": ModelKind.EMBEDDING, "rerank": ModelKind.RERANK}.get(
            mode, ModelKind.CHAT
        )

        prices.append(
            CataloguePrice(
                model_id=str(model_id),
                input_per_mtok=input_rate * scale,
                output_per_mtok=output_rate * scale,
                currency="USD",
                cache_read_per_mtok=(
                    cache_read * scale
                    if (cache_read := _as_decimal(entry.get("cache_read_input_token_cost")))
                    is not None
                    else None
                ),
                context_window=(
                    int(entry["max_input_tokens"])
                    if entry.get("max_input_tokens")
                    else (int(entry["max_tokens"]) if entry.get("max_tokens") else None)
                ),
                kind=kind,
            )
        )

    return prices, unparsable


#: Per million tokens. A rate outside is a broken figure, not a price: a tiny
#: one would round to nothing in the ledger.
_MIN_RATE = Decimal("0.000001")
_MAX_RATE = Decimal(1_000_000)
_MODELS_DEV_RATES = (
    "input",
    "output",
    "cache_read",
    "cache_write",
    "reasoning",
    "input_audio",
    "output_audio",
)
#: models.dev ``type`` values billed by another unit than text tokens.
_MODELS_DEV_OTHER_UNITS = frozenset({"image", "video", "speech", "transcription", "realtime"})
_MODELS_DEV_KINDS = {"embedding": ModelKind.EMBEDDING, "reranking": ModelKind.RERANK}


def _highest_rates(cost: Any) -> dict[str, Decimal] | None:
    """The highest figure per rate over a models.dev ``cost`` and its long-prompt
    rates (``tiers``, ``context_over_200k``), so no prompt is billed too little.

    ``None`` when the base input is not there or any figure cannot be read: what
    the dearest rate is would then be unknown.
    """
    if not isinstance(cost, dict) or "input" not in cost:
        return None
    tiers = cost.get("tiers", [])
    if not isinstance(tiers, list):
        return None
    blocks = [cost, *tiers]
    if "context_over_200k" in cost:
        blocks.append(cost["context_over_200k"])
    highest: dict[str, Decimal] = {}
    for block in blocks:
        if not isinstance(block, dict):
            return None
        for name in _MODELS_DEV_RATES:
            if name not in block:
                continue
            rate = _as_decimal(block[name])
            if rate is None or (rate and not _MIN_RATE <= rate <= _MAX_RATE):
                return None
            highest[name] = max(rate, highest.get(name, rate))
    return highest


def _audio_would_be_underbilled(
    model: Mapping[str, Any], rates: Mapping[str, Decimal], known: Mapping[str, Any]
) -> bool:
    """Whether audio dearer than text would be billed as text. Not where the
    provider's listing states its modalities and leaves audio out."""
    modalities = model.get("modalities")
    stated = modalities if isinstance(modalities, dict) else {}
    for side in ("input", "output"):
        audio = rates.get(f"{side}_audio")
        takes = known.get(f"{side}_modalities") or stated.get(side) or ()
        if audio is not None and audio > rates.get(side, Decimal(0)) and "audio" in takes:
            return True
    return False


def _is_unreadable_cost(cost: Any) -> bool:
    """A cost that is there and cannot be read, as opposed to one not stated."""
    if cost is None or (isinstance(cost, dict) and "input" not in cost):
        return False
    return _highest_rates(cost) is None


def parse_models_dev_catalogue(
    payload: Any,
    provider: str,
    facts: Mapping[str, Mapping[str, Any]],
    rejected: set[str] | None = None,
) -> list[CataloguePrice]:
    """One provider's prices in models.dev's file, USD per million tokens.

    ``{provider: {models: {id: {cost: {...}}}}}``. A model with no input and
    output rate, or 0 for both, gets no price; an embedding or rerank model
    needs no output rate. ``facts`` (``facts_by_id`` of the provider's own
    listing) says which those are, and which models are billed by another unit
    and take no token rate at all; where the listing states no kind, models.dev's
    ``type`` says it. Audio dearer than text gives no price where the listing
    says the model has audio, or where it states no modalities and models.dev
    says so: only text rates are read, so the audio would be billed too little.

    ``rejected`` receives the ids models.dev says must not be priced from token
    rates like these (another unit, dearer audio, an unreadable cost), so that
    another list does not price them either.
    """
    entry = payload.get(provider) if isinstance(payload, dict) else None
    models = entry.get("models") if isinstance(entry, dict) else None
    if not isinstance(models, dict) or not models:
        raise CatalogueUnavailable(f"{MODELS_DEV_URL} has no models for {provider!r}")

    prices: list[CataloguePrice] = []
    refused: set[str] = set() if rejected is None else rejected
    for model_id, model in models.items():
        if not isinstance(model, dict) or model.get("type") in _MODELS_DEV_OTHER_UNITS:
            refused.add(model_id)
            continue
        known = facts.get(model_id) or {}
        kind = known.get("kind") or ModelKind.CHAT
        if kind is ModelKind.CHAT and not known.get("output_modalities"):
            kind = _MODELS_DEV_KINDS.get(str(model.get("type")), kind)
        if kind not in (ModelKind.CHAT, ModelKind.EMBEDDING, ModelKind.RERANK):
            continue
        rates = _highest_rates(model.get("cost"))
        if rates is None:
            if _is_unreadable_cost(model.get("cost")):
                refused.add(model_id)
            continue
        if kind is ModelKind.CHAT and _audio_would_be_underbilled(model, rates, known):
            refused.add(model_id)
            continue
        if kind is not ModelKind.CHAT:
            rates.setdefault("output", Decimal(0))
        if "output" not in rates:
            continue
        # One output rate is billed here, so dearer reasoning tokens set it.
        output = max(rates["output"], rates.get("reasoning", Decimal(0)))
        if not rates["input"] and not output:
            continue
        prices.append(
            CataloguePrice(
                model_id=model_id,
                input_per_mtok=rates["input"],
                output_per_mtok=output,
                currency="USD",
                cache_read_per_mtok=rates.get("cache_read"),
                cache_write_per_mtok=rates.get("cache_write"),
                kind=kind,
            )
        )
    return prices


#: Labels `parse_catalogue` uses for an entry it could not identify at all, as
#: opposed to one it identified and found no price for. Only the latter can be
#: filled from anywhere, because filling needs an id to match on.
ANONYMOUS_UNPARSABLE = frozenset({"<unidentified model>", "<non-object entry>"})


def aliases_by_id(payload: Any) -> dict[str, tuple[str, ...]]:
    """The other names each entry says the same model goes by, where it says."""
    aliases: dict[str, tuple[str, ...]] = {}
    for entry in _catalogue_entries(payload):
        if isinstance(entry, dict) and isinstance(entry.get("aliases"), list):
            names = tuple(name for name in entry["aliases"] if isinstance(name, str))
            aliases[str(_first(entry, _ID_KEYS))] = names
    return aliases


def with_token_factor(prices: Sequence[CataloguePrice], factor: Decimal) -> list[CataloguePrice]:
    """List prices as an endpoint that charges *factor* times them per token.

    Token rates only: pages, minutes and characters are left at list price.
    """
    if factor == 1:
        return list(prices)

    def scaled(rate: Decimal | None) -> Decimal | None:
        return rate * factor if rate is not None else None

    return [
        replace(
            price,
            input_per_mtok=price.input_per_mtok * factor,
            output_per_mtok=price.output_per_mtok * factor,
            cache_read_per_mtok=scaled(price.cache_read_per_mtok),
            cache_write_per_mtok=scaled(price.cache_write_per_mtok),
        )
        for price in prices
    ]


def with_listing_facts(
    community: Sequence[CataloguePrice], facts: Mapping[str, Mapping[str, Any]]
) -> list[CataloguePrice]:
    """Community prices, described by the provider's own listing where it speaks.

    The community file supplies a *price*. What the model is and can do is the
    provider's to say, so a modality, feature or limit its listing states
    replaces the file's, and what it leaves out is kept from the file. A price
    for another kind of model than the listing states is dropped: token rates
    on a transcription model would import it as free. So is one for a chat model
    the listing says takes audio: only text token rates are read from the file,
    and audio is charged on top of them (Voxtral Small, per minute).

    ``facts`` is ``facts_by_id`` of the listing. Its kind defaults to chat, so
    it counts as stated only beside output modalities.
    """
    out: list[CataloguePrice] = []
    for price in community:
        known = facts.get(price.model_id) or {}
        if known.get("output_modalities") and known.get("kind") is not price.kind:
            continue
        if price.kind is ModelKind.CHAT and "audio" in (known.get("input_modalities") or ()):
            continue
        stated = {name: value for name, value in known.items() if name != "kind" and value}
        out.append(replace(price, **stated))
    return out


def fill_missing_prices(
    published: Sequence[CataloguePrice],
    unpriced: Sequence[str],
    community: Sequence[CataloguePrice],
) -> tuple[list[CataloguePrice], list[str], set[str]]:
    """Prices for what a provider offers, with the community file filling gaps.

    Returns ``(prices, still_unpriced, filled_ids)``.

    The direction is the whole point and it is one way only: **a price the
    provider published is never replaced.** The community file is consulted for
    a model the provider *listed and left unpriced*, and for nothing else — so
    turning the fill on cannot change a figure that came from the counterparty
    that will invoice us. That is the same rule the accounting follows for
    reported cost (ADR 0032): the counterparty is authoritative about its own
    charges, and a community catalogue is a convenience for the APIs that
    publish none.

    Why this replaces choosing one source or the other: **the provider is the
    only authority on what it offers.** Reading the model *list* from LiteLLM
    answered "what can this endpoint serve" with a third party's opinion, which
    can name models the provider has retired and miss ones it has just added.
    Here the list always comes from the provider and only the missing prices
    come from elsewhere, which is also why the operator no longer has to know
    whether their provider publishes prices before they can look.
    """
    by_id = {price.model_id: price for price in published}
    available = {price.model_id: price for price in community}

    filled: set[str] = set()
    prices = list(published)
    still_unpriced: list[str] = []
    for model_id in unpriced:
        if model_id in ANONYMOUS_UNPARSABLE or model_id in by_id:
            # Not fillable, or already priced by the provider under the same id.
            still_unpriced.append(model_id)
            continue
        found = available.get(model_id)
        if found is None:
            still_unpriced.append(model_id)
            continue
        prices.append(found)
        filled.add(model_id)
    return prices, still_unpriced, filled


def highest_public_prices(
    lists: Mapping[str, Sequence[CataloguePrice]],
) -> tuple[list[CataloguePrice], dict[str, list[str]]]:
    """One price per model from the public lists: per rate, the highest stated.

    A list may hold several rows for one model (a dated release and the undated
    name). A rate only one row states is used as it is. Also returns, per model,
    the names of the lists that supplied a figure that was used.
    """
    rows: dict[str, list[tuple[str, CataloguePrice]]] = {}
    for name, prices in lists.items():
        for price in prices:
            rows.setdefault(price.model_id, []).append((name, price))

    merged: list[CataloguePrice] = []
    supplied: dict[str, list[str]] = {}
    for model_id, found in rows.items():
        rates: dict[str, Decimal] = {}
        used: set[str] = set()
        for rate in ("input_per_mtok", "output_per_mtok", "cache_read_per_mtok",
                     "cache_write_per_mtok"):  # fmt: skip
            stated = [
                (name, value) for name, row in found if (value := getattr(row, rate)) is not None
            ]
            if stated:
                rates[rate] = max(value for _, value in stated)
                used.update(name for name, value in stated if value == rates[rate])
        merged.append(replace(found[0][1], **rates))  # type: ignore[arg-type]
        supplied[model_id] = [name for name in lists if name in used]
    return merged, supplied


#: `context_size` is what the reference provider actually sends, and its absence
#: from this list is why every imported model once had a null context window.
#: `max_input_tokens` (Entrim and LiteLLM's spelling) comes last so any of the
#: others wins when an entry carries both.
_CONTEXT_KEYS = (
    "context_size",
    "context_length",
    "context_window",
    "max_context",
    # vLLM and SGLang put the served context length on each `/v1/models` entry.
    "max_model_len",
    "max_input_tokens",
)
_OUTPUT_LIMIT_KEYS = ("max_output_tokens", "max_completion_tokens")


def _positive_int(value: Any) -> int | None:
    try:
        number = int(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    return number if number is not None and number > 0 else None


def _limits_of(entry: dict[str, Any]) -> tuple[int | None, int | None]:
    """``(context window, output limit)`` an entry declares, each None if absent.

    A catalogue's ``max_input_tokens`` is the model's *context* size. It is not
    the operator's input cap on ``ModelDef.max_input_tokens``, which no
    catalogue fills.
    """
    return (
        _positive_int(_first(entry, _CONTEXT_KEYS)),
        _positive_int(_first(entry, _OUTPUT_LIMIT_KEYS)),
    )


def limits_by_id(payload: Any) -> dict[str, tuple[int | None, int | None]]:
    """Each entry's ``(context window, output limit)``, priced or not.

    `parse_catalogue` reports an unpriced entry as a bare id, so its limits
    would be lost before anyone read them (Entrim lists limits and no prices).
    Like `kinds_by_id`, this reads them without requiring a price.
    """
    limits: dict[str, tuple[int | None, int | None]] = {}
    for entry in _catalogue_entries(payload):
        if not isinstance(entry, dict):
            continue
        raw_id = _first(entry, _ID_KEYS)
        if raw_id is None:
            continue
        limits[str(raw_id)] = _limits_of(entry)
    return limits


def parse_catalogue(payload: Any) -> tuple[list[CataloguePrice], list[str]]:
    """Extract prices from a catalogue response.

    Returns ``(prices, unparsable_ids)``. Entries missing a usable id or price are
    reported rather than skipped quietly, because a model that silently fails to
    import looks exactly like a free model.
    """
    entries: Iterable[Any] = _catalogue_entries(payload)

    prices: list[CataloguePrice] = []
    unparsable: list[str] = []

    for entry in entries:
        if not isinstance(entry, dict):
            unparsable.append("<non-object entry>")
            continue

        raw_id = _first(entry, _ID_KEYS)
        model_id = str(raw_id) if raw_id is not None else None

        pricing = _first(entry, _PRICING_KEYS)
        # Some catalogues put prices at the top level rather than nested.
        source = pricing if isinstance(pricing, dict) else entry

        input_rate = _as_decimal(_first(source, _INPUT_KEYS))
        output_rate = _as_decimal(_first(source, _OUTPUT_KEYS))
        currency = _first(source, ("currency",)) or _first(entry, ("currency",))
        # An OCR model's token rates are zero and its real price is per page,
        # so a parser that read only tokens would import it as free.
        page_quote = _as_decimal(_first(source, _PAGE_KEYS))
        per_page = page_quote / PAGES_PER_QUOTE if page_quote is not None else None
        per_minute = _as_decimal(_first(source, _MINUTE_KEYS))
        per_image = _as_decimal(_first(source, _IMAGE_KEYS))
        per_extra_megapixel = _as_decimal(_first(source, _EXTRA_MEGAPIXEL_KEYS))
        kind = _kind_of(entry)
        per_mchar = (
            _as_decimal(_first(source, _CHARACTER_KEYS)) if kind is ModelKind.SPEECH else None
        )
        if kind is not ModelKind.IMAGE:
            # Only an image model is charged by the picture; on any other kind
            # these keys are not a rate the gateway has a unit to apply.
            per_image = per_extra_megapixel = None
        if (
            kind is ModelKind.IMAGE
            and per_image is None
            and not input_rate
            and not output_rate
            and per_page is None
            and per_minute is None
        ):
            if input_rate is not None and output_rate is not None:
                # Cortecs quotes `input_token`/`output_token` as 0.0 on every
                # image model; one with no `output_cost_per_image` beside them
                # (stable-diffusion-xl-base-1.0) is free there: its answers
                # report `image_generation_cost: 0`. Import that as an explicit
                # zero per image, so the console shows €0.00, not a missing rate.
                per_image = Decimal(0)
            else:
                # No price stated at all: unpriced, left for a hand-typed rate.
                unparsable.append(model_id or "<unidentified model>")
                continue
        if per_minute is None and kind is ModelKind.TRANSCRIPTION:
            # Cortecs quotes `audio_cost` per **second** ("Audio cost per second
            # (if supported)", docs.cortecs.ai/api/models). Read only for a model
            # imported as transcription: on a chat model that hears audio it is
            # the price of audio *input* in a chat, a different charge that the
            # chat route has no unit for, and is left alone.
            per_second = _as_decimal(_first(source, _AUDIO_SECOND_KEYS))
            if per_second is not None:
                per_minute = per_second * SECONDS_PER_MINUTE

        # An OCR model quotes 0.0 for both token rates and its price in
        # `ocr_cost`; a model with neither is genuinely unreadable. Requiring
        # token rates alone reported every OCR model as unparsable, which is a
        # model the operator never sees rather than one they can adopt.
        priced = input_rate is not None and output_rate is not None
        # A speech model billed on the audio it returns cannot be priced from
        # this: the gateway counts no audio output. Left unpriced, so the
        # operator types a rate that covers it.
        if kind is ModelKind.SPEECH and output_rate and per_mchar is None:
            unparsable.append(model_id or "<unidentified model>")
            continue
        if (
            not model_id
            or not currency
            or not (
                priced
                or per_page is not None
                or per_minute is not None
                or per_mchar is not None
                or per_image is not None
            )
        ):
            unparsable.append(model_id or "<unidentified model>")
            continue
        if input_rate is None:
            input_rate = Decimal(0)
        if output_rate is None:
            output_rate = Decimal(0)

        context_window, max_output_tokens = _limits_of(entry)

        prices.append(
            CataloguePrice(
                model_id=model_id,
                input_modalities=_string_list(entry.get("input_modalities")),
                output_modalities=_string_list(entry.get("output_modalities")),
                supported_features=_string_list(entry.get("supported_features")),
                input_per_mtok=input_rate,
                output_per_mtok=output_rate,
                currency=str(currency).upper(),
                per_page=per_page,
                per_minute=per_minute,
                per_mchar=per_mchar,
                per_image=per_image,
                per_extra_megapixel=per_extra_megapixel,
                cache_read_per_mtok=_as_decimal(_first(source, _CACHE_READ_KEYS)),
                cache_write_per_mtok=_as_decimal(_first(source, _CACHE_WRITE_KEYS)),
                context_window=context_window,
                max_output_tokens=max_output_tokens,
                kind=kind,
            )
        )

    return prices, unparsable


def _string_list(value: Any) -> tuple[str, ...]:
    """A catalogue's string array, normalised and deduplicated.

    Lower-cased and sorted so that two imports of the same model produce the
    same value, and a re-import is therefore visibly a no-op rather than a
    change nobody made.
    """
    if not isinstance(value, list):
        return ()
    seen = {str(item).strip().lower() for item in value if str(item).strip()}
    return tuple(sorted(seen))


_TRANSCRIPTION_TAGS = frozenset(
    {"transcription", "speech-to-text", "speech to text", "stt", "asr", "audio transcription"}
)
_SPEECH_TAGS = frozenset({"tts", "text-to-speech", "text to speech", "speech synthesis"})
#: On its own `speech` also describes a chat model that hears or talks, so it
#: yields to modalities that say the model is one (`_is_speech_tagged`).
_BARE_SPEECH_TAG = "speech"


#: What a model list's own `task` field says a model is, for the servers that
#: report one (speaches, Hugging Face-style lists). Hugging Face pipeline tags.
_TASK_KINDS: dict[str, ModelKind] = {
    "automatic-speech-recognition": ModelKind.TRANSCRIPTION,
    "text-to-speech": ModelKind.SPEECH,
    "feature-extraction": ModelKind.EMBEDDING,
    "sentence-similarity": ModelKind.EMBEDDING,
    "text-generation": ModelKind.CHAT,
    "image-text-to-text": ModelKind.CHAT,
    "text-to-image": ModelKind.IMAGE,
}


def _task_of(entry: dict[str, Any]) -> str | None:
    task = entry.get("task")
    if isinstance(task, str) and task.strip():
        return task.strip().lower()
    return None


def is_callable_entry(entry: Any) -> bool:
    """Whether a listed model is something a Pystino route can call.

    An entry that states a `task` we have no route for (``voice-activity-detection``
    on speaches, or any task not in ``_TASK_KINDS``) is not offered for import:
    it used to arrive as a chat model that fails on first use. No `task` (the
    common case) is callable, and the kind is inferred as before.
    """
    if not isinstance(entry, dict):
        return True
    task = _task_of(entry)
    return task is None or task in _TASK_KINDS


def _is_speech_tagged(entry: dict[str, Any], tags: set[str]) -> bool:
    """Whether *tags* say the model is text to speech."""
    if tags & _SPEECH_TAGS:
        return True
    if _BARE_SPEECH_TAG not in tags:
        return False
    return "text" not in _string_list(entry.get("output_modalities")) and (
        "audio" not in _string_list(entry.get("input_modalities"))
    )


def _kind_of(entry: dict[str, Any]) -> ModelKind:
    """What a catalogue entry says the model produces.

    Cortecs derives `output_modalities` from its model tags, so an embedding
    model reports `embeddings` there and an image model reports `image`. The
    name check is a fallback for catalogues that say nothing: "embed" in a
    model id is a strong enough signal to be worth using, and getting it wrong
    only means the model is refused on the wrong route with a message naming
    the fix.

    No name fallback for images. "image" appears in the id of plenty of models
    that *accept* images and generate text, and mislabelling one of those would
    take it off the chat route entirely — a worse failure than leaving an image
    model to be labelled by hand.
    """
    # A stated task is the server's own word for what the model does, and beats
    # every inference below (speaches lists a Whisper model as chat-shaped).
    task = _task_of(entry)
    if task is not None and task in _TASK_KINDS:
        return _TASK_KINDS[task]

    # Tags first, and only for OCR. An OCR model reports `output_modalities:
    # ["text"]` exactly as a chat model does — the modalities genuinely cannot
    # tell them apart — while its `tags` say `OCR` and its `input_modalities`
    # say `file`. Read from the tag rather than inferred from "file" being
    # accepted, because plenty of chat models accept documents too (33 of them
    # carry the `Document` tag) and mislabelling one would take it off the chat
    # route entirely.
    tags = entry.get("tags")
    if isinstance(tags, list):
        lowered_tags = {str(tag).strip().lower() for tag in tags}
        if "ocr" in lowered_tags:
            return ModelKind.OCR
        # Speech to text reports `text` out like a chat model, so the tag is
        # the unambiguous signal where there is one. Before the speech tags:
        # a model tagged both ("speech", "transcription") is speech to text.
        if lowered_tags & _TRANSCRIPTION_TAGS:
            return ModelKind.TRANSCRIPTION
        # Text to speech: the tag distinguishes it from a chat model that
        # merely accepts audio.
        if _is_speech_tagged(entry, lowered_tags):
            return ModelKind.SPEECH
        # A decision model reports text in and text out like a chat model, so
        # only the tag tells them apart (ADR 0100). Cortecs lists them under
        # `GET /models?tag=Decision` (`clef-flash`, `laya`; checked 2026-11-04),
        # not in its default `Instruct` listing.
        if "decision" in lowered_tags:
            return ModelKind.DECISION
        # A reranker reports text in, and Cortecs tags it `Rerank` with
        # `output_modalities: ["rerank"]` (checked live 2026-11-06).
        if lowered_tags & {"rerank", "reranker", "reranking"}:
            return ModelKind.RERANK
        # The same trap, one step worse: a search backend's tiers report text
        # in and text out, so nothing about their modalities distinguishes one
        # from a chat model. The tag is written by a search plugin's own
        # `tier_catalogue` (`plugins/search.py`) — but this parser also reads
        # catalogues fetched from counterparties, so an inference provider that
        # tagged a model "Search" would have it labelled this way and refused
        # on the chat route. That is the same recoverable failure the OCR
        # branch above accepts, with the same fix: `kind` is editable, and the
        # 400 names the route that would have worked.
        if "search" in lowered_tags:
            return ModelKind.SEARCH

    inputs = entry.get("input_modalities")
    outputs = entry.get("output_modalities")

    # Text in, audio out: text to speech. Check this before the audio-input
    # transcription case below, whose modalities are the reverse.
    if isinstance(inputs, list) and isinstance(outputs, list):
        lowered_in = {str(item).strip().lower() for item in inputs}
        lowered_out = {str(item).strip().lower() for item in outputs}
        if (
            "text" in lowered_in
            and not (lowered_in - {"text"})
            and "audio" in lowered_out
            and not (lowered_out - {"audio"})
        ):
            return ModelKind.SPEECH

    # Audio in, text out, and *no text in*: a speech-to-text model. A chat model
    # that accepts audio accepts text as well, which is what keeps this from
    # taking every multimodal chat model off the chat route; a model that is
    # audio-only on the way in has nothing but `/v1/audio/transcriptions` to be
    # called through.
    if isinstance(inputs, list) and isinstance(outputs, list):
        lowered_in = {str(item).strip().lower() for item in inputs}
        lowered_out = {str(item).strip().lower() for item in outputs}
        if (
            "audio" in lowered_in
            and not (lowered_in - {"audio"})
            and "text" in lowered_out
            and not (lowered_out - {"text"})
        ):
            return ModelKind.TRANSCRIPTION

    modalities = entry.get("output_modalities")
    if isinstance(modalities, list):
        lowered = [str(item).lower() for item in modalities]
        if any(item.startswith("rerank") for item in lowered):
            return ModelKind.RERANK
        if any(item.startswith("embed") for item in lowered):
            return ModelKind.EMBEDDING
        if any(item.startswith("image") for item in lowered):
            return ModelKind.IMAGE
        if lowered:
            return ModelKind.CHAT

    identifier = str(_first(entry, _ID_KEYS) or "").lower()
    return ModelKind.EMBEDDING if "embed" in identifier else ModelKind.CHAT


def _catalogue_entries(payload: Any) -> Iterable[Any]:
    """The list of entries a catalogue payload carries, however it is wrapped.

    Some counterparties answer with a bare list, most wrap one in a dict under
    a name of their choosing. Everything that reads a payload *wider* than its
    prices — kinds, tags — walks it through here, so the two answers stay in
    agreement about what an entry even is.
    """
    if isinstance(payload, list):
        return [entry for entry in payload if is_callable_entry(entry)]
    if isinstance(payload, dict):
        found = _first(payload, _LIST_KEYS)
        return (
            [entry for entry in found if is_callable_entry(entry)]
            if isinstance(found, list)
            else []
        )
    return []


def facts_by_id(payload: Any) -> dict[str, dict[str, Any]]:
    """What each entry says about the model besides a price: modalities,
    features, kind and limits, priced or not.

    A price filled from the catalogue's hints is made from an id alone, so it
    would import with no modalities (a model that takes images shown as text
    only) and no context window. The facts are in the listing; this reads them
    the way ``kinds_by_id`` and ``limits_by_id`` do, without needing a price.
    """
    facts: dict[str, dict[str, Any]] = {}
    for entry in _catalogue_entries(payload):
        if not isinstance(entry, dict):
            continue
        raw_id = _first(entry, _ID_KEYS)
        if raw_id is None:
            continue
        context, output = _limits_of(entry)
        facts[str(raw_id)] = {
            "kind": _kind_of(entry),
            "input_modalities": _string_list(entry.get("input_modalities")),
            "output_modalities": _string_list(entry.get("output_modalities")),
            "supported_features": _string_list(entry.get("supported_features")),
            "context_window": context,
            "max_output_tokens": output,
        }
    return facts


def is_pystino_listing(payload: Any) -> bool:
    """Whether a model list was served by another Pystino gateway.

    Recognised by what no other OpenAI-compatible server sends: every entry of
    a Pystino ``GET /v1/models`` carries ``decision_forms`` (a list) beside a
    ``kind``. Read from the listing rather than configured, so a provider row
    seeded from ``GATEWAY_UPSTREAM__*`` (which names no plugin) is recognised
    without a setting of its own.
    """
    entries = [e for e in _catalogue_entries(payload) if isinstance(e, dict)]
    return bool(entries) and all(
        isinstance(e.get("decision_forms"), list) and isinstance(e.get("kind"), str)
        for e in entries
    )


def pystino_extras_by_id(payload: Any) -> dict[str, dict[str, Any]]:
    """What another Pystino reports about a model beyond its modalities and limits.

    ``display_name``, ``description``, the reasoning efforts and the operator's
    input cap. Read only from a Pystino listing (or a provider with the
    ``pystino`` plugin): on any other server ``description`` and
    ``max_input_tokens`` mean something else (a LiteLLM ``max_input_tokens`` is
    the context size), and carrying them over would be a guess.
    """
    extras: dict[str, dict[str, Any]] = {}
    for entry in _catalogue_entries(payload):
        if not isinstance(entry, dict):
            continue
        raw_id = _first(entry, _ID_KEYS)
        if raw_id is None:
            continue
        efforts = entry.get("reasoning_efforts")
        extras[str(raw_id)] = {
            "display_name": _text(entry.get("display_name"), 255),
            "description": _text(entry.get("description"), 100_000),
            "default_reasoning_effort": _text(entry.get("default_reasoning_effort"), 16),
            "reasoning_efforts": [str(e) for e in efforts if str(e).strip()]
            if isinstance(efforts, list)
            else None,
            "max_input_tokens": _positive_int(entry.get("max_input_tokens")),
        }
    return extras


def _text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value[:limit]


def kinds_by_id(payload: Any) -> dict[str, ModelKind]:
    """What kind each entry in a catalogue declares, whether or not it is priced.

    `parse_catalogue` reports an unpriced entry as a bare id, which is all the
    *pricing* code needs — and left discovery showing an unpriced OCR or
    embedding model as `chat`, because a row built from an id alone has no kind
    to carry and the default is chat. The kind is right there in the entry; this
    reads it without requiring a price.

    Only entries with a usable id appear: a kind for a model nobody can name is
    not usable by anything.
    """
    entries = _catalogue_entries(payload)

    kinds: dict[str, ModelKind] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_id = _first(entry, _ID_KEYS)
        if raw_id is None:
            continue
        kinds[str(raw_id)] = _kind_of(entry)
    return kinds


def _differs(existing: ModelPrice | None, candidate: CataloguePrice) -> bool:
    """Whether *candidate* is a genuine change from the price now in force."""
    if existing is None:
        return True
    return (
        existing.input_per_mtok != candidate.input_per_mtok
        or existing.output_per_mtok != candidate.output_per_mtok
        or existing.cache_read_per_mtok != candidate.cache_read_per_mtok
        or existing.cache_write_per_mtok != candidate.cache_write_per_mtok
        # Without this a changed page rate re-imports as "unchanged" and the
        # deployment keeps billing yesterday's price.
        or existing.per_page != candidate.per_page
        or existing.per_minute != candidate.per_minute
        # Blank and zero are one price on a kind not metered on characters.
        or (
            existing.per_mchar != candidate.per_mchar
            and (
                candidate.kind is ModelKind.SPEECH
                or bool(existing.per_mchar or candidate.per_mchar)
            )
        )
        or existing.per_image != candidate.per_image
        or existing.per_extra_megapixel != candidate.per_extra_megapixel
        or existing.currency.upper() != candidate.currency
    )


async def import_prices(
    session: AsyncSession,
    prices: Sequence[CataloguePrice],
    *,
    billing_currency: str,
    dry_run: bool = True,
    match_on_upstream_model: bool = True,
) -> ImportReport:
    """Write new price rows for models we already know about.

    Models absent from our catalogue are **not** created. Which models exist and
    which groups may reach them is an administrative decision; a pricing importer
    that silently added 56 models to the catalogue would make that decision by
    accident.
    """
    report = ImportReport()
    if not prices:
        return report

    # Served models only. An alias has no upstream model of its own and no
    # price to strike (ADR 0101): its target carries the price, and matching an
    # alias row here would write a rate onto a row that never reaches a
    # provider. The filter is here rather than in `by_name` so that `name` is
    # not polluted either — a community price file naming "fast" must report an
    # unknown model, not silently reprice an alias by its client-facing name.
    catalogue = list(
        (
            await session.execute(
                # Deployment models only: a user's private model is priced by
                # its owner and no community file may reprice it.
                select(ModelDef).where(ModelDef.is_alias.is_(False), ModelDef.owner_id.is_(None))
            )
        )
        .scalars()
        .all()
    )
    by_name: dict[str, ModelDef] = {known.name: known for known in catalogue}
    if match_on_upstream_model:
        # The published id is the *upstream* model name, which is what our
        # `upstream_model` column holds; `name` is ours to choose. A None can
        # never appear: the query above excluded aliases, and
        # `ck_models_alias_or_served` leaves an upstream model non-null on every
        # row that remains. Checked rather than asserted, because a `None` here
        # would silently become the key `None` and match a candidate with a
        # missing model_id.
        for known in catalogue:
            if known.upstream_model is not None:
                by_name.setdefault(known.upstream_model, known)

    for candidate in prices:
        model = by_name.get(candidate.model_id)
        if model is None:
            report.unknown_models.append(candidate.model_id)
            continue

        if candidate.currency != billing_currency.upper():
            report.currency_mismatches.append((candidate.model_id, candidate.currency))
            continue

        existing_rows = list(
            (await session.execute(select(ModelPrice).where(ModelPrice.model_id == model.id)))
            .scalars()
            .all()
        )
        current = select_price(existing_rows)

        if not _differs(current, candidate):
            report.unchanged.append(model.name)
            continue

        report.created.append(model.name)
        if dry_run:
            continue

        session.add(
            ModelPrice(
                model_id=model.id,
                input_per_mtok=candidate.input_per_mtok,
                output_per_mtok=candidate.output_per_mtok,
                cache_read_per_mtok=candidate.cache_read_per_mtok,
                cache_write_per_mtok=candidate.cache_write_per_mtok,
                # The non-token units. `per_page` was missing here, so an OCR
                # model's price imported with its whole charge dropped and read
                # as free; found while adding `per_minute` beside it.
                per_page=candidate.per_page,
                per_minute=candidate.per_minute,
                per_mchar=candidate.per_mchar,
                per_image=candidate.per_image,
                per_extra_megapixel=candidate.per_extra_megapixel,
                # Set by an operator, never published by a catalogue: a price
                # change must not drop them (and so stop billing by size, or
                # stop pricing the provider's searches).
                per_image_by_size=current.per_image_by_size if current else None,
                per_search=current.per_search if current else None,
                currency=candidate.currency,
                effective_from=utcnow(),
                # Whatever provider this catalogue belongs to. It said
                # `CORTECS` when Cortecs was the only importer, which made every
                # later provider's prices read as Cortecs' (ADR 0053).
                source=PriceSource.CATALOGUE,
            )
        )
        if candidate.context_window and not model.context_window:
            model.context_window = candidate.context_window

    if not dry_run:
        await session.commit()

    return report
