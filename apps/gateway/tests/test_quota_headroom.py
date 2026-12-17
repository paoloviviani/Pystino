"""A cost cap with less headroom than one request's minimum refuses that request (P50).

Admission used to compare only what the window held *before* the request with
the limit (``current >= limit``), so a cap with EUR 0.001 left admitted a
EUR 0.007 search, and a prompt that alone cost more than the headroom. The
reservation was right and was ignored by the check.

The rule now: refused when the headroom is below the request's **minimum** (its
prompt, or the per-request price of a search, page, image or audio minute); a
request admitted above that may still overshoot by what it then actually uses
(the bounded overshoot of ADR 0009 and #92). Every metered kind is run through
``_metered.begin``, the path every ``/v1`` route shares, once per rule scope and
window kind.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

import pytest
from conftest import Seeded
from fastapi.responses import JSONResponse
from gateway.accounting.cost import TokenCounts
from gateway.models import (
    ApiSurface,
    LimitAppliesTo,
    LimitMetric,
    LimitRule,
    LimitScope,
    ModelPrice,
)
from gateway.periods import PeriodKind
from gateway.quota import QuotaAmounts
from gateway.routers import _metered
from gateway.routers._metered import ResolvedModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_own_search_metering import principal_and_model
from test_search_pricing import price
from test_search_surface import add_backend

COST = LimitMetric.COST


@dataclass(frozen=True)
class Kind:
    surface: ApiSurface
    counts: TokenCounts
    #: The cheapest this request can be, in EUR (the seeded prices below).
    minimum: Decimal
    searches: int = 0
    realistic: bool = False


KINDS = {
    # 100k prompt tokens at EUR 1/Mtok = 0.1; the completion is only a guess.
    "chat": Kind(
        ApiSurface.CHAT_COMPLETIONS,
        TokenCounts(prompt=100_000, completion=1000),
        Decimal("0.1"),
        realistic=True,
    ),
    "responses": Kind(
        ApiSurface.RESPONSES,
        TokenCounts(prompt=100_000, completion=1000),
        Decimal("0.1"),
        realistic=True,
    ),
    "messages": Kind(
        ApiSurface.MESSAGES,
        TokenCounts(prompt=100_000, completion=1000),
        Decimal("0.1"),
        realistic=True,
    ),
    "embeddings": Kind(ApiSurface.EMBEDDINGS, TokenCounts(prompt=100_000), Decimal("0.1")),
    "search": Kind(ApiSurface.SEARCH, TokenCounts(), Decimal("0.007"), searches=1),
    "ocr": Kind(ApiSurface.OCR, TokenCounts(pages=3), Decimal("0.03")),
    "transcription": Kind(
        ApiSurface.TRANSCRIPTION, TokenCounts(audio_seconds=Decimal(120)), Decimal("0.012")
    ),
    "images": Kind(ApiSurface.IMAGES, TokenCounts(images=2), Decimal("0.08")),
}
TINY = Decimal("0.0001")


async def setup_prices(session: AsyncSession, seeded: Seeded) -> None:
    row = (
        await session.execute(select(ModelPrice).where(ModelPrice.model_id == seeded.model.id))
    ).scalar_one()
    row.per_image = Decimal("0.04")
    row.per_page = Decimal("0.01")
    row.per_minute = Decimal("0.006")
    row.per_search = Decimal("0.01")
    await session.commit()
    await add_backend(session, seeded)
    await price(session, "0.007")


async def add_cap(
    session: AsyncSession, seeded: Seeded, *, limit: Decimal, scope: str, window: str
) -> None:
    rule = LimitRule(
        name=f"{scope}-{window}",
        scope=LimitScope.GROUP if scope == "group" else LimitScope.GLOBAL,
        scope_id=seeded.group.id if scope == "group" else None,
        applies_to=LimitAppliesTo.EACH_USER if scope == "user" else LimitAppliesTo.AGGREGATE,
        metric=COST,
        window_seconds=3600 if window == "rolling" else None,
        period=PeriodKind.MONTH if window == "calendar" else None,
        limit_value=limit,
    )
    session.add(rule)
    await session.commit()


async def attempt(
    app: object,
    seeded: Seeded,
    session_factory: async_sessionmaker[AsyncSession],
    kind: Kind,
    *,
    spent: Decimal,
) -> object:
    """Spend *spent* against the caller, then ask to start one request of *kind*."""
    state = app.state  # type: ignore[attr-defined]
    async with session_factory() as db:
        principal, model = await principal_and_model(db, seeded)
        if spent:
            await state.quota_engine.check_and_reserve(
                db, principal.quota_subject, QuotaAmounts(cost=spent)
            )
        return await _metered.begin(
            fx=state.fx,
            session_factory=session_factory,
            session=db,
            principal=principal,
            settings=state.settings,
            quota=state.quota_engine,
            estimator=state.token_estimator,
            resolved=ResolvedModel(model=model, requested_name=model.name),
            surface=kind.surface,
            request_id=f"req-headroom-{kind.surface}",
            worst_case=kind.counts,
            worst_case_own_searches=kind.searches,
            search_backend="linkup" if kind.searches else None,
            realistic_completion=kind.realistic,
        )


@pytest.mark.parametrize("window", ["rolling", "calendar"])
@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize("name", list(KINDS))
async def test_headroom_below_the_minimum_refuses_the_request(
    app: object,
    seeded: Seeded,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    name: str,
    scope: str,
    window: str,
) -> None:
    kind = KINDS[name]
    await setup_prices(session, seeded)
    # EUR 0.0001 short of what this request cannot go below, with real spend
    # already in the window (the case that slipped through: current < limit).
    limit = Decimal("1")
    await add_cap(session, seeded, limit=limit, scope=scope, window=window)
    outcome = await attempt(app, seeded, session_factory, kind, spent=limit - kind.minimum + TINY)

    assert isinstance(outcome, JSONResponse)
    assert outcome.status_code == 429


@pytest.mark.parametrize("window", ["rolling", "calendar"])
@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize("name", list(KINDS))
async def test_headroom_that_holds_the_minimum_admits_it(
    app: object,
    seeded: Seeded,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    name: str,
    scope: str,
    window: str,
) -> None:
    """Exactly the minimum is enough; the bounded overshoot of #92 stays."""
    kind = KINDS[name]
    await setup_prices(session, seeded)
    limit = Decimal("1")
    await add_cap(session, seeded, limit=limit, scope=scope, window=window)
    outcome = await attempt(app, seeded, session_factory, kind, spent=limit - kind.minimum)

    assert isinstance(outcome, _metered.Metered)


