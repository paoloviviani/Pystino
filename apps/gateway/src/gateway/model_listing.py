"""A provider's model list, rewritten by what its catalogue entry says (ADR 0182).

``model_list`` maps the provider's names and units onto the ones
``gateway.pricing`` reads, and ``models`` writes facts about a listed model by
hand. Both act on the payload **before** it is read, so prices, limits and
features keep exactly one reader. Pure functions: no I/O, and the payload passed
in is never changed.

Prices are the part that bills. A declared price path that does not yield a
finite, non-negative number leaves the model unpriced, which the import refuses;
it never falls back to another key the reader happens to know.
"""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Final, get_args

from gateway import pricing
from gateway.catalogue import CatalogueEntry, ModelFacts, ModelList
from gateway.models import ModelKind
from gateway.schemas import ReasoningEffortChoice

_EFFORTS: Final = frozenset(get_args(ReasoningEffortChoice))
_MILLION: Final = Decimal(1_000_000)
#: A number outside these orders of magnitude is no price or limit, and turning
#: ``1e999999`` into digits would stall the process.
_MAGNITUDES: Final = range(-12, 13)
#: What the ledger's price columns (20 digits, 8 decimals) and an integer limit hold.
_RATE_CEILING: Final = Decimal(10) ** 12
_LIMIT_CEILING: Final = 2**31 - 1

#: ``(declared field, canonical key, names the reader already knows)``.
_PRICES: Final = (
    ("input_price", "input", pricing._INPUT_KEYS),
    ("output_price", "output", pricing._OUTPUT_KEYS),
    ("cache_read_price", "cache_read", pricing._CACHE_READ_KEYS),
    # A model may list no cache rate (Chutes has no cache write price at all):
    # its cached tokens are then billed at the input rate, so nothing is free.
    ("cache_write_price", "cache_write", pricing._CACHE_WRITE_KEYS),
)
#: Rates that are not per token, so ``price_per`` says nothing about them.
_OTHER_RATE_KEYS: Final = (
    *pricing._PAGE_KEYS,
    *pricing._MINUTE_KEYS,
    *pricing._AUDIO_SECOND_KEYS,
    *pricing._IMAGE_KEYS,
    *pricing._EXTRA_MEGAPIXEL_KEYS,
    *pricing._CHARACTER_KEYS,
)
#: The rate that bills a kind not metered in tokens; any other kind has none.
_BILLING_UNITS: Final[Mapping[ModelKind, tuple[str, ...]]] = {
    ModelKind.OCR: pricing._PAGE_KEYS,
    ModelKind.TRANSCRIPTION: (*pricing._MINUTE_KEYS, *pricing._AUDIO_SECOND_KEYS),
    ModelKind.IMAGE: pricing._IMAGE_KEYS,
    ModelKind.SPEECH: pricing._CHARACTER_KEYS,
}
#: How each kind is said to the reader (``pricing._kind_of``): a ``task`` or a
#: tag, plus the output modality that makes the statement count as the
#: listing's own (``with_listing_facts``).
_KIND_MARKS: Final[Mapping[str, tuple[str | None, str | None, str]]] = {
    "chat": ("text-generation", None, "text"),
    "embedding": ("feature-extraction", None, "embeddings"),
    "image": ("text-to-image", None, "image"),
    "transcription": ("automatic-speech-recognition", None, "text"),
    "speech": ("text-to-speech", None, "audio"),
    "ocr": (None, "ocr", "text"),
    "decision": (None, "decision", "text"),
    "rerank": (None, "rerank", "rerank"),
}


@dataclass(frozen=True, slots=True)
class RewrittenListing:
    payload: Any
    #: ``{model id: efforts}`` from the entry. Kept apart from the payload: the
    #: reader of efforts (``pystino_extras_by_id``) also reads names,
    #: descriptions and input caps, which an ordinary provider's list must not set.
    reasoning_efforts: dict[str, list[str]] = field(default_factory=dict)


