"""The background loop every periodic service of the gateway is built on.

Before this module each service hand-wrote its own task, stop flag, loop and
error handling, and they had drifted: some stopped by cancelling a pass in
flight (the leak `stop_between_passes` documents), some had no stop flag at
all, and none could say "only one worker runs this pass". `PeriodicService` is
the one loop; a service supplies `run_pass` and its interval.

The gateway runs several uvicorn workers by default, so every loop runs once
per worker. A pass that only refreshes this worker's in-memory view wants
exactly that. A pass that writes or sends must not run twice at once: those
services pass ``exclusive=<session factory>`` and a Postgres advisory lock,
held for the pass on its own connection, lets one worker through
(`advisory_lock`).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
from collections.abc import AsyncIterator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = logging.getLogger(__name__)

#: How long a stop waits for a pass already running before cancelling it.
STOP_GRACE_SECONDS = 10.0


async def stop_between_passes(
    task: asyncio.Task[None], stopping: asyncio.Event, *, grace: float = STOP_GRACE_SECONDS
) -> None:
    """Ask a loop to stop after its current pass, and wait for it.

    A loop whose first pass starts the moment it is created is easily stopped
    while asyncpg is still connecting or mid-query. Cancelling it there strands
    that connection: the pool never gets it back, so the engine's dispose does
    not close it and its socket is reported unclosed at garbage collection.
    The loop checks `stopping` between passes; only a pass that overruns the
    grace period is cancelled.
    """
    stopping.set()
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=grace)
    except TimeoutError:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def lock_key(name: str) -> int:
    """A stable signed 64-bit advisory-lock key for a service name.

    Hashed rather than hand-numbered, so a new service cannot collide with an
    existing key by a typo, and stable across processes and releases (Python's
    `hash` is salted per process and would give each worker a different key).
    """
    digest = hashlib.blake2b(f"pystino:{name}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


@contextlib.asynccontextmanager
async def advisory_lock(
    session_factory: async_sessionmaker[AsyncSession], name: str
) -> AsyncIterator[bool]:
    """Try to take the named cross-worker lock; yields whether this caller holds it.

    A session-level ``pg_try_advisory_lock`` on a connection checked out for the
    whole block and released at its end, so the lock lives exactly as long as
    the pass. It never waits: a caller that does not get it skips its pass, and
    the next tick tries again. Session-level (not transaction-level) because a
    pass commits several times.

    If the database dies the lock dies with the connection; if the unlock itself
    fails the connection is invalidated rather than returned to the pool, since
    a pooled connection that kept the lock would block every worker for as long
    as the pool kept it.

    Only PostgreSQL has advisory locks. Elsewhere (the SQLite of single-process
    tests and development) there is no second worker to exclude, so the caller
    is always granted the lock.
    """
    bind = session_factory.kw.get("bind")
    if bind is None or bind.dialect.name != "postgresql":
        yield True
        return
    key = lock_key(name)
    async with bind.connect() as conn:
        # AUTOCOMMIT: no transaction left open on the connection for the pass.
        conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        got = bool(
            (await conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key})).scalar()
        )
        try:
            yield got
        finally:
            if got:
                try:
                    await conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
                except BaseException:
                    await conn.invalidate()
                    raise


class PeriodicService:
    """A loop that runs `run_pass` every `interval` seconds until stopped.

    * ``first_pass_first``: run a pass the moment the loop starts, then sleep
      (fx, retention, erasure); otherwise sleep first (the pollers and
      notifiers, whose state was just loaded at startup).
    * A pass that raises is logged and the loop carries on: these loops are
      conveniences or housekeeping, and a dead one fails silently.
    * `stop` lets a running pass finish (`stop_between_passes`); only one that
      overruns ``stop_grace`` is cancelled.
    * ``exclusive``: give a session factory and the pass runs only on the
      worker that wins the Postgres advisory lock named after the service; the
      others skip that tick. Leave it ``None`` for per-worker work. A service
      that needs the lock around only part of its tick calls `exclusive_pass`
      itself and leaves this ``None``.
    """

    def __init__(
        self,
        name: str,
        interval: float,
        *,
        first_pass_first: bool = False,
        exclusive: async_sessionmaker[AsyncSession] | None = None,
        failure_message: str | None = None,
        stop_grace: float = STOP_GRACE_SECONDS,
    ) -> None:
        self.name = name
        self._interval = interval
        self._first_pass_first = first_pass_first
        self._exclusive = exclusive
        self._failure_message = failure_message or f"{name} pass failed"
        self._stop_grace = stop_grace
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()

    async def run_pass(self) -> None:
        raise NotImplementedError

    def exclusive_pass(
        self, session_factory: async_sessionmaker[AsyncSession] | None = None
    ) -> contextlib.AbstractAsyncContextManager[bool]:
        """The cross-worker lock for this service, for a pass that needs it
        around only part of its work. Yields whether it was granted."""
        factory = session_factory or self._exclusive
        if factory is None:
            return _granted()
        return advisory_lock(factory, self.name)

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stopping.clear()
        self._task = asyncio.create_task(self._run(), name=f"periodic-{self.name}")

    async def stop(self) -> None:
        """Stop between passes; see `stop_between_passes`."""
        task, self._task = self._task, None
        if task is not None:
            await stop_between_passes(task, self._stopping, grace=self._stop_grace)

    async def _sleep(self) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stopping.wait(), timeout=self._interval)

    async def _run(self) -> None:
        if not self._first_pass_first:
            await self._sleep()
        while not self._stopping.is_set():
            try:
                if self._exclusive is None:
                    await self.run_pass()
                else:
                    async with self.exclusive_pass() as granted:
                        if granted:
                            await self.run_pass()
                        else:
                            logger.debug("%s: another worker holds the pass; skipping", self.name)
            except Exception:
                logger.exception(self._failure_message)
            await self._sleep()


@contextlib.asynccontextmanager
async def _granted() -> AsyncIterator[bool]:
    yield True
