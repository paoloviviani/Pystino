"""The timer behind :meth:`QuotaEngine.auto_reconcile`.

A `loops.PeriodicService`: started in the lifespan, stopped between passes.
The first pass comes one interval after start, so a restart never runs one at
once and the schedule survives restarts by simply starting over.

Two mechanisms, with different jobs. The advisory lock only keeps two workers'
ticks from overlapping; it does not make the reconcile once-per-window, because
the worker that lost a tick still runs its own on a later one. That election is
`claim_once` (`quota/engine.py`), inside `auto_reconcile`, and it stays the
once-per-window guarantee.

The loop also carries the sweep of stale ``in_progress`` rows
(:mod:`gateway.quota.sweep`), which is the same housekeeping from the other
side: it runs every :data:`SWEEP_INTERVAL_SECONDS`, and **before** each
reconcile, because a reconcile refuses to touch a window that still has a row
in flight and a swept row no longer does.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.loops import PeriodicService
from gateway.models import IdentityEventAction, IdentityEventActor
from gateway.quota.engine import QuotaEngine

logger = logging.getLogger(__name__)

#: Every four hours. Fixed on purpose: there is no setting for it.
AUTO_RECONCILE_INTERVAL_SECONDS = 4 * 3600.0

#: How often stale rows are swept. Cheap (one indexed read when there is
#: nothing to do), so more often than the reconcile.
SWEEP_INTERVAL_SECONDS = 15 * 60.0


async def run_auto_reconcile(
    engine: QuotaEngine, session_factory: async_sessionmaker[AsyncSession]
) -> tuple[int, int]:
    """One pass: correct what is safe to, audit it. Returns (checked, corrected)."""
    from gateway.identity_events import record_event

    async with session_factory() as session:
        checked, done = await engine.auto_reconcile(session)
        if not done:
            return checked, 0
        for entry in done:
            logger.warning(
                "auto reconcile corrected rule %s window %s member %s: counter %s -> %s",
                entry.rule.id,
                entry.window_id,
                entry.member_id,
                entry.before,
                entry.after,
            )
        await record_event(
            session,
            actor_type=IdentityEventActor.SYSTEM,
            actor_label="quota auto reconcile",
            action=IdentityEventAction.QUOTA_RECONCILE_AUTO,
            detail={"windows": checked, "corrected": len(done)},
        )
        await session.commit()
        return checked, len(done)


class AutoReconcileLoop(PeriodicService):
    """One tick per sweep interval; the reconcile runs on the ticks that fall at
    least one reconcile interval after the last one.

    The tick writes the ledger and the counters (the sweep settles abandoned
    rows, the reconcile corrects drift), so two workers never run it
    concurrently (advisory lock, `exclusive_pass`). Each worker keeps its own
    reconcile clock and advances it whether or not it won the lock; the lock
    does not stop the loser reconciling on a later tick, and `claim_once`, not
    this lock, is what keeps a window from being reconciled twice."""

    def __init__(
        self,
        engine: QuotaEngine,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        interval: float = AUTO_RECONCILE_INTERVAL_SECONDS,
        sweep: Callable[[], Awaitable[object]] | None = None,
        sweep_interval: float = SWEEP_INTERVAL_SECONDS,
    ) -> None:
        self._sweep_interval = min(sweep_interval, interval)
        super().__init__(
            "quota-auto-reconcile",
            self._sweep_interval,
            failure_message="quota maintenance tick failed",
        )
        self._engine = engine
        self._session_factory = session_factory
        self._reconcile_interval = interval
        self._sweep = sweep
        self._last_reconcile = time.monotonic()

    def start(self) -> None:
        # The reconcile clock starts with the loop, not with the object.
        self._last_reconcile = time.monotonic()
        super().start()

    async def run_pass(self) -> None:
        # Half a tick of slack, so timer jitter does not push the reconcile
        # to the tick after the one it belongs to.
        due = time.monotonic() - self._last_reconcile >= (
            self._reconcile_interval - self._sweep_interval / 2
        )
        if due:
            self._last_reconcile = time.monotonic()
        # The lock is taken here, not by the base loop, so that the clock above
        # advances on a worker that lost it too.
        async with self.exclusive_pass(self._session_factory) as granted:
            if not granted:
                return
            # The two jobs are independent (a failing sweep must not skip the
            # reconcile), but a failure of either must reach the base loop, which
            # counts it in `consecutive_failures` and logs it with the traceback:
            # swallowing it here left that counter at zero however long the
            # maintenance had been broken. So each is attempted, and the first
            # failure is re-raised at the end. If both fail, the first is logged
            # here (the base only sees one exception) and the second is raised.
            failures: list[Exception] = []
            if self._sweep is not None:
                try:
                    await self._sweep()
                except Exception as exc:
                    failures.append(exc)
            if due:
                try:
                    await run_auto_reconcile(self._engine, self._session_factory)
                except Exception as exc:
                    failures.append(exc)
            if len(failures) == 2:
                logger.error(
                    "quota sweep of stale requests failed",
                    exc_info=(type(failures[0]), failures[0], failures[0].__traceback__),
                )
            if failures:
                raise failures[-1]