def rewrite_listing(
    payload: Any,
    entry: CatalogueEntry | None,
    *,
    model_list: bool = True,
    prices: bool = True,
) -> RewrittenListing:
    """*payload* as *entry* says to read it; unchanged when it says nothing.

    ``model_list=False`` applies only ``models``, for a provider whose type
    reads its own list. ``prices=False`` leaves the list's prices as they are,
    for a self-hosted server, where a mapping that fails would read as free.
    """
    mapping = entry.model_list if entry is not None and model_list else None
    facts = entry.models if entry is not None else {}
    if mapping is None and not facts:
        return RewrittenListing(payload)

    key: str | None = None
    items: Any = payload
    if isinstance(payload, dict):
        key = next((k for k in pricing._LIST_KEYS if payload.get(k) is not None), None)
        items = payload.get(key) if key is not None else None
    if not isinstance(items, list):
        return RewrittenListing(payload)

    efforts: dict[str, list[str]] = {}
    rewritten: list[Any] = []
    for item in items:
        if not isinstance(item, dict):
            rewritten.append(item)
            continue
        raw_id = pricing._first(item, pricing._ID_KEYS)
        model_id = None if raw_id is None else str(raw_id)
        hand = facts.get(model_id) if model_id is not None else None
        new = deepcopy(item)
        if hand is not None and hand.kind is not None:
            _mark_kind(new, hand.kind)
        if mapping is not None:
            _map_facts(new, item, mapping)
        if hand is not None:
            _write_facts(new, hand)
        if prices and mapping is not None and mapping.price_per is not None:
            _map_prices(new, item, mapping, hand)
        rewritten.append(new)

        if model_id is None:
            continue
        if hand is not None and hand.reasoning_efforts is not None:
            stated: Any = list(hand.reasoning_efforts)
        elif mapping is not None and "reasoning_efforts" in mapping.fields:
            stated = _value(item, mapping.fields["reasoning_efforts"])
        else:
            stated = None
        if isinstance(stated, list):
            known = [e for e in stated if isinstance(e, str) and e in _EFFORTS]
            # Written by hand, an empty list says the model takes none.
            if known or (hand is not None and hand.reasoning_efforts is not None):
                efforts[model_id] = list(dict.fromkeys(known))

    result = rewritten if key is None else {**payload, key: rewritten}
    return RewrittenListing(result, efforts)


def _value(entry: Mapping[str, Any], path: str) -> Any:
    """What a dotted path holds, or ``None``."""
    node: Any = entry
    for part in path.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def _holds(entry: Mapping[str, Any], path: str) -> bool:
    """Whether an ``inputs`` / ``features`` path says yes: the value is ``true``,
    or the path reaches a list and the rest of it is one of the members."""
    node: Any = entry
    parts = path.split(".")
    for index, part in enumerate(parts):
        if isinstance(node, list):
            return ".".join(parts[index:]) in node
        if not isinstance(node, dict):
            return False
        node = node.get(part)
    return node is True


def _replace(entry: dict[str, Any], keys: tuple[str, ...], key: str, value: int) -> None:
    """One limit under one name: the reader takes the first of several, so any
    other spelling left on the entry could outrank what was said."""
    for other in keys:
        entry.pop(other, None)
    entry[key] = value


def _set_limits(entry: dict[str, Any], context: int | None, output: int | None) -> None:
    if context is not None:
        _replace(entry, pricing._CONTEXT_KEYS, "context_length", context)
    if output is not None:
        _replace(entry, pricing._OUTPUT_LIMIT_KEYS, "max_output_tokens", output)


def _set_inputs(entry: dict[str, Any], inputs: list[str]) -> None:
    entry["input_modalities"] = inputs
    # OpenRouter's parser reads them from here.
    architecture = entry.get("architecture")
    if isinstance(architecture, dict) and "input_modalities" in architecture:
        architecture["input_modalities"] = inputs


def _strings(value: Any) -> list[str]:
    return [str(item) for item in value] if isinstance(value, list) else []


def _map_facts(new: dict[str, Any], item: Mapping[str, Any], mapping: ModelList) -> None:
    limits: list[int | None] = []
    for name in ("context_window", "max_output_tokens"):
        path = mapping.fields.get(name)
        value = _value(item, path) if path is not None else None
        rate = _rate(value)
        limits.append(int(rate) if rate is not None and 1 <= rate <= _LIMIT_CEILING else None)
    _set_limits(new, *limits)

    inputs = [name for name, path in mapping.inputs.items() if _holds(item, path)]
    if inputs:
        _set_inputs(
            new,
            list(dict.fromkeys(["text", *_strings(new.get("input_modalities")), *inputs])),
        )
    features = [name for name, path in mapping.features.items() if _holds(item, path)]
    if features:
        new["supported_features"] = list(
            dict.fromkeys([*_strings(new.get("supported_features")), *features])
        )


