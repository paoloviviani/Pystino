"""The timer behind :meth:`QuotaEngine.auto_reconcile`.

Same shape as the other background loops (``retention.TranscriptRetentionLoop``):
started in the lifespan, stopped between passes. The first pass comes one
interval after start, so a restart never runs one at once and the schedule
survives restarts by simply starting over.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.loops import stop_between_passes
from gateway.models import IdentityEventAction, IdentityEventActor
from gateway.quota.engine import QuotaEngine

logger = logging.getLogger(__name__)

#: Every four hours. Fixed on purpose: there is no setting for it.
AUTO_RECONCILE_INTERVAL_SECONDS = 4 * 3600.0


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


class AutoReconcileLoop:
    def __init__(
        self,
        engine: QuotaEngine,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        interval: float = AUTO_RECONCILE_INTERVAL_SECONDS,
    ) -> None:
        self._engine = engine
        self._session_factory = session_factory
        self._interval = interval
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()

    def start(self) -> None:
        self._stopping.clear()
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is None:
            return
        await stop_between_passes(self._task, self._stopping)
        self._task = None

    async def _run(self) -> None:
        while not self._stopping.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), timeout=self._interval)
            if self._stopping.is_set():
                return
            try:
                await run_auto_reconcile(self._engine, self._session_factory)
            except Exception:
                logger.exception("automatic quota reconcile failed")
