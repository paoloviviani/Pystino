"""What running requests hold in the quota counters, and the clean-up of the stuck ones.

Three owner-approved fixes of 2026-12-14 that share one idea: a request in
flight holds an amount in the counter that the ledger cannot see.

* it is **reserved**, and shown as such instead of as drift;
* a request whose process died holds it **for ever**, so the sweep closes the row
  and hands it back;
* what is held at admission is a **realistic** amount, not the worst case.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from conftest import Seeded
from gateway.models import (
    IdentityEvent,
    IdentityEventAction,
    LimitMetric,
    LimitRule,
    LimitScope,
    ModelPrice,
    UsageRecord,
    UsageSource,
    UsageStatus,
    User,
)
from gateway.periods import PeriodKind
from gateway.quota import (
    DatabaseCounterStore,
    InMemoryCounterStore,
    QuotaAmounts,
    QuotaEngine,
    QuotaSubject,
    QuotaTarget,
)
from gateway.quota.sweep import ABANDONED_AFTER_SECONDS, sweep_abandoned
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_quota_engine import engine_for
from test_quota_per_user import add_user_rule, make_user
from test_quota_provider import make_model, make_provider

NOW = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)


async def start_request(
    quota: QuotaEngine,
    session: AsyncSession,
    user: User,
    *,
    cost: str,
    tokens: str = "0",
    at: datetime = NOW,
    record: bool = True,
    model_id: uuid.UUID | None = None,
    group_id: uuid.UUID | None = None,
) -> tuple[Any, UsageRecord | None]:
    """Admission as the gateway does it: reserve, then open the ``in_progress`` row."""
    reservation = await quota.check_and_reserve(
        session,
        QuotaSubject(user.id, group_id),
        QuotaAmounts(cost=Decimal(cost), tokens=Decimal(tokens)),
        now=at.timestamp(),
    )
    if not record:
        return reservation, None
    held = reservation.estimate
    assert held is not None
    row = UsageRecord(
        request_id=f"r-{uuid.uuid4().hex[:8]}",
        status=UsageStatus.IN_PROGRESS,
        user_id=user.id,
        group_id=group_id,
        model_id=model_id,
        model_name="m",
        currency="EUR",
        created_at=at,
        reserved_tokens=int(held.tokens),
        reserved_cost=held.cost,
        reserved_own_searches=0,
        estimated_prompt_tokens=1_000_000,
    )
    session.add(row)
    await session.commit()
    return reservation, row


async def health_row(
    quota: QuotaEngine,
    session: AsyncSession,
    rule: LimitRule,
    user: User,
    at: datetime = NOW,
) -> Any:
    health = await quota.health(session, now=at.timestamp())
    (row,) = [w for w in health.windows if w.rule.id == rule.id and w.member_id == user.id]
    return row


class TestReservedIsNotDrift:
    async def _setup(
        self, session: AsyncSession, session_factory: async_sessionmaker[AsyncSession]
    ) -> tuple[QuotaEngine, User, LimitRule]:
        user = await make_user(session)
        rule = await add_user_rule(
            session,
            metric=LimitMetric.COST,
            limit="50",
            window_seconds=None,
            period=PeriodKind.MONTH,
        )
        return engine_for(fallback=DatabaseCounterStore(session_factory)), user, rule

    async def test_health_shows_the_reservation_and_no_drift(
        self, session: AsyncSession, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        quota, user, rule = await self._setup(session, session_factory)
        await start_request(quota, session, user, cost="6.556")

        row = await health_row(quota, session, rule, user)

        assert (row.counter, row.ledger) == (Decimal("6.556"), Decimal(0))
        assert row.reserved == Decimal("6.556")
        assert row.difference == Decimal(0)

    async def test_drift_counts_only_the_remainder(
        self, session: AsyncSession, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A real error is not hidden inside the reservation: it is what is left over."""
        quota, user, rule = await self._setup(session, session_factory)
        await start_request(quota, session, user, cost="6.556")
        # A lost settle somewhere else: the counter is EUR 2 above anything it should hold.
        spec_rule = (await quota.load_rules(session, QuotaSubject(user.id, None)))[0]
        query = quota.query_for(spec_rule, NOW.timestamp(), user.id)
        from gateway.quota import CounterDelta

        await quota._store.apply(
            [
                CounterDelta(
                    scope=query.scope,
                    metric=query.metric,
                    units=2_000_000_000,
                    period=query.period,
                    spec=query.spec,
                    reset_epoch=query.reset_epoch,
                )
            ],
            now=NOW.timestamp(),
        )

        row = await health_row(quota, session, rule, user)

        assert row.counter == Decimal("8.556")
        assert row.reserved == Decimal("6.556")
        assert row.difference == Decimal(2)

    async def test_a_settled_request_reserves_nothing(
        self, session: AsyncSession, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        quota, user, rule = await self._setup(session, session_factory)
        reservation, row = await start_request(quota, session, user, cost="6.556")
        assert row is not None
        row.status = UsageStatus.COMPLETED
        row.cost = Decimal("0.4")
        await session.commit()
        await quota.settle(reservation, QuotaAmounts(cost=Decimal("0.4")), now=NOW.timestamp())

        health_ = await health_row(quota, session, rule, user)

        assert health_.reserved == Decimal(0)
        assert health_.difference == Decimal(0)

    async def test_the_measurement_carries_it_for_the_pages(
        self, session: AsyncSession, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        quota, user, rule = await self._setup(session, session_factory)
        await start_request(quota, session, user, cost="6.556")
        other = await make_user(session)
        await start_request(quota, session, other, cost="1")

        measured = await quota.measure(
            [rule], now=NOW.timestamp(), subject=QuotaSubject(user.id, None)
        )

        assert measured[rule.id].value == Decimal("6.556")
        assert measured[rule.id].reserved == Decimal("6.556")  # the other user's is not mine

    async def test_a_reservation_the_row_never_recorded_is_unknown_not_guessed(
        self, session: AsyncSession, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A row from before the columns: it counts as one request and no money."""
        quota, user, rule = await self._setup(session, session_factory)
        await quota.check_and_reserve(
            session, QuotaSubject(user.id, None), QuotaAmounts(cost=Decimal(3)), now=NOW.timestamp()
        )
        session.add(
            UsageRecord(
                request_id="old",
                status=UsageStatus.IN_PROGRESS,
                user_id=user.id,
                model_name="m",
                currency="EUR",
                created_at=NOW,
            )
        )
        await session.commit()

        row = await health_row(quota, session, rule, user)

        assert row.reserved == Decimal(0)
        assert row.difference == Decimal(3)  # still visible, as before

    async def test_the_api_returns_reserved_beside_used(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        from test_admin import as_user, make_admin

        async with session_factory() as db:
            rule = await add_user_rule(
                db,
                metric=LimitMetric.COST,
                limit="50",
                window_seconds=None,
                period=PeriodKind.MONTH,
            )
            shared = LimitRule(
                name="everyone together",
                scope=LimitScope.GLOBAL,
                metric=LimitMetric.COST,
                period=PeriodKind.MONTH,
                limit_value=Decimal(100),
            )
            db.add(shared)
            await db.commit()
            quota = app.state.quota_engine
            await start_request(
                quota,
                db,
                seeded.user,
                cost="4",
                at=datetime.now(UTC) - timedelta(seconds=5),
            )
        as_user(app, await make_admin(session_factory, seeded))

        health = (await client.get("/api/admin/quota/health")).json()
        (window,) = [w for w in health["windows"] if w["rule_id"] == str(rule.id)]
        assert Decimal(window["reserved"]) == Decimal(4)
        assert Decimal(window["difference"]) == Decimal(0)

        limits = (await client.get("/api/admin/limits")).json()["items"]
        (listed,) = [r for r in limits if r["id"] == str(shared.id)]
        assert (Decimal(listed["current_value"]), Decimal(listed["reserved"])) == (
            Decimal(4),
            Decimal(4),
        )

        usage = (await client.get(f"/api/admin/quota-usage/{seeded.user.id}")).json()
        (entry,) = [e for e in usage["entries"] if e["rule_id"] == str(rule.id)]
        assert (Decimal(entry["current_value"]), Decimal(entry["reserved"])) == (
            Decimal(4),
            Decimal(4),
        )

        mine = (await client.get("/api/me/limits")).json()["items"]
        (own,) = [r for r in mine if r["id"] == str(rule.id)]
        assert Decimal(own["reserved"]) == Decimal(4)


# The price in force is looked up at the row's own start, so this class runs on the
# real clock: the seeded price took effect when the fixture ran.
T = datetime.now(UTC)


class TestSweep:
    async def _stuck(
        self,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
        *,
        age: timedelta = timedelta(hours=2),
    ) -> tuple[QuotaEngine, LimitRule, UsageRecord]:
        rule = await add_user_rule(
            session,
            metric=LimitMetric.COST,
            limit="50",
            window_seconds=None,
            period=PeriodKind.MONTH,
        )
        # The seeded price took effect a moment ago; the stuck row began before that.
        await session.execute(
            update(ModelPrice)
            .where(ModelPrice.model_id == seeded.model.id)
            .values(effective_from=T - timedelta(days=60))
        )
        await session.commit()
        quota = engine_for(
            InMemoryCounterStore(),
            fallback=DatabaseCounterStore(session_factory),
        )
        _, row = await start_request(
            quota,
            session,
            seeded.user,
            cost="5",
            at=T - age,
            model_id=seeded.model.id,
            group_id=seeded.group.id,
        )
        assert row is not None
        return quota, rule, row

    async def _sweep(
        self,
        quota: QuotaEngine,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Any,
    ) -> tuple[int, int]:
        from gateway.accounting.tokens import DEFAULT_ESTIMATOR

        return await sweep_abandoned(
            quota,
            session_factory,
            settings=settings,
            fx=None,
            estimator=DEFAULT_ESTIMATOR,
            now=T,
        )

    async def test_a_stuck_row_is_finalised_as_estimated_and_its_reservation_released(
        self,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
        settings: Any,
    ) -> None:
        quota, rule, row = await self._stuck(session, session_factory, seeded)
        assert (await health_row(quota, session, rule, seeded.user, T)).counter == Decimal(5)

        swept, released = await self._sweep(quota, session_factory, settings)

        assert (swept, released) == (1, 1)
        await session.refresh(row)
        assert row.status is UsageStatus.CLIENT_DISCONNECTED
        assert row.error_code == "abandoned"
        assert row.usage_source is UsageSource.ESTIMATED
        # The estimate path: 1,000,000 prompt tokens at the seeded EUR 1 per million.
        assert row.prompt_tokens == 1_000_000
        assert row.cost == Decimal(1)
        assert row.finalised_at is not None
        # The counter held EUR 5 and now holds what the row is charged, no more.
        after = await health_row(quota, session, rule, seeded.user, T)
        assert after.counter == Decimal(1)
        assert after.ledger == Decimal(1)
        assert after.reserved == Decimal(0)
        assert after.difference == Decimal(0)

    async def test_the_sweep_is_audited_with_counts_only(
        self,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
        settings: Any,
    ) -> None:
        quota, _, _ = await self._stuck(session, session_factory, seeded)
        await self._sweep(quota, session_factory, settings)

        events = (
            (
                await session.execute(
                    select(IdentityEvent).where(
                        IdentityEvent.action == IdentityEventAction.QUOTA_SWEEP_ABANDONED
                    )
                )
            )
            .scalars()
            .all()
        )
        assert [e.detail for e in events] == [{"rows": 1, "released": 1}]

    async def test_a_row_younger_than_the_limit_is_left_running(
        self,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
        settings: Any,
    ) -> None:
        quota, rule, row = await self._stuck(
            session, session_factory, seeded, age=timedelta(seconds=ABANDONED_AFTER_SECONDS - 60)
        )

        assert await self._sweep(quota, session_factory, settings) == (0, 0)

        await session.refresh(row)
        assert row.status is UsageStatus.IN_PROGRESS
        assert (await health_row(quota, session, rule, seeded.user, T)).counter == Decimal(5)

    async def test_a_stuck_own_key_row_is_settled_in_its_owners_quota_only(
        self,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
        settings: Any,
    ) -> None:
        provider = await make_provider(session, "own")
        model = await make_model(session, provider, "own-model")
        for row in (provider, model):
            row.owner_kind, row.owner_id = "user", seeded.user.id
        await session.flush()
        await session.execute(
            update(ModelPrice)
            .where(ModelPrice.model_id == model.id)
            .values(effective_from=T - timedelta(days=60))
        )
        everyone = await add_user_rule(
            session,
            metric=LimitMetric.COST,
            limit="50",
            window_seconds=None,
            period=PeriodKind.MONTH,
        )
        own = LimitRule(
            name="own",
            scope=LimitScope.USER,
            scope_id=seeded.user.id,
            metric=LimitMetric.COST,
            period=PeriodKind.MONTH,
            limit_value=Decimal(50),
            provider_id=provider.id,
            self_imposed=True,
        )
        session.add(own)
        await session.commit()
        quota = engine_for(InMemoryCounterStore(), fallback=DatabaseCounterStore(session_factory))
        began = T - timedelta(hours=2)
        reservation = await quota.check_and_reserve(
            session,
            QuotaSubject(seeded.user.id, None),
            QuotaAmounts(cost=Decimal(5)),
            target=QuotaTarget(provider.id, model.id),
            byok=True,
            now=began.timestamp(),
        )
        assert len(reservation.deltas) == 1
        session.add(
            UsageRecord(
                request_id="r-own",
                status=UsageStatus.IN_PROGRESS,
                user_id=seeded.user.id,
                model_id=model.id,
                provider_id=provider.id,
                model_name="my/own-model",
                currency="EUR",
                created_at=began,
                reserved_tokens=0,
                reserved_cost=Decimal(5),
                reserved_own_searches=0,
                estimated_prompt_tokens=1_000_000,
                byok=True,
            )
        )
        await session.commit()

        async def figures(rule: LimitRule) -> tuple[Decimal, Decimal, Decimal]:
            health = await quota.health(session, now=T.timestamp())
            (w,) = [
                w
                for w in health.windows
                if w.rule.id == rule.id and w.member_id in (None, seeded.user.id)
            ]
            return w.counter, w.ledger, w.reserved

        assert await figures(own) == (5, 0, 5)
        assert await figures(everyone) == (0, 0, 0)
        assert await self._sweep(quota, session_factory, settings) == (1, 1)
        assert await figures(own) == (1, 1, 0)
        assert await figures(everyone) == (0, 0, 0)

    async def test_a_request_that_settled_meanwhile_is_not_released_twice(
        self,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
        settings: Any,
    ) -> None:
        quota, _, row = await self._stuck(session, session_factory, seeded)
        async with session_factory() as other:
            fresh = await other.get(UsageRecord, row.id)
            assert fresh is not None
            fresh.status = UsageStatus.COMPLETED
            await other.commit()

        assert await self._sweep(quota, session_factory, settings) == (0, 0)

    async def test_a_row_from_before_the_columns_is_closed_without_touching_the_counter(
        self,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
        settings: Any,
    ) -> None:
        quota, rule, row = await self._stuck(session, session_factory, seeded)
        row.reserved_tokens = row.reserved_cost = row.reserved_own_searches = None
        await session.commit()

        assert await self._sweep(quota, session_factory, settings) == (1, 0)

        await session.refresh(row)
        assert row.status is UsageStatus.CLIENT_DISCONNECTED
        # Unknown amount: left for the reconcile rather than guessed at.
        assert (await health_row(quota, session, rule, seeded.user, T)).counter == Decimal(5)

    async def test_a_reservation_in_a_closed_period_is_not_subtracted_from_the_new_one(
        self,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
        settings: Any,
    ) -> None:
        from gateway.accounting.tokens import DEFAULT_ESTIMATOR

        quota, rule, row = await self._stuck(
            session, session_factory, seeded, age=timedelta(days=40)
        )
        assert row is not None
        # December's counter holds the new month's traffic, not the stuck request.
        await start_request(quota, session, seeded.user, cost="2", at=T)

        await sweep_abandoned(
            quota,
            session_factory,
            settings=settings,
            fx=None,
            estimator=DEFAULT_ESTIMATOR,
            now=T,
        )

        # The stuck row belonged to November; December's counter is untouched.
        assert (await health_row(quota, session, rule, seeded.user, T)).counter == Decimal(2)

    async def test_the_report_no_longer_calls_an_old_row_in_flight(
        self,
        app: Any,
        client: httpx.AsyncClient,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
    ) -> None:
        from gateway.reporting import _disclosures
        from gateway.schemas import UsageReportRow

        totals = UsageReportRow(
            key="all",
            label="all",
            total_tokens=0,
            requests=0,
            prompt_tokens=0,
            completion_tokens=0,
            cached_prompt_tokens=0,
            cost=Decimal(0),
            estimated_requests=0,
            estimated_disconnected_requests=0,
            unavailable_requests=0,
        )
        notes = _disclosures(totals, 2, stuck=1)

        assert any("2 request(s) were still in flight" in n for n in notes)
        stuck = [n for n in notes if "never reported" in n]
        assert len(stuck) == 1 and "will appear once complete" not in stuck[0]


class TestRealisticReservation:
    async def _history(self, session: AsyncSession, seeded: Seeded, completions: list[int]) -> None:
        for number, tokens in enumerate(completions):
            session.add(
                UsageRecord(
                    request_id=f"h{number}",
                    status=UsageStatus.COMPLETED,
                    usage_source=UsageSource.UPSTREAM_EXACT,
                    user_id=seeded.user.id,
                    model_id=seeded.model.id,
                    model_name="test-model",
                    currency="EUR",
                    completion_tokens=tokens,
                    total_tokens=tokens + 10,
                    created_at=datetime.now(UTC) - timedelta(hours=1),
                )
            )
        await session.commit()

    async def test_the_estimate_is_the_ninetieth_percentile_of_recent_completions(
        self, session: AsyncSession, seeded: Seeded
    ) -> None:
        # 1..100 times 20: the 90th percentile (nearest rank) is 1800.
        await self._history(session, seeded, [n * 20 for n in range(1, 101)])
        quota = engine_for()

        assert await quota.typical_completion(session, seeded.model.id, default=4096) == 1800

    async def test_with_no_history_the_existing_default_is_used(
        self, session: AsyncSession, seeded: Seeded
    ) -> None:
        await self._history(session, seeded, [100] * 5)  # fewer than 20: says too little

        assert await engine_for().typical_completion(session, seeded.model.id, default=4096) == 4096

    async def test_a_model_of_tiny_answers_still_reserves_a_floor(
        self, session: AsyncSession, seeded: Seeded
    ) -> None:
        await self._history(session, seeded, [7] * 50)

        assert await engine_for().typical_completion(session, seeded.model.id, default=4096) == 512

    async def test_the_history_is_read_once_per_ten_minutes(
        self, session: AsyncSession, seeded: Seeded
    ) -> None:
        await self._history(session, seeded, [1000] * 30)
        quota = engine_for()
        first = await quota.typical_completion(session, seeded.model.id, default=4096)
        await self._history(session, seeded, [3000] * 100)

        assert await quota.typical_completion(session, seeded.model.id, default=4096) == first
        later = datetime.now(UTC).timestamp() + 700
        assert (
            await quota.typical_completion(session, seeded.model.id, default=4096, now=later)
            > first
        )

    async def _call(
        self,
        client: httpx.AsyncClient,
        fake_upstream: Any,
        seeded: Seeded,
        *,
        max_tokens: int,
    ) -> httpx.Response:
        from helpers import completion_body
        from test_chat_completions import basic_request

        fake_upstream.set_json(completion_body())
        return await client.post(
            "/v1/chat/completions",
            json=basic_request(max_tokens=max_tokens),
            headers=seeded.auth,
        )

    async def _last_row(self, session_factory: async_sessionmaker[AsyncSession]) -> UsageRecord:
        async with session_factory() as db:
            rows = (
                (
                    await db.execute(
                        select(UsageRecord)
                        .where(UsageRecord.request_id.notlike("h%"))
                        .order_by(UsageRecord.created_at.desc())
                    )
                )
                .scalars()
                .all()
            )
            return rows[0]

    async def test_admission_reserves_the_typical_completion_not_max_tokens(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: Any,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as db:
            await add_user_rule(
                db,
                metric=LimitMetric.TOKENS,
                limit="10000000",
                window_seconds=None,
                period=PeriodKind.MONTH,
            )
            await self._history(db, seeded, [1000] * 30)

        response = await self._call(client, fake_upstream, seeded, max_tokens=100_000)
        assert response.status_code == 200, response.text
        await response.aread()

        row = await self._last_row(session_factory)
        assert row.estimated_prompt_tokens
        # prompt + p90 (1000), where the worst case would have been prompt + 100,000.
        assert row.reserved_tokens == row.estimated_prompt_tokens + 1000
        # The price is EUR 1 and 2 per million: the money reserved follows the tokens.
        assert row.reserved_cost is not None
        assert row.reserved_cost < Decimal("0.01")

    async def test_a_smaller_max_tokens_still_wins(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: Any,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as db:
            await add_user_rule(
                db,
                metric=LimitMetric.TOKENS,
                limit="10000000",
                window_seconds=None,
                period=PeriodKind.MONTH,
            )
            await self._history(db, seeded, [1000] * 30)

        response = await self._call(client, fake_upstream, seeded, max_tokens=50)
        assert response.status_code == 200, response.text
        await response.aread()

        row = await self._last_row(session_factory)
        assert row.reserved_tokens == (row.estimated_prompt_tokens or 0) + 50

    async def test_without_history_the_default_output_estimate_applies(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: Any,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Any,
    ) -> None:
        async with session_factory() as db:
            await add_user_rule(
                db,
                metric=LimitMetric.TOKENS,
                limit="10000000",
                window_seconds=None,
                period=PeriodKind.MONTH,
            )

        response = await self._call(client, fake_upstream, seeded, max_tokens=100_000)
        assert response.status_code == 200, response.text
        await response.aread()

        row = await self._last_row(session_factory)
        assert row.reserved_tokens == (
            (row.estimated_prompt_tokens or 0) + settings.quota.default_max_output_tokens
        )

    async def test_the_cap_is_exceeded_by_a_bounded_amount_and_then_enforced(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: Any,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """The documented bound: a request may spend more than it reserved, once.

        Cap 2,000 tokens. Each request reserves about 1,000 (the typical
        completion) and is really charged 1,500 + prompt. The second is admitted
        at 1,5xx < 2,000 and takes the counter past the cap; the third is refused,
        because spent has reached the cap, whatever the reservation said.
        """
        from helpers import completion_body

        async with session_factory() as db:
            await add_user_rule(
                db,
                metric=LimitMetric.TOKENS,
                limit="2000",
                window_seconds=None,
                period=PeriodKind.MONTH,
            )
            await self._history(db, seeded, [1000] * 30)
        from test_chat_completions import basic_request

        statuses: list[int] = []
        for _ in range(3):
            fake_upstream.set_json(completion_body(prompt=10, completion=1490))
            response = await client.post(
                "/v1/chat/completions",
                json=basic_request(max_tokens=100_000),
                headers=seeded.auth,
            )
            await response.aread()
            statuses.append(response.status_code)

        assert statuses == [200, 200, 429], statuses


async def test_the_loop_sweeps_often_and_reconciles_rarely(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    import asyncio

    from gateway.quota.auto_reconcile import AutoReconcileLoop

    calls: list[str] = []

    async def sweep() -> None:
        calls.append("sweep")

    quota = engine_for(fallback=DatabaseCounterStore(session_factory))

    async def reconcile(*_: Any, **__: Any) -> tuple[int, list[Any]]:
        calls.append("reconcile")
        return 0, []

    quota.auto_reconcile = reconcile  # type: ignore[method-assign]
    loop = AutoReconcileLoop(quota, session_factory, interval=0.5, sweep=sweep, sweep_interval=0.1)
    loop.start()
    await asyncio.sleep(0.75)
    await loop.stop()

    assert calls.count("sweep") >= 4
    assert calls.count("reconcile") == 1
    # A sweep runs before the reconcile on the tick they share.
    assert calls.index("sweep") < calls.index("reconcile")


async def test_a_failing_maintenance_job_is_counted_by_the_loop_and_the_other_still_runs(
    session_factory: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The pass used to swallow its own errors, so `consecutive_failures` stayed 0
    however long the maintenance had been broken."""
    import asyncio

    from gateway.quota.auto_reconcile import AutoReconcileLoop

    reconciled = 0

    async def sweep() -> None:
        raise RuntimeError("sweep broke")

    quota = engine_for(fallback=DatabaseCounterStore(session_factory))

    async def reconcile(*_: Any, **__: Any) -> tuple[int, list[Any]]:
        nonlocal reconciled
        reconciled += 1
        return 0, []

    quota.auto_reconcile = reconcile  # type: ignore[method-assign]
    loop = AutoReconcileLoop(quota, session_factory, interval=0.0, sweep=sweep, sweep_interval=0.0)
    with pytest.raises(RuntimeError, match="sweep broke"):
        await loop.run_pass()
    assert reconciled == 1, "a failing sweep must not skip the reconcile"

    # Through the base loop the failure is counted (and logged once there).
    loop.start()
    try:
        async with asyncio.timeout(3.0):
            while loop.consecutive_failures < 2:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
    finally:
        await loop.stop()
