"""What a catalogue row's status is, and whether it has a price for its kind.

The console's Models screen shows one status per model and counts, per kind,
the models that need a price. It used to work both out in the browser over the
one page it had loaded, so tab counts and filters were page-local. They are now
the server's, over the whole catalogue, and this module is the one definition:
`apps/console/src/lib/modelCatalogue.ts` keeps a twin (`statusOf`, `ratesFor`)
for the alias rows it builds itself, and `tests/test_model_list_filters.py`
pins the rules both read.

**Status, in this order.** A model an administrator switched off is
``inactive`` whatever else is true of it. Then ``provider_off``: it explains
why a live-looking model does not answer. Then ``needs_price``: an unpriced
model serves and records a cost of zero, a quiet way to give money away. Else
``active``. A model is counted as needing a price only when its price is the
one thing between it and active.

**A price is the rate the kind is metered on.** A transcription model whose
price row has only token rates is unpriced for transcription; an image model
at 0/0 with no per-image rate is a leftover import, not a free model, unless
its provider is the administrator's own machine, where zero is the true cost.
A per-image rate **set** to zero is a price: an administrator can type one, and
discovery stores one for a model listed at 0/0 with no per-image rate, which is
how Cortecs lists the one it gives away (`pricing.parse_catalogue`).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from gateway.models import ModelKind, ModelPrice
from gateway.pricing import CataloguePrice

ModelStatus = Literal["active", "needs_price", "provider_off", "inactive"]
STATUSES: tuple[ModelStatus, ...] = ("active", "needs_price", "provider_off", "inactive")


def _zero(value: Decimal | str | None) -> bool:
    return value is None or Decimal(value) == 0


def has_rate_for_kind(kind: ModelKind, price: ModelPrice | None, *, self_hosted: bool) -> bool:
    """Whether *price* carries the rate this kind is metered on."""
    if price is None:
        return False
    if kind is ModelKind.TRANSCRIPTION:
        return price.per_minute is not None
    if kind is ModelKind.SPEECH:
        # Either rate prices it; a zero input rate alone is a row with no price.
        return price.per_mchar is not None or not _zero(price.input_per_mtok) or self_hosted
    if kind is ModelKind.OCR:
        return price.per_page is not None
    if kind is ModelKind.IMAGE:
        # Set at all, zero included: only an absent rate is a missing one.
        if price.per_image is not None or price.per_image_by_size:
            return True
        if not _zero(price.input_per_mtok) or not _zero(price.output_per_mtok):
            return True
        return self_hosted
    # chat, embedding, rerank, decision: the token rates are always present on a row.
    return True


def price_fits_kind(kind: ModelKind, price: CataloguePrice, *, self_hosted: bool) -> bool:
    """Whether a catalogue price quoted for one kind can bill a model of *kind*.

    Asked at import when the administrator changes a row's kind. Token rates on
    a transcription model record a request at zero when the provider's reply
    carries no token usage. A per-minute rate is asked for all the same, though
    a reply with usage would be billed on tokens: a listing's token rates do not
    say the transcription route reports them, and the community file's text
    input rate is below the audio token rate (gpt-4o-transcribe: 2.5 against 6
    USD per Mtok), so keeping it under-billed audio.

    Stricter than `has_rate_for_kind`, which reads a stored row and takes its
    token rates at their word. The console keeps a twin (`priceFitsKind` in
    `modelCatalogue.ts`).
    """
    if self_hosted:
        return True  # zero is the true cost of the administrator's own machine
    token_kinds = (ModelKind.CHAT, ModelKind.DECISION, ModelKind.EMBEDDING, ModelKind.RERANK)
    if kind is ModelKind.TRANSCRIPTION:
        return price.per_minute is not None
    if kind is ModelKind.OCR:
        return price.per_page is not None
    if kind is ModelKind.IMAGE:
        return (
            price.per_image is not None
            or not _zero(price.input_per_mtok)
            or not _zero(price.output_per_mtok)
        )
    if kind is ModelKind.SPEECH:
        # A token rate for audio output is refused, as in `parse_catalogue`.
        return price.per_mchar is not None or (
            not _zero(price.input_per_mtok) and _zero(price.output_per_mtok)
        )
    if kind in (ModelKind.EMBEDDING, ModelKind.RERANK):
        return price.kind in token_kinds
    if kind in (ModelKind.CHAT, ModelKind.DECISION):
        # An input-only price would give completions away.
        return price.kind in (ModelKind.CHAT, ModelKind.DECISION) or not _zero(
            price.output_per_mtok
        )
    return True  # a search tier is metered per request


def model_status(
    *,
    kind: ModelKind,
    price: ModelPrice | None,
    is_active: bool,
    provider_is_active: bool,
    self_hosted: bool,
    cost_reported: bool = False,
) -> ModelStatus:
    if not is_active:
        return "inactive"
    if not provider_is_active:
        return "provider_off"
    # The provider's own charge is billed (pass-through billing on a type that
    # reports it): a price is only the fallback, so no price is not "needs a price".
    if not cost_reported and not has_rate_for_kind(kind, price, self_hosted=self_hosted):
        return "needs_price"
    return "active"