def _mark_kind(new: dict[str, Any], kind: str) -> None:
    task, tag, output = _KIND_MARKS[kind]
    new.pop("task", None)
    if task is not None:
        new["task"] = task
    if tag is not None:
        new["tags"] = [tag]
    outputs = new.get("output_modalities")
    if not outputs or pricing._kind_of({"output_modalities": outputs}) is not ModelKind(kind):
        new["output_modalities"] = [output]


def _write_facts(new: dict[str, Any], hand: ModelFacts) -> None:
    _set_limits(new, hand.context_window, hand.max_output_tokens)
    if hand.input_modalities is not None:
        _set_inputs(new, list(hand.input_modalities))
    if hand.features is not None:
        new["supported_features"] = list(hand.features)


def _rate(value: Any) -> Decimal | None:
    """A finite, non-negative number of a believable size, never through float."""
    rate = pricing._as_decimal(value.strip() if isinstance(value, str) else value)
    if rate is None:
        return None
    if not rate:
        return Decimal(0)  # "0e-999999999" is zero too, and shorter written so
    return rate if rate.adjusted() in _MAGNITUDES else None


def _kind_is_stated(new: Mapping[str, Any], hand: ModelFacts | None) -> bool:
    """Whether the list or ``models`` says this is an embedding or rerank model.
    The reader's guess from "embed" in a name does not count."""
    if hand is not None and hand.kind is not None:
        return hand.kind in ("embedding", "rerank")
    nameless = {k: v for k, v in new.items() if k not in pricing._ID_KEYS}
    return pricing._kind_of(nameless) in (ModelKind.EMBEDDING, ModelKind.RERANK)


def _map_prices(
    new: dict[str, Any], item: Mapping[str, Any], mapping: ModelList, hand: ModelFacts | None
) -> None:
    """``pricing`` in canonical keys, per million tokens; empty means unpriced."""
    nested = pricing._first(dict(item), pricing._PRICING_KEYS)
    source: Mapping[str, Any] = nested if isinstance(nested, dict) else item
    factor = _MILLION if mapping.price_per == "token" else Decimal(1)
    # Every currency the list states for this model. Two leave no way to tell
    # which figure is in which.
    holders: list[Mapping[str, Any]] = [item, source]
    for declared, _, _ in _PRICES:
        if (path := mapping.fields.get(declared)) is None or "." not in path:
            continue
        parent = _value(item, path.rpartition(".")[0])
        if isinstance(parent, dict):
            holders.append(parent)
    stated = {str(h["currency"]).upper() for h in holders if h.get("currency")}

    rates: dict[str, Any] = {}
    failed = len(stated) > 1
    output_absent = False
    for declared, key, known_keys in _PRICES:
        path = mapping.fields.get(declared)
        raw = _value(item, path) if path is not None else pricing._first(dict(source), known_keys)
        if key == "output":
            output_absent = raw is None
        rate = _rate(raw)
        if rate is not None and rate * factor >= _RATE_CEILING:
            rate = None
        if rate is not None:
            rates[key] = format(rate * factor, "f")
        elif path is not None and (raw is not None or key == "input"):
            # Declared and unreadable. A missing output is settled below, for
            # the one kind that has none to give.
            failed = True

    if "output" not in rates and output_absent and "input" in rates and _kind_is_stated(new, hand):
        rates["output"] = "0"
    if "output" not in rates and "output_price" in mapping.fields:
        failed = True

    # Page, minute and image rates the list prices today keep being read. Without
    # a currency of the list's own they stay unread: the file's currency describes
    # the token prices it maps.
    units = {k: source[k] for k in _OTHER_RATE_KEYS if k in source} if stated else {}
    # Token rates of 0 are a price only beside a rate in the unit that bills this
    # kind: any other unit is read and then meters nothing. A list says 0 for
    # models priced some other way far more often than it gives one away, and a
    # person can type the 0.
    free = not any(Decimal(rates.get(key, 0)) for key in ("input", "output"))
    billing = _BILLING_UNITS.get(pricing._kind_of(new), ())
    if failed or (free and not any(_rate(units.get(k)) for k in billing)):
        rates = {}
    else:
        rates.update(units)
    if rates:
        rates["currency"] = next(iter(stated), mapping.currency)
    for other in pricing._PRICING_KEYS:
        new.pop(other, None)
    new["pricing"] = rates
