"""A reset is honoured by the live counter, not only by the ledger.

Owner's production figures (2026-12-14): after a reset the health view showed a
counter of EUR 9.251 against a ledger of EUR 2.694 for a global each-user cost rule
over a month: the counter behaved as if the reset had never applied.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Any

import httpx
import pytest
import pytest_asyncio
from conftest import Seeded
from gateway.models import LimitMetric, QuotaReset, UsageRecord, UsageStatus, User
from gateway.periods import PeriodKind
from gateway.quota import (
    DatabaseCounterStore,
    InMemoryCounterStore,
    QuotaAmounts,
    QuotaEngine,
    QuotaSubject,
    ValkeyCounterStore,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_quota_engine import engine_for
from test_quota_per_user import add_user_rule, make_user

VALKEY = os.environ.get("TEST_VALKEY_URL")


@pytest_asyncio.fixture(params=["memory", "valkey"])
async def new_cache(request: pytest.FixtureRequest) -> AsyncIterator[Callable[[], Any]]:
    """Counter stores of one kind: the in-memory reference, and a real Valkey if given.

    Valkey needs ``TEST_VALKEY_URL`` (see test_quota_valkey_replace.py); each call
    returns a fresh, empty store, as a restart onto a flushed cache would.
    """
    if request.param == "memory":
        yield InMemoryCounterStore
        return
    if not VALKEY:
        pytest.skip("TEST_VALKEY_URL is not set")
    import redis.asyncio as redis_asyncio

    client = redis_asyncio.from_url(VALKEY, decode_responses=True)
    namespaces: list[str] = []

    async def clear_lock() -> None:
        # The election key is not namespaced: a lock left by another test would
        # make this one's rebuild look like another worker's.
        await client.delete("q:rebuild-lock")

    def make() -> ValkeyCounterStore:
        namespaces.append(f"qt{uuid.uuid4().hex[:8]}")
        return ValkeyCounterStore(client, namespace=namespaces[-1])

    await clear_lock()
    yield make
    await clear_lock()
    for namespace in namespaces:
        async for key in client.scan_iter(f"{namespace}:*"):
            await client.delete(key)
    await client.aclose()


NOW = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)


async def request(
    quota: QuotaEngine,
    session: AsyncSession,
    user: User,
    cost: str,
    at: datetime,
    *,
    estimate: str | None = None,
) -> None:
    """One admitted request: reserve, write the ledger row, settle."""
    subject = QuotaSubject(user.id, None)
    reservation = await quota.check_and_reserve(
        session, subject, QuotaAmounts(cost=Decimal(estimate or cost)), now=at.timestamp()
    )
    session.add(
        UsageRecord(
            request_id=f"r-{at.timestamp()}-{cost}",
            status=UsageStatus.COMPLETED,
            user_id=user.id,
            model_name="m",
            currency="EUR",
            total_tokens=10,
            cost=Decimal(cost),
            created_at=at,
        )
    )
    await session.commit()
    await quota.settle(reservation, QuotaAmounts(cost=Decimal(cost)), now=at.timestamp())


@pytest.mark.parametrize("whole_rule", [False, True])
async def test_counter_matches_ledger_after_a_reset(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    whole_rule: bool,
    new_cache: Callable[[], Any],
) -> None:
    user = await make_user(session)
    other = await make_user(session)
    rule = await add_user_rule(
        session, metric=LimitMetric.COST, limit="50", window_seconds=None, period=PeriodKind.MONTH
    )
    quota = engine_for(new_cache(), fallback=DatabaseCounterStore(session_factory))

    for hours_ago, cost in ((30, "3"), (20, "2.5")):
        await request(quota, session, user, cost, NOW - timedelta(hours=hours_ago))
    await request(quota, session, other, "4", NOW - timedelta(hours=10))

    session.add(
        QuotaReset(
            rule_id=rule.id,
            user_id=None if whole_rule else user.id,
            effective_at=NOW - timedelta(hours=5),
        )
    )
    await session.commit()

    # Spend after the reset: one estimated high and settled lower, as a stream is.
    await request(quota, session, user, "1.25", NOW - timedelta(hours=3), estimate="2")
    await request(quota, session, user, "0.75", NOW - timedelta(hours=1))

    health = await quota.health(session, now=NOW.timestamp())
    rows = {w.member_id: w for w in health.windows if w.rule.id == rule.id}
    assert rows[user.id].ledger == Decimal("2.0")
    assert rows[user.id].counter == Decimal("2.0")
    # The other user: untouched by a per-user reset, zeroed by a whole-rule one.
    assert rows[other.id].counter == rows[other.id].ledger


@pytest.mark.parametrize("whole_rule", [False, True])
async def test_rebuild_and_reconcile_keep_the_reset(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    whole_rule: bool,
    new_cache: Callable[[], Any],
) -> None:
    user = await make_user(session)
    rule = await add_user_rule(
        session, metric=LimitMetric.COST, limit="50", window_seconds=None, period=PeriodKind.MONTH
    )
    cache = new_cache()
    quota = engine_for(cache, fallback=DatabaseCounterStore(session_factory))
    await request(quota, session, user, "6", NOW - timedelta(hours=30))
    session.add(
        QuotaReset(
            rule_id=rule.id,
            user_id=None if whole_rule else user.id,
            effective_at=NOW - timedelta(hours=5),
        )
    )
    await session.commit()
    await request(quota, session, user, "1", NOW - timedelta(hours=3))

    async def counter() -> Decimal | None:
        health = await quota.health(session, now=NOW.timestamp())
        (row,) = [w for w in health.windows if w.member_id == user.id]
        assert row.ledger == Decimal(1)
        return row.counter

    assert await counter() == Decimal(1)
    # A restart: a cold cache is rebuilt from the ledger, since the watermark.
    quota = engine_for(new_cache(), fallback=DatabaseCounterStore(session_factory))
    await quota.rebuild_if_cache_is_cold(session, now=NOW.timestamp())
    assert await counter() == Decimal(1)
    await quota.reconcile(session, now=NOW.timestamp())
    assert await counter() == Decimal(1)
    await request(quota, session, user, "0.5", NOW)
    health = await quota.health(session, now=NOW.timestamp())
    (row,) = [w for w in health.windows if w.member_id == user.id]
    assert (row.counter, row.ledger) == (Decimal("1.5"), Decimal("1.5"))


class TestThroughTheApi:
    """The same property over HTTP: real admission, streaming settle, reset route, health route."""

    @pytest.mark.parametrize("whole_rule", [False, True])
    async def test_a_reset_made_through_the_api_zeroes_the_live_counter(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: Any,
        session_factory: async_sessionmaker[AsyncSession],
        whole_rule: bool,
    ) -> None:
        import asyncio

        from helpers import chunk, completion_body, sse, usage_only_frame
        from test_admin import as_user, make_admin
        from test_chat_completions import basic_request

        async with session_factory() as db:
            rule = await add_user_rule(
                db,
                metric=LimitMetric.TOKENS,
                limit="1000000",
                window_seconds=None,
                period=PeriodKind.MONTH,
                name="Everyone's monthly cap",
            )

        async def call(*, stream: bool) -> None:
            if stream:
                fake_upstream.set_stream(
                    [sse(chunk("a b c")), sse(usage_only_frame(10, 3)), sse("[DONE]")]
                )
            else:
                fake_upstream.set_json(completion_body())
            response = await client.post(
                "/v1/chat/completions",
                json=basic_request(stream=stream),
                headers=seeded.auth,
            )
            assert response.status_code == 200, response.text
            await response.aread()

        for stream in (False, True, False):
            await call(stream=stream)
        await asyncio.sleep(1.1)

        as_user(app, await make_admin(session_factory, seeded))
        body = {"reason": "test"} | ({} if whole_rule else {"user_id": str(seeded.user.id)})
        reset = await client.post(f"/api/admin/limits/{rule.id}/reset", json=body)
        assert reset.status_code in (200, 201), reset.text
        await asyncio.sleep(1.1)

        for stream in (True, False, True):
            await call(stream=stream)

        async def window() -> dict[str, Any]:
            health = (await client.get("/api/admin/quota/health")).json()
            (row,) = [
                w
                for w in health["windows"]
                if w["rule_id"] == str(rule.id) and w["member_id"] == str(seeded.user.id)
            ]
            return row

        row = await window()
        assert row["ledger_total"] != "0"
        assert row["counter_value"] == row["ledger_total"], row
        assert row["difference"] == "0"

        # A repair sticks: more traffic after a reconcile does not bring the drift back.
        assert (await client.post("/api/admin/quota/reconcile")).status_code == 200
        for stream in (False, True):
            await call(stream=stream)
        row = await window()
        assert row["counter_value"] == row["ledger_total"], row


async def test_an_in_flight_reservation_is_counter_but_not_ledger(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    new_cache: Callable[[], Any],
) -> None:
    """Why health can show a large "difference" that is not drift, and goes away.

    Admission reserves the worst case (prompt plus the requested ``max_tokens`` at
    the model's price) and the ledger row stays ``in_progress``, which the ledger
    total leaves out, until the response ends. A long agent stream on an expensive
    model therefore holds several euros in the counter and nothing in the ledger,
    and ``stale_in_progress`` stays 0 because the row is minutes old, not 30. The
    owner's EUR 6.556 difference (2026-12-14) has exactly this shape.
    """
    user = await make_user(session)
    rule = await add_user_rule(
        session, metric=LimitMetric.COST, limit="50", window_seconds=None, period=PeriodKind.MONTH
    )
    quota = engine_for(new_cache(), fallback=DatabaseCounterStore(session_factory))
    await request(quota, session, user, "2.694", NOW - timedelta(hours=1))

    # The stream is still running: reserved (EUR 6.556 worst case), not yet settled.
    reservation = await quota.check_and_reserve(
        session,
        QuotaSubject(user.id, None),
        QuotaAmounts(cost=Decimal("6.556")),
        now=NOW.timestamp(),
    )

    async def window() -> tuple[Decimal | None, Decimal]:
        health = await quota.health(session, now=NOW.timestamp())
        (row,) = [w for w in health.windows if w.rule.id == rule.id and w.member_id == user.id]
        return row.counter, row.ledger

    assert await window() == (Decimal("9.250"), Decimal("2.694"))
    await quota.settle(reservation, QuotaAmounts(cost=Decimal("0.4")), now=NOW.timestamp())
    session.add(
        UsageRecord(
            request_id="finished",
            status=UsageStatus.COMPLETED,
            user_id=user.id,
            model_name="m",
            currency="EUR",
            total_tokens=10,
            cost=Decimal("0.4"),
            created_at=NOW,
        )
    )
    await session.commit()
    assert await window() == (Decimal("3.094"), Decimal("3.094"))


class TestAutoReconcile:
    """The unattended reconcile: large drift with nothing in flight, nothing else."""

    async def _setup(
        self,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        new_cache: Callable[[], Any],
    ) -> tuple[QuotaEngine, User, Any, Any]:
        user = await make_user(session)
        rule = await add_user_rule(
            session,
            metric=LimitMetric.COST,
            limit="100",
            window_seconds=None,
            period=PeriodKind.MONTH,
        )
        cache = new_cache()
        quota = engine_for(cache, fallback=DatabaseCounterStore(session_factory))
        await request(quota, session, user, "3", NOW - timedelta(hours=1))
        return quota, user, rule, cache

    async def _drift(self, quota: QuotaEngine, session: AsyncSession, user: User, by: str) -> None:
        # A lost settle: a reservation that never came back.
        reservation = await quota.check_and_reserve(
            session,
            QuotaSubject(user.id, None),
            QuotaAmounts(cost=Decimal(by)),
            now=NOW.timestamp(),
        )
        assert not reservation.is_empty

    async def _counter(
        self, quota: QuotaEngine, session: AsyncSession, user: User
    ) -> Decimal | None:
        health = await quota.health(session, now=NOW.timestamp())
        (row,) = [w for w in health.windows if w.member_id == user.id]
        return row.counter

    async def test_large_drift_with_nothing_in_flight_is_corrected(
        self,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        new_cache: Callable[[], Any],
    ) -> None:
        quota, user, _rule, _ = await self._setup(session, session_factory, new_cache)
        await self._drift(quota, session, user, "6.5")
        assert await self._counter(quota, session, user) == Decimal("9.5")

        checked, done = await quota.auto_reconcile(session, now=NOW.timestamp())

        assert checked == 1 and [(d.before, d.after) for d in done] == [
            (Decimal("9.5"), Decimal(3))
        ]
        assert await self._counter(quota, session, user) == Decimal(3)

    async def test_a_reset_is_honoured_by_the_correction(
        self,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        new_cache: Callable[[], Any],
    ) -> None:
        quota, user, rule, _ = await self._setup(session, session_factory, new_cache)
        session.add(
            QuotaReset(rule_id=rule.id, user_id=user.id, effective_at=NOW - timedelta(minutes=30))
        )
        await session.commit()
        await self._drift(quota, session, user, "6.5")

        await quota.auto_reconcile(session, now=NOW.timestamp())

        assert await self._counter(quota, session, user) == Decimal(0)

    async def test_drift_below_the_threshold_is_left_alone(
        self,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        new_cache: Callable[[], Any],
    ) -> None:
        quota, user, _, _ = await self._setup(session, session_factory, new_cache)
        await self._drift(quota, session, user, "0.4")

        checked, done = await quota.auto_reconcile(session, now=NOW.timestamp())

        assert checked == 1 and done == []
        assert await self._counter(quota, session, user) == Decimal("3.4")

    async def test_a_window_with_a_request_in_flight_is_skipped(
        self,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        new_cache: Callable[[], Any],
    ) -> None:
        quota, user, _, _ = await self._setup(session, session_factory, new_cache)
        await self._drift(quota, session, user, "6.5")
        session.add(
            UsageRecord(
                request_id="flying",
                status=UsageStatus.IN_PROGRESS,
                user_id=user.id,
                model_name="m",
                currency="EUR",
                created_at=NOW - timedelta(seconds=5),
            )
        )
        await session.commit()

        _, done = await quota.auto_reconcile(session, now=NOW.timestamp())

        assert done == []
        assert await self._counter(quota, session, user) == Decimal("9.5")

    async def test_the_run_is_audited_with_counts_only(
        self,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        new_cache: Callable[[], Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from gateway.models import IdentityEvent, IdentityEventAction
        from gateway.quota.auto_reconcile import run_auto_reconcile
        from sqlalchemy import select

        quota, user, _, _ = await self._setup(session, session_factory, new_cache)
        await self._drift(quota, session, user, "6.5")

        # The pass reads the real clock. The fixtures live in the month of NOW, so
        # without this the window it looks at is empty from the next month on.
        monkeypatch.setattr(
            quota, "auto_reconcile", partial(quota.auto_reconcile, now=NOW.timestamp())
        )

        checked, corrected = await run_auto_reconcile(quota, session_factory)

        assert (checked, corrected) == (1, 1)
        events = (
            (
                await session.execute(
                    select(IdentityEvent).where(
                        IdentityEvent.action == IdentityEventAction.QUOTA_RECONCILE_AUTO
                    )
                )
            )
            .scalars()
            .all()
        )
        assert [e.detail for e in events] == [{"windows": 1, "corrected": 1}]