async def test_an_unpriced_request_is_still_admitted_below_the_cap(
    app: object,
    seeded: Seeded,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Zero minimum: nothing to be short of, so only a spent cap refuses."""
    await setup_prices(session, seeded)
    await add_cap(session, seeded, limit=Decimal("1"), scope="group", window="rolling")
    free = Kind(ApiSurface.EMBEDDINGS, TokenCounts(), Decimal(0))
    outcome = await attempt(app, seeded, session_factory, free, spent=Decimal("0.9999"))
    assert isinstance(outcome, _metered.Metered)


async def test_a_chat_request_is_admitted_on_its_prompt_alone(
    app: object,
    seeded: Seeded,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The completion is a guess (#92): headroom for the prompt but not for the
    guessed answer admits, and may overshoot by the answer, as documented."""
    await setup_prices(session, seeded)
    kind = KINDS["chat"]
    await add_cap(session, seeded, limit=Decimal("1"), scope="group", window="rolling")
    # Headroom 0.1005: the 0.1 prompt fits, the 0.002 completion guess does not.
    outcome = await attempt(app, seeded, session_factory, kind, spent=Decimal("0.8995"))
    assert isinstance(outcome, _metered.Metered)


async def test_a_chat_request_with_a_search_tool_is_not_refused_for_searches_it_may_not_run(
    app: object,
    seeded: Seeded,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The search bound is a ceiling the model may stay under: not a minimum."""
    await setup_prices(session, seeded)
    await add_cap(session, seeded, limit=Decimal("0.05"), scope="group", window="rolling")
    kind = Kind(
        ApiSurface.CHAT_COMPLETIONS,
        TokenCounts(prompt=100, completion=100, searches=5),
        Decimal(0),
        realistic=True,
    )
    # 5 searches would be EUR 0.05, the whole cap; the prompt is EUR 0.0001.
    outcome = await attempt(app, seeded, session_factory, kind, spent=Decimal(0))
    assert isinstance(outcome, _metered.Metered)
