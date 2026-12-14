"""Close the ledger rows that never settled, and hand back what they reserved.

A request is ``in_progress`` from admission until its settle. When the process
serving it dies between the two (a restart, a crash, an out-of-memory kill), no
one ever settles: the row stays ``in_progress`` for ever, the quota counter
keeps the worst-case amount it reserved until its window rolls over, and every
report carries a "still in flight" note that stopped being true days ago.

:func:`sweep_abandoned` finds such rows once they are older than
:data:`ABANDONED_AFTER_SECONDS` and finalises each the way a client that hung up
is finalised: status ``client_disconnected``, the cost **estimated** from the
prompt by the same path every estimated row uses (our own prices, no usage
frame, ``usage_source = estimated``), and ``error_code = "abandoned"`` so a
report can tell the two apart. The reservation is then settled against that
estimate, which returns the difference to the counter.

Why ``client_disconnected`` and not a new status: the status set is part of
what consoles and Cerea parse, a new value reaches every one of them at once,
and from the ledger's point of view this *is* a request that ended without a
final usage report. ``error_code`` carries the distinction at no such cost.

Why one hour: the shared upstream client has no read timeout (a stream idles
between tokens, ADR 0013), so no request is *bounded*; the health view has
always treated half an hour as "does not take that long". An hour is twice
that. A request that really does run longer would be finalised early and later
settle on top of the sweep: the cost is a one-off counter error that the next
reconcile repairs, against leaving every crashed request's reservation in
place until its window rolls.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import joinedload, selectinload

from gateway.accounting import RequestAccounting, RequestContext
from gateway.accounting.tokens import TokenEstimator
from gateway.config import Settings
from gateway.fx import FXService
from gateway.identity_events import record_event
from gateway.models import (
    IdentityEventAction,
    IdentityEventActor,
    ModelDef,
    UsageRecord,
    UsageStatus,
)
from gateway.quota.engine import QuotaEngine
from gateway.types import utcnow

logger = logging.getLogger(__name__)

#: A row still ``in_progress`` after this long is abandoned.
ABANDONED_AFTER_SECONDS = 60 * 60

#: Rows handled per pass. A backlog (the first pass after an outage) drains
#: over a few passes instead of holding one transaction open.
_BATCH = 500

ABANDONED_CODE = "abandoned"


async def sweep_abandoned(
    engine: QuotaEngine,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    fx: FXService | None,
    estimator: TokenEstimator,
    now: datetime | None = None,
    older_than_seconds: int = ABANDONED_AFTER_SECONDS,
) -> tuple[int, int]:
    """One pass. Returns (rows finalised, windows whose counter was corrected)."""
    moment = now or utcnow()
    cutoff = datetime.fromtimestamp(moment.timestamp() - older_than_seconds, tz=UTC)
    swept = 0
    released = 0
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(UsageRecord)
                    .where(
                        UsageRecord.status == UsageStatus.IN_PROGRESS,
                        UsageRecord.created_at < cutoff,
                    )
                    .order_by(UsageRecord.created_at)
                    .limit(_BATCH)
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            try:
                touched = await _finalise_one(
                    engine,
                    session,
                    session_factory,
                    row,
                    settings=settings,
                    fx=fx,
                    estimator=estimator,
                    now=moment,
                )
            except Exception:
                logger.exception("could not sweep abandoned usage row %s", row.id)
                continue
            if touched is None:
                continue  # settled for real between the read and the claim
            swept += 1
            released += touched
            logger.warning(
                "abandoned request %s (user %s, model %s, started %s): finalised as estimated "
                "and %d counter window(s) corrected",
                row.request_id,
                row.user_id,
                row.model_name,
                row.created_at,
                touched,
            )
        if swept:
            await record_event(
                session,
                actor_type=IdentityEventActor.SYSTEM,
                actor_label="quota sweep",
                action=IdentityEventAction.QUOTA_SWEEP_ABANDONED,
                detail={"rows": swept, "released": released},
            )
            await session.commit()
    return swept, released


async def _finalise_one(
    engine: QuotaEngine,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    row: UsageRecord,
    *,
    settings: Settings,
    fx: FXService | None,
    estimator: TokenEstimator,
    now: datetime,
) -> int | None:
    """Finalise one row and settle its reservation; None if someone else got there first."""
    # Claim before doing anything else: a request that settled in the meantime
    # has already taken its reservation back, and doing it twice would take it
    # from somebody else's consumption.
    async with session_factory() as claim:
        result = await claim.execute(
            update(UsageRecord)
            .where(UsageRecord.id == row.id, UsageRecord.status == UsageStatus.IN_PROGRESS)
            .values(status=UsageStatus.CLIENT_DISCONNECTED, error_code=ABANDONED_CODE)
        )
        await claim.commit()
    if result.rowcount != 1:  # type: ignore[attr-defined]
        return None

    model: ModelDef | None = None
    if row.model_id is not None:
        model = (
            await session.execute(
                select(ModelDef)
                .where(ModelDef.id == row.model_id)
                .options(selectinload(ModelDef.prices), joinedload(ModelDef.provider))
            )
        ).scalar_one_or_none()
    provider = model.provider if model is not None else None
    accounting = RequestAccounting(
        context=RequestContext(
            request_id=row.request_id,
            model_name=row.model_name,
            currency=row.currency,
            streamed=row.streamed,
            user_id=row.user_id,
            group_id=row.group_id,
            api_key_id=row.api_key_id,
            model_id=row.model_id,
            provider_id=row.provider_id,
            requested_model=row.requested_model,
            route_attempt=row.route_attempt,
            estimated_prompt_tokens=row.estimated_prompt_tokens or 0,
            surface=row.api_surface,
            plugin=provider.plugin if provider is not None else None,
            billing_mode=provider.billing_mode.value if provider is not None else "own_prices",
            byok=row.byok,
            tag=row.tag,
            provider_name=provider.name if provider is not None else "",
        ),
        session_factory=session_factory,
        settings=settings,
        estimator=estimator,
        model=model,
        fx=fx,
        started_at=row.created_at,
    )
    accounting.record_id = row.id
    actuals = await accounting.finalise(
        status=UsageStatus.CLIENT_DISCONNECTED,
        error_code=ABANDONED_CODE,
        error_message=(
            "No final usage report arrived and the request was closed by the clean-up "
            "of stale requests; its cost is estimated from the prompt alone."
        ),
    )
    return await engine.settle_swept(session, row, actuals, now=now.timestamp())


__all__ = ["ABANDONED_AFTER_SECONDS", "ABANDONED_CODE", "sweep_abandoned"]
