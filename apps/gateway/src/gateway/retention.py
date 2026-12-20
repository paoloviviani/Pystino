"""Retention for the reply text kept on usage rows.

`usage_records.assistant_text` exists for one reason: a mobile client suspended
mid-stream can come back and recover the answer it was reading (ADR 0007). That
is a need measured in minutes, but the column has no conversation key and no
expiry, so every reply a deployment ever served stayed in the ledger — text that
may carry personal data, in a table whose rows are otherwise kept for the money.

The sweep clears the text and nothing else. The row, its tokens, its cost and
its timestamps stay: the ledger is the audit trail, the transcript is a
convenience. "Older than the window" is measured from `finalised_at`, or from
`updated_at` for a row that never finalised (a gateway that died mid-stream),
which the streaming flush keeps current — so a stream still being written is
never touched.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.config import Settings
from gateway.loops import PeriodicService
from gateway.models import UsageRecord
from gateway.types import utcnow

logger = logging.getLogger(__name__)

#: Rows cleared per statement, so a first run over a large ledger is a series of
#: short transactions rather than one that holds every row lock at once.
_BATCH = 1000


async def sweep_assistant_text(
    session_factory: async_sessionmaker[AsyncSession], retention: timedelta
) -> int:
    """Clear `assistant_text` older than `retention`. Returns how many rows.

    Idempotent and safe to run from several workers at once: a row another
    worker already cleared no longer matches. `updated_at` is set to itself so
    that clearing a transcript does not look like the row having changed.
    """
    cutoff = utcnow() - retention
    age = func.coalesce(UsageRecord.finalised_at, UsageRecord.updated_at)
    cleared = 0
    while True:
        async with session_factory() as session:
            ids = (
                (
                    await session.execute(
                        select(UsageRecord.id)
                        .where(UsageRecord.assistant_text.is_not(None), age < cutoff)
                        .limit(_BATCH)
                    )
                )
                .scalars()
                .all()
            )
            if not ids:
                return cleared
            await session.execute(
                update(UsageRecord)
                .where(UsageRecord.id.in_(ids))
                .values(assistant_text=None, updated_at=UsageRecord.updated_at)
            )
            await session.commit()
        cleared += len(ids)


class TranscriptRetentionLoop(PeriodicService):
    """Runs the sweep periodically; started in the lifespan, stopped at shutdown.
    Never two workers at once (advisory lock): the sweep is idempotent, but two
    workers batching over the same rows at the same moment contend for the same
    row locks. The lock does not stop the other worker sweeping on its next
    tick; that sweep finds little left."""

    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], settings: Settings
    ) -> None:
        super().__init__(
            "transcript-retention",
            settings.transcript_sweep_seconds,
            first_pass_first=True,
            exclusive=session_factory,
            failure_message="transcript retention sweep failed",
        )
        self._session_factory = session_factory
        self._retention = timedelta(hours=settings.transcript_retention_hours)

    async def run_pass(self) -> None:
        cleared = await sweep_assistant_text(self._session_factory, self._retention)
        if cleared:
            logger.info("cleared reply text from %d usage rows past retention", cleared)
