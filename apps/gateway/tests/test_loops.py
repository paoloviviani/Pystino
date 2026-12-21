"""`loops.PeriodicService` and the cross-worker advisory lock.

The base is the one loop every background service of the gateway runs on, so
its contract is pinned here once: it starts, runs passes on its interval,
survives a pass that raises, stops between passes (never inside one), and only
cancels a pass that overruns the grace period.

The lock's real property -- two workers, one runs -- needs PostgreSQL, since
SQLite has no advisory locks; that test is gated on ``TEST_POSTGRES_URL`` like
`test_erasure_skip_locked_live.py`. On SQLite the lock is granted to everyone,
which the first test below pins so single-process tests keep working.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import Callable

import pytest
from gateway.config import Settings
from gateway.db import create_engine, create_session_factory
from gateway.loops import PeriodicService, advisory_lock, lock_key
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

TEST_POSTGRES_URL = os.environ.get("TEST_POSTGRES_URL")


class Counting(PeriodicService):
    def __init__(self, interval: float = 0.02, **kwargs: object) -> None:
        super().__init__("test-counting", interval, **kwargs)  # type: ignore[arg-type]
        self.passes = 0
        self.fail_first = 0
        self.entered = asyncio.Event()
        self.release: asyncio.Event | None = None
        self.finished = 0

    async def run_pass(self) -> None:
        self.passes += 1
        self.entered.set()
        if self.release is not None:
            await self.release.wait()
        if self.passes <= self.fail_first:
            raise RuntimeError("boom")
        self.finished += 1


async def _until(predicate: Callable[[], bool], limit: float = 3.0) -> None:
    async with asyncio.timeout(limit):
        while not predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.005)


async def test_a_first_pass_first_service_runs_at_once_then_on_its_interval() -> None:
    service = Counting(interval=0.02, first_pass_first=True)
    service.start()
    try:
        await _until(lambda: service.passes >= 3)
    finally:
        await service.stop()


async def test_a_sleep_first_service_waits_one_interval_before_its_first_pass() -> None:
    service = Counting(interval=0.3)
    service.start()
    await asyncio.sleep(0.1)
    assert service.passes == 0
    await _until(lambda: service.passes == 1)
    await service.stop()


async def test_stop_is_prompt_while_the_loop_is_sleeping_and_start_is_idempotent() -> None:
    service = Counting(interval=60.0)
    service.start()
    task = service._task
    service.start()
    assert service._task is task
    async with asyncio.timeout(1.0):
        await service.stop()
    assert task is not None and task.done()
    await service.stop()  # stopping twice is harmless


async def test_a_failing_pass_is_logged_and_the_loop_survives(
    caplog: pytest.LogCaptureFixture,
) -> None:
    service = Counting(interval=0.01, first_pass_first=True, failure_message="my pass failed")
    service.fail_first = 2
    service.start()
    try:
        await _until(lambda: service.finished >= 2)
    finally:
        await service.stop()
    assert service.passes >= 4
    assert sum("my pass failed" in r.getMessage() for r in caplog.records) == 2


async def test_a_failure_is_counted_in_a_row_and_logged_at_the_service_level(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    service = Counting(interval=0.01, first_pass_first=True, failure_message="my pass failed")
    service.fail_first = 2
    service.start()
    try:
        await _until(lambda: service.finished >= 1)
    finally:
        await service.stop()
    # Reset by the pass that succeeded; the log lines carried the running count.
    assert service.consecutive_failures == 0
    failures = [r for r in caplog.records if "my pass failed" in r.getMessage()]
    assert [r.levelno for r in failures] == [logging.ERROR, logging.ERROR]
    assert "consecutive failures: 1" in failures[0].getMessage()
    assert "consecutive failures: 2" in failures[1].getMessage()
    assert failures[0].exc_info is not None, "the traceback is kept"


async def test_a_poller_can_log_its_failures_as_warnings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    service = Counting(
        interval=0.01,
        first_pass_first=True,
        failure_message="poll failed",
        failure_level=logging.WARNING,
    )
    service.fail_first = 1
    service.start()
    try:
        await _until(lambda: service.finished >= 1)
    finally:
        await service.stop()
    [record] = [r for r in caplog.records if "poll failed" in r.getMessage()]
    assert record.levelno == logging.WARNING


async def test_each_sleep_is_the_interval_times_the_jitter_factor() -> None:
    asked: list[tuple[float, float]] = []

    def jitter(low: float, high: float) -> float:
        asked.append((low, high))
        return 1.1

    service = Counting(interval=1.0, jitter=jitter)
    delays: list[float] = []

    async def fake_wait_for(awaitable: object, **kwargs: float) -> None:
        delays.append(kwargs["timeout"])
        awaitable.close()  # type: ignore[attr-defined]
        raise TimeoutError

    real = asyncio.wait_for
    asyncio.wait_for = fake_wait_for  # type: ignore[assignment]
    try:
        await service._sleep()
    finally:
        asyncio.wait_for = real
    assert asked == [(0.9, 1.1)]
    assert delays == [pytest.approx(1.1)]


async def test_the_default_jitter_stays_within_ten_percent() -> None:
    service = Counting(interval=100.0)
    factors = [service._interval * service._jitter(0.9, 1.1) / 100.0 for _ in range(200)]
    assert all(0.9 <= f <= 1.1 for f in factors)


async def test_stop_waits_for_a_running_pass_rather_than_cancelling_it() -> None:
    service = Counting(interval=0.01, first_pass_first=True)
    service.release = asyncio.Event()
    service.start()
    await asyncio.wait_for(service.entered.wait(), 2)
    stopper = asyncio.create_task(service.stop())
    await asyncio.sleep(0.1)
    assert not stopper.done(), "stop returned while a pass was still running"
    service.release.set()
    await asyncio.wait_for(stopper, 2)
    assert service.finished == 1, "the running pass was let finish"
    assert service.passes == 1, "no further pass began after the stop"


async def test_a_pass_that_overruns_the_grace_period_is_cancelled() -> None:
    service = Counting(interval=0.01, first_pass_first=True, stop_grace=0.1)
    service.release = asyncio.Event()  # never set: the pass hangs
    service.start()
    await asyncio.wait_for(service.entered.wait(), 2)
    async with asyncio.timeout(2.0):
        await service.stop()
    assert service.finished == 0


async def test_the_lock_key_is_stable_distinct_and_a_signed_64_bit_integer() -> None:
    assert lock_key("a") == lock_key("a")
    assert lock_key("a") != lock_key("b")
    assert -(2**63) <= lock_key("directory-sync") < 2**63


async def test_without_postgres_the_lock_is_always_granted(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with (
        advisory_lock(session_factory, "x") as first,
        advisory_lock(session_factory, "x") as second,
    ):
        assert first and second


async def test_an_exclusive_service_still_runs_where_the_lock_is_granted(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    service = Counting(interval=0.01, first_pass_first=True, exclusive=session_factory)
    service.start()
    try:
        await _until(lambda: service.finished >= 2)
    finally:
        await service.stop()


# -- real PostgreSQL -----------------------------------------------------------

live = pytest.mark.skipif(
    not TEST_POSTGRES_URL,
    reason="set TEST_POSTGRES_URL (postgresql+asyncpg://...) to run this against a real Postgres",
)


@live
async def test_two_concurrent_callers_one_runs_and_the_lock_is_released_after() -> None:
    engine = create_engine(Settings(database_url=TEST_POSTGRES_URL))
    factory = create_session_factory(engine)
    name = f"test-{uuid.uuid4()}"
    try:
        async with advisory_lock(factory, name) as first:
            assert first
            async with advisory_lock(factory, name) as second:
                assert not second, "a second worker must not get the lock mid-pass"
            async with advisory_lock(factory, name + "-other") as other:
                assert other, "locks are per service"
        async with advisory_lock(factory, name) as again:
            assert again, "released at the end of the pass"
    finally:
        await engine.dispose()


@live
async def test_two_exclusive_services_never_run_a_pass_at_the_same_time() -> None:
    engine = create_engine(Settings(database_url=TEST_POSTGRES_URL))
    factory = create_session_factory(engine)
    running = 0
    overlaps = 0
    passes = 0

    class Worker(PeriodicService):
        async def run_pass(self) -> None:
            nonlocal running, overlaps, passes
            running += 1
            overlaps += running > 1
            passes += 1
            await asyncio.sleep(0.05)
            running -= 1

    name = f"test-{uuid.uuid4()}"
    workers = [Worker(name, 0.01, first_pass_first=True, exclusive=factory) for _ in range(2)]
    try:
        for worker in workers:
            worker.start()
        await _until(lambda: passes >= 4, limit=10)
    finally:
        for worker in workers:
            await worker.stop()
        await engine.dispose()
    assert overlaps == 0


async def test_a_sleep_that_fails_is_counted_and_the_loop_survives_and_stops(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A jitter source that raises once must not kill the task silently."""
    calls = 0

    def flaky(low: float, high: float) -> float:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("no entropy")
        return 1.0

    service = Counting(interval=0.01, jitter=flaky)
    service.start()
    try:
        await _until(lambda: service.passes >= 2)
    finally:
        async with asyncio.timeout(1.0):
            await service.stop()
    failures = [r for r in caplog.records if "sleep between passes failed" in r.getMessage()]
    assert len(failures) == 1 and failures[0].exc_info is not None
