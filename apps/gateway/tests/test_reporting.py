"""The reporting API and the reset endpoint.

The reconciliation property is the one worth stating twice: a monthly report and a
monthly quota must return the same number for the same period, and a reset must
change the second without touching the first. Both are asserted here against the
HTTP surface, and in test_quota_calendar.py against the engine.

Schema violations are asserted as 400, not 422: the gateway rewrites FastAPI's
validation response into the OpenAI error envelope (see main.validation_error_handler).
"""

from __future__ import annotations

import csv
import io
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from conftest import Seeded
from gateway.models import (
    CostSource,
    Group,
    LimitMetric,
    LimitRule,
    LimitScope,
    ModelDef,
    Provider,
    QuotaReset,
    SearchPrice,
    UsageRecord,
    UsageSource,
    UsageStatus,
    User,
)
from gateway.periods import PeriodKind, parse_period, period_containing
from gateway.quota import DatabaseCounterStore, QuotaAmounts, QuotaExceeded, QuotaSubject
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_admin import as_user, make_admin
from test_quota_engine import engine_for

THIS_MONTH = datetime.now(UTC).strftime("%Y-%m")


async def record(
    session: AsyncSession,
    *,
    group_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    api_key_id: uuid.UUID | None = None,
    model: str = "test-model",
    cost: str = "1",
    prompt: int = 100,
    completion: int = 50,
    at: datetime | None = None,
    source: UsageSource = UsageSource.UPSTREAM_EXACT,
    status: UsageStatus = UsageStatus.COMPLETED,
    searches: int = 0,
    own_searches: int = 0,
    model_id: uuid.UUID | None = None,
    requested_model: str | None = None,
) -> UsageRecord:
    row = UsageRecord(
        request_id=f"r-{uuid.uuid4().hex[:8]}",
        status=status,
        group_id=group_id,
        user_id=user_id,
        api_key_id=api_key_id,
        model_name=model,
        model_id=model_id,
        requested_model=requested_model,
        currency="EUR",
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=prompt + completion,
        cost=Decimal(cost),
        usage_source=source,
        search_count=searches,
        own_search_requests=own_searches,
        created_at=at or datetime.now(UTC),
    )
    session.add(row)
    await session.commit()
    return row


def this_month_start(now: datetime | None = None) -> datetime:
    """Start of the current report month, in UTC, by the report's own rule.

    The report resolves "this month" with ``period_containing`` in the billing
    timezone (Europe/Rome), so the first and last hours of a UTC month belong to
    the neighbouring month. Using the same function keeps the tests in step.
    """
    return period_containing(PeriodKind.MONTH, now or datetime.now(UTC)).start.astimezone(UTC)


def inside_this_month(hours_ago: int = 1, now: datetime | None = None) -> datetime:
    """A moment inside the current report month, whatever day or hour it is run.

    Right after the month turns, "an hour ago" can be last month; clamping keeps
    the test from failing once a month for a reason that has nothing to do with
    the code. ``now`` pins the clock for the test of that very clamp.
    """
    moment = now or datetime.now(UTC)
    return max(moment - timedelta(hours=hours_ago), this_month_start(moment) + timedelta(minutes=1))


def test_the_helper_follows_the_reports_month_at_a_month_end() -> None:
    # 23:30 UTC on 31 October is 00:30 on 1 November in Rome: the report's month
    # is already November, so a moment "inside" it may not be in October.
    now = datetime(2026, 10, 31, 23, 30, tzinfo=UTC)
    assert this_month_start(now) == datetime(2026, 10, 31, 23, 0, tzinfo=UTC)
    assert inside_this_month(48, now=now) >= datetime(2026, 10, 31, 23, 0, tzinfo=UTC)
    # And mid-month it is simply "hours ago".
    mid = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)
    assert inside_this_month(2, now=mid) == mid - timedelta(hours=2)


@pytest.fixture
async def admin_client(
    app: object,
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: async_sessionmaker[AsyncSession],
) -> httpx.AsyncClient:
    as_user(app, await make_admin(session_factory, seeded))
    return client


class TestPeriodSelection:
    async def test_defaults_to_the_current_month(self, admin_client: httpx.AsyncClient) -> None:
        body = (await admin_client.get("/api/admin/reports/usage")).json()
        assert body["period"]["label"] == THIS_MONTH
        assert body["period"]["kind"] == "month"

    async def test_the_period_is_echoed_with_its_boundaries_and_timezone(
        self, admin_client: httpx.AsyncClient
    ) -> None:
        """A report whose boundaries are invisible cannot be reconciled."""
        body = (await admin_client.get("/api/admin/reports/usage?period=2026-03")).json()
        period = body["period"]
        assert period["timezone"] == "Europe/Rome"
        # Rome is UTC+1 in early March: the month starts at 23:00 UTC on 28 February.
        assert period["start"].startswith("2026-02-28T23:00")
        assert period["end"].startswith("2026-03-31T22:00")

    @pytest.mark.parametrize(
        "period,label", [("2026-Q3", "2026-Q3"), ("2026", "2026"), ("2026-08-15", "2026-08-15")]
    )
    async def test_named_periods(
        self, admin_client: httpx.AsyncClient, period: str, label: str
    ) -> None:
        body = (await admin_client.get(f"/api/admin/reports/usage?period={period}")).json()
        assert body["period"]["label"] == label

    async def test_an_unparsable_period_is_400_with_the_accepted_forms(
        self, admin_client: httpx.AsyncClient
    ) -> None:
        response = await admin_client.get("/api/admin/reports/usage?period=last-month")
        assert response.status_code == 400
        assert "2026-08" in response.json()["error"]["message"]

    async def test_an_explicit_range(self, admin_client: httpx.AsyncClient) -> None:
        response = await admin_client.get(
            "/api/admin/reports/usage?start=2026-08-01T00:00:00Z&end=2026-08-08T00:00:00Z"
        )
        assert response.status_code == 200
        assert response.json()["period"]["kind"] is None

    async def test_a_period_and_a_range_together_are_refused(
        self, admin_client: httpx.AsyncClient
    ) -> None:
        response = await admin_client.get(
            "/api/admin/reports/usage?period=2026-08&start=2026-08-01T00:00:00Z"
        )
        assert response.status_code == 400

    async def test_half_a_range_is_refused(self, admin_client: httpx.AsyncClient) -> None:
        response = await admin_client.get("/api/admin/reports/usage?start=2026-08-01T00:00:00Z")
        assert response.status_code == 400


class TestGrouping:
    async def test_by_group(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        other = Group(name="teaching")
        session.add(other)
        await session.flush()
        await record(session, group_id=seeded.group.id, cost="3", at=inside_this_month())
        await record(session, group_id=other.id, cost="7", at=inside_this_month())

        body = (await admin_client.get("/api/admin/reports/usage?group_by=group")).json()
        rows = {row["label"]: row for row in body["rows"]}
        assert rows["research"]["cost"] == "3.000000000000"
        assert rows["teaching"]["cost"] == "7.000000000000"
        # Highest spend first: the row an administrator is looking for.
        assert body["rows"][0]["label"] == "teaching"
        assert body["totals"]["cost"] == "10.000000000000"

    async def test_by_model(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        await record(session, group_id=seeded.group.id, model="a", cost="1", at=inside_this_month())
        await record(session, group_id=seeded.group.id, model="b", cost="2", at=inside_this_month())
        body = (await admin_client.get("/api/admin/reports/usage?group_by=model")).json()
        assert [row["label"] for row in body["rows"]] == ["b", "a"]

    async def test_by_day_is_ordered_by_date_not_by_spend(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        """A time series read out of order is unreadable, whatever the totals say."""
        month = parse_period("2026-08")
        for day, cost in ((3, "5"), (1, "9"), (2, "1")):
            await record(
                session,
                group_id=seeded.group.id,
                cost=cost,
                at=month.start + timedelta(days=day, hours=12),
            )
        body = (
            await admin_client.get("/api/admin/reports/usage?period=2026-08&group_by=day")
        ).json()
        labels = [row["label"] for row in body["rows"]]
        assert labels == sorted(labels)
        assert len(labels) == 3

    async def test_by_total_returns_no_rows_only_a_total(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        await record(session, group_id=seeded.group.id, cost="4", at=inside_this_month())
        body = (await admin_client.get("/api/admin/reports/usage?group_by=total")).json()
        assert body["rows"] == []
        assert body["totals"]["cost"] == "4.000000000000"

    async def test_unattributed_spend_stays_visible(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        """A row with no group is labelled, not dropped: money that belongs to
        nobody is exactly the money worth noticing."""
        await record(session, group_id=None, cost="2", at=inside_this_month())
        body = (await admin_client.get("/api/admin/reports/usage?group_by=group")).json()
        assert body["rows"][0]["label"] == "(no group)"
        assert body["totals"]["cost"] == "2.000000000000"

    async def test_an_erased_user_keeps_their_spend_in_the_report(
        self,
        admin_client: httpx.AsyncClient,
        session: AsyncSession,
        seeded: Seeded,
    ) -> None:
        """usage_records.user_id is ON DELETE SET NULL, so the row survives the
        person. Last month's total must not change because someone left."""
        ghost = User(issuer="https://idp.test", subject="gone", email="gone@example.org")
        session.add(ghost)
        await session.flush()
        await record(session, user_id=ghost.id, cost="6", at=inside_this_month())
        before = (await admin_client.get("/api/admin/reports/usage?group_by=user")).json()
        assert before["totals"]["cost"] == "6.000000000000"

        await session.delete(ghost)
        await session.commit()

        after = (await admin_client.get("/api/admin/reports/usage?group_by=user")).json()
        assert after["totals"]["cost"] == "6.000000000000"
        assert after["rows"][0]["label"] == "(no user)"


class TestFilters:
    async def test_by_group_id(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        other = Group(name="teaching")
        session.add(other)
        await session.flush()
        await record(session, group_id=seeded.group.id, cost="3", at=inside_this_month())
        await record(session, group_id=other.id, cost="7", at=inside_this_month())

        body = (
            await admin_client.get(
                f"/api/admin/reports/usage?group_by=model&group_id={seeded.group.id}"
            )
        ).json()
        assert body["totals"]["cost"] == "3.000000000000"

    async def test_by_model_name(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        await record(session, group_id=seeded.group.id, model="a", cost="1", at=inside_this_month())
        await record(session, group_id=seeded.group.id, model="b", cost="2", at=inside_this_month())
        body = (await admin_client.get("/api/admin/reports/usage?model=b")).json()
        assert body["totals"]["cost"] == "2.000000000000"


class TestBoundaries:
    async def test_spend_outside_the_period_is_excluded(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        august = parse_period("2026-08")
        await record(
            session, group_id=seeded.group.id, cost="1", at=august.start - timedelta(seconds=1)
        )
        await record(session, group_id=seeded.group.id, cost="2", at=august.start)
        await record(
            session, group_id=seeded.group.id, cost="4", at=august.end - timedelta(seconds=1)
        )
        # The first instant of September belongs to September.
        await record(session, group_id=seeded.group.id, cost="8", at=august.end)

        body = (await admin_client.get("/api/admin/reports/usage?period=2026-08")).json()
        assert body["totals"]["cost"] == "6.000000000000"

    async def test_consecutive_months_partition_the_spend(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        """Nothing counted twice, nothing lost between the two reports."""
        august = parse_period("2026-08")
        for offset in (-1, 0, 1):
            await record(
                session,
                group_id=seeded.group.id,
                cost="5",
                at=august.end + timedelta(seconds=offset),
            )
        first = (await admin_client.get("/api/admin/reports/usage?period=2026-08")).json()
        second = (await admin_client.get("/api/admin/reports/usage?period=2026-09")).json()
        assert Decimal(first["totals"]["cost"]) == Decimal(5)
        assert Decimal(second["totals"]["cost"]) == Decimal(10)


class TestDisclosures:
    async def test_estimated_usage_is_declared(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        await record(session, group_id=seeded.group.id, cost="1", at=inside_this_month())
        await record(
            session,
            group_id=seeded.group.id,
            cost="1",
            at=inside_this_month(),
            source=UsageSource.ESTIMATED,
        )
        body = (await admin_client.get("/api/admin/reports/usage")).json()
        assert body["totals"]["estimated_requests"] == 1
        assert any("estimated" in note for note in body["disclosures"])

    async def test_an_estimate_from_a_client_disconnect_is_not_blamed_on_the_provider(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        """A client that hangs up before the terminal frame leaves an estimated
        row that the provider is not at fault for: the row's status says who
        left. The sentence used to blame the provider for every estimate."""
        await record(
            session,
            group_id=seeded.group.id,
            at=inside_this_month(),
            source=UsageSource.ESTIMATED,
            status=UsageStatus.CLIENT_DISCONNECTED,
        )
        body = (await admin_client.get("/api/admin/reports/usage")).json()
        assert body["totals"]["estimated_requests"] == 1
        assert body["totals"]["estimated_disconnected_requests"] == 1
        notes = [note for note in body["disclosures"] if "estimated" in note]
        assert len(notes) == 1
        assert "client disconnected" in notes[0]
        assert "provider did not report" not in notes[0]

    async def test_both_estimate_causes_are_declared_separately(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        for status in (UsageStatus.COMPLETED, UsageStatus.CLIENT_DISCONNECTED):
            await record(
                session,
                group_id=seeded.group.id,
                at=inside_this_month(),
                source=UsageSource.ESTIMATED,
                status=status,
            )
        body = (await admin_client.get("/api/admin/reports/usage")).json()
        notes = [note for note in body["disclosures"] if "estimated" in note]
        assert any("1 of 2" in note and "provider did not report" in note for note in notes)
        assert any("1 of 2" in note and "client disconnected" in note for note in notes)

    async def test_missing_usage_says_the_total_is_a_floor(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        await record(
            session,
            group_id=seeded.group.id,
            cost="0",
            at=inside_this_month(),
            source=UsageSource.UNAVAILABLE,
        )
        body = (await admin_client.get("/api/admin/reports/usage")).json()
        assert any("floor" in note for note in body["disclosures"])

    async def test_in_flight_requests_are_excluded_and_said_so(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        await record(
            session,
            group_id=seeded.group.id,
            cost="3",
            at=datetime.now(UTC) - timedelta(minutes=5),
            status=UsageStatus.IN_PROGRESS,
        )
        # One that began hours ago never reported: not "in flight", and not
        # promised to "appear once complete".
        await record(
            session,
            group_id=seeded.group.id,
            cost="3",
            at=datetime.now(UTC) - timedelta(hours=3),
            status=UsageStatus.IN_PROGRESS,
        )
        body = (await admin_client.get("/api/admin/reports/usage")).json()
        assert Decimal(body["totals"]["cost"]) == 0
        assert any("1 request(s) were still in flight" in n for n in body["disclosures"])
        assert any("never reported their usage" in n for n in body["disclosures"])

    async def test_a_clean_report_has_no_disclosures(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        await record(session, group_id=seeded.group.id, cost="1", at=inside_this_month())
        body = (await admin_client.get("/api/admin/reports/usage")).json()
        assert body["disclosures"] == []


class TestCsv:
    async def test_csv_carries_the_period_on_every_row(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        """A spreadsheet gets mailed on, renamed and opened six months later."""
        await record(session, group_id=seeded.group.id, cost="3", at=inside_this_month())
        response = await admin_client.get("/api/admin/reports/usage.csv")

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/csv")
        assert f"usage-{THIS_MONTH}-by-group.csv" in response.headers["content-disposition"]

        rows = list(csv.DictReader(io.StringIO(response.text)))
        assert [row["period"] for row in rows] == [THIS_MONTH, THIS_MONTH]
        assert rows[0]["label"] == "research"
        assert rows[-1]["label"] == "total"
        assert rows[-1]["currency"] == "EUR"

    async def test_the_csv_carries_the_search_count(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        """Found by the live check, not by this suite.

        The export keeps its own list of columns, so a unit added to the report
        reaches the screen and silently misses the spreadsheet — which is the
        artefact somebody reconciles an invoice in.
        """
        await record(
            session, group_id=seeded.group.id, cost="3", searches=6, at=inside_this_month()
        )
        response = await admin_client.get("/api/admin/reports/usage.csv")

        rows = list(csv.DictReader(io.StringIO(response.text)))
        assert [row["searches"] for row in rows] == ["6", "6"]

    async def test_costs_are_plain_decimals_not_scientific_notation(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        """A spreadsheet reading "1E-7" as text is a support ticket."""
        await record(session, group_id=seeded.group.id, cost="0.0000001", at=inside_this_month())
        response = await admin_client.get("/api/admin/reports/usage.csv")
        costs = [row["cost"] for row in csv.DictReader(io.StringIO(response.text))]
        assert costs == ["0.000000100000", "0.000000100000"]

    async def test_a_comma_in_a_group_name_does_not_shift_the_columns(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        """A group called `Research, AI` is not exotic, and an unquoted comma
        silently moves every number one column to the right."""
        awkward = Group(name='Research, AI ("core")')
        session.add(awkward)
        await session.flush()
        await record(session, group_id=awkward.id, cost="3", at=inside_this_month())

        response = await admin_client.get("/api/admin/reports/usage.csv")
        rows = list(csv.DictReader(io.StringIO(response.text)))
        assert rows[0]["label"] == 'Research, AI ("core")'
        assert Decimal(rows[0]["cost"]) == Decimal(3)

    async def test_csv_and_json_agree(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        await record(session, group_id=seeded.group.id, cost="2.5", at=inside_this_month())
        body = (await admin_client.get("/api/admin/reports/usage")).json()
        rows = list(
            csv.DictReader(
                io.StringIO((await admin_client.get("/api/admin/reports/usage.csv")).text)
            )
        )
        assert Decimal(rows[-1]["cost"]) == Decimal(body["totals"]["cost"])


class TestSelfService:
    async def test_a_user_sees_their_own_spend(
        self,
        app: object,
        client: httpx.AsyncClient,
        session: AsyncSession,
        seeded: Seeded,
    ) -> None:
        as_user(app, seeded.user)
        await record(session, user_id=seeded.user.id, cost="4", at=inside_this_month())
        body = (await client.get("/api/me/reports/usage")).json()
        assert body["totals"]["cost"] == "4.000000000000"

    async def test_a_user_does_not_see_anyone_elses(
        self,
        app: object,
        client: httpx.AsyncClient,
        session: AsyncSession,
        seeded: Seeded,
    ) -> None:
        """The filter is pinned server-side; there is no parameter that widens it."""
        other = User(issuer="https://idp.test", subject="other", email="other@example.org")
        session.add(other)
        await session.flush()
        as_user(app, seeded.user)
        await record(session, user_id=other.id, cost="99", at=inside_this_month())
        await record(session, user_id=seeded.user.id, cost="1", at=inside_this_month())

        body = (await client.get("/api/me/reports/usage")).json()
        assert body["totals"]["cost"] == "1.000000000000"

    async def test_a_user_cannot_group_by_user(
        self, app: object, client: httpx.AsyncClient, seeded: Seeded
    ) -> None:
        as_user(app, seeded.user)
        assert (await client.get("/api/me/reports/usage?group_by=user")).status_code == 400

    async def test_self_service_csv(
        self,
        app: object,
        client: httpx.AsyncClient,
        session: AsyncSession,
        seeded: Seeded,
    ) -> None:
        as_user(app, seeded.user)
        await record(session, user_id=seeded.user.id, cost="4", at=inside_this_month())
        response = await client.get("/api/me/reports/usage.csv")
        assert response.status_code == 200
        assert "my-usage-" in response.headers["content-disposition"]

    async def test_the_admin_report_is_still_admin_only(
        self, app: object, client: httpx.AsyncClient, seeded: Seeded
    ) -> None:
        as_user(app, seeded.user)
        assert (await client.get("/api/admin/reports/usage")).status_code == 403


class TestLimitsApi:
    async def test_a_calendar_rule_can_be_created(self, admin_client: httpx.AsyncClient) -> None:
        response = await admin_client.post(
            "/api/admin/limits",
            json={
                "name": "monthly",
                "scope": "global",
                "metric": "cost",
                "period": "month",
                "limit_value": "100",
            },
        )
        assert response.status_code == 201
        body = response.json()
        assert body["period"] == "month"
        assert body["window_seconds"] is None
        assert body["window_label"] == "month"

    async def test_both_window_kinds_at_once_is_refused(
        self, admin_client: httpx.AsyncClient
    ) -> None:
        response = await admin_client.post(
            "/api/admin/limits",
            json={
                "scope": "global",
                "metric": "cost",
                "period": "month",
                "window_seconds": 3600,
                "limit_value": "100",
            },
        )
        assert response.status_code == 400

    async def test_neither_window_kind_is_refused(self, admin_client: httpx.AsyncClient) -> None:
        response = await admin_client.post(
            "/api/admin/limits",
            json={"scope": "global", "metric": "cost", "limit_value": "100"},
        )
        assert response.status_code == 400

    async def test_a_second_identical_rule_is_409_not_a_silent_duplicate(
        self, admin_client: httpx.AsyncClient
    ) -> None:
        payload = {
            "scope": "global",
            "metric": "cost",
            "period": "month",
            "limit_value": "100",
        }
        assert (await admin_client.post("/api/admin/limits", json=payload)).status_code == 201
        assert (await admin_client.post("/api/admin/limits", json=payload)).status_code == 409

    async def test_an_api_key_scoped_rule_needs_a_real_key(
        self, admin_client: httpx.AsyncClient, seeded: Seeded
    ) -> None:
        missing = await admin_client.post(
            "/api/admin/limits",
            json={
                "scope": "api_key",
                "scope_id": str(uuid.uuid4()),
                "metric": "cost",
                "period": "month",
                "limit_value": "5",
            },
        )
        assert missing.status_code == 404

        real = await admin_client.post(
            "/api/admin/limits",
            json={
                "scope": "api_key",
                "scope_id": str(seeded.api_key.id),
                "metric": "cost",
                "period": "month",
                "limit_value": "5",
            },
        )
        assert real.status_code == 201

    async def test_current_value_reflects_consumption(
        self,
        admin_client: httpx.AsyncClient,
        session: AsyncSession,
        seeded: Seeded,
    ) -> None:
        """What an administrator sees is what the next request will be judged
        against — the same counters, not a parallel calculation."""
        created = (
            await admin_client.post(
                "/api/admin/limits",
                json={
                    "name": "group monthly",
                    "scope": "group",
                    "scope_id": str(seeded.group.id),
                    "metric": "cost",
                    "period": "month",
                    "limit_value": "50",
                },
            )
        ).json()

        subject = QuotaSubject(seeded.user.id, seeded.group.id)
        # The app's own engine, so the counters are the ones the API will read.
        quota = admin_client._transport.app.state.quota_engine  # type: ignore[attr-defined]
        reservation = await quota.check_and_reserve(session, subject, QuotaAmounts())
        await quota.settle(reservation, QuotaAmounts(cost=Decimal("12.5")))

        rules = (await admin_client.get("/api/admin/limits")).json()["items"]
        rule = next(entry for entry in rules if entry["id"] == created["id"])
        assert Decimal(rule["current_value"]) == Decimal("12.5")


class TestTotalsAreConsistent:
    async def test_a_users_own_report_sums_into_their_groups(
        self,
        app: object,
        client: httpx.AsyncClient,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
    ) -> None:
        """What a user sees for themselves has to be part of what their group lead
        sees for the group — the same ledger, the same period, one query builder."""
        colleague = User(issuer="https://idp.test", subject="colleague", email="c@example.org")
        session.add(colleague)
        await session.flush()
        await record(
            session,
            group_id=seeded.group.id,
            user_id=seeded.user.id,
            cost="2",
            at=inside_this_month(),
        )
        await record(
            session,
            group_id=seeded.group.id,
            user_id=colleague.id,
            cost="3",
            at=inside_this_month(),
        )

        as_user(app, seeded.user)
        mine = (await client.get("/api/me/reports/usage")).json()

        as_user(app, await make_admin(session_factory, seeded))
        theirs = (
            await client.get(f"/api/admin/reports/usage?group_id={seeded.group.id}&group_by=user")
        ).json()

        assert Decimal(mine["totals"]["cost"]) == Decimal(2)
        assert Decimal(theirs["totals"]["cost"]) == Decimal(5)
        row = next(entry for entry in theirs["rows"] if entry["key"] == str(seeded.user.id))
        assert Decimal(row["cost"]) == Decimal(mine["totals"]["cost"])

    async def test_the_rows_sum_to_the_total_on_every_dimension(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        """Whichever way the same spend is sliced, it adds up to the same money."""
        other = Group(name="teaching")
        session.add(other)
        await session.flush()
        await record(
            session, group_id=seeded.group.id, model="a", cost="1.5", at=inside_this_month()
        )
        await record(session, group_id=other.id, model="b", cost="2.25", at=inside_this_month())
        await record(session, group_id=None, model="a", cost="0.25", at=inside_this_month())

        for dimension in ("group", "user", "model", "api_key", "day", "total"):
            body = (await admin_client.get(f"/api/admin/reports/usage?group_by={dimension}")).json()
            total = Decimal(body["totals"]["cost"])
            assert total == Decimal(4), dimension
            if body["rows"]:
                assert sum(Decimal(row["cost"]) for row in body["rows"]) == total, dimension


class TestSeedingANewRule:
    async def test_a_rule_created_mid_period_counts_the_spend_already_there(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        """Found against the live stack: a new rule's counter started at zero.

        For "EUR 5 this month" created on the 20th that means the cap is wrong for
        eleven days — the group has already spent the money and the gateway does
        not know. The cold-cache rebuild cannot help: the cache is not cold, only
        this rule is.
        """
        await record(session, group_id=seeded.group.id, cost="7", at=inside_this_month())

        created = (
            await admin_client.post(
                "/api/admin/limits",
                json={
                    "scope": "group",
                    "scope_id": str(seeded.group.id),
                    "metric": "cost",
                    "period": "month",
                    "limit_value": "10",
                },
            )
        ).json()
        assert Decimal(created["current_value"]) == Decimal(7)

    async def test_the_seeded_counter_matches_the_report(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        await record(session, group_id=seeded.group.id, cost="2.5", at=inside_this_month())
        created = (
            await admin_client.post(
                "/api/admin/limits",
                json={
                    "scope": "group",
                    "scope_id": str(seeded.group.id),
                    "metric": "cost",
                    "period": "month",
                    "limit_value": "10",
                },
            )
        ).json()
        report = (
            await admin_client.get(
                f"/api/admin/reports/usage?group_id={seeded.group.id}&group_by=total"
            )
        ).json()
        assert Decimal(created["current_value"]) == Decimal(report["totals"]["cost"])

    async def test_seeding_a_scope_with_no_history_is_zero_not_an_error(
        self, admin_client: httpx.AsyncClient, seeded: Seeded
    ) -> None:
        created = (
            await admin_client.post(
                "/api/admin/limits",
                json={
                    "scope": "global",
                    "metric": "requests",
                    "window_seconds": 3600,
                    "limit_value": "10",
                },
            )
        ).json()
        assert Decimal(created["current_value"] or 0) == 0


class TestResetEndpoint:
    @pytest.mark.parametrize("body", [{}, {"reason": ""}, {"reason": "   "}])
    async def test_a_reset_needs_no_reason(
        self,
        admin_client: httpx.AsyncClient,
        session: AsyncSession,
        seeded: Seeded,
        body: dict[str, str],
    ) -> None:
        rule = LimitRule(
            name="m",
            scope=LimitScope.GROUP,
            scope_id=seeded.group.id,
            metric=LimitMetric.COST,
            period=PeriodKind.MONTH,
            limit_value=Decimal(5),
        )
        session.add(rule)
        await session.commit()

        response = await admin_client.post(f"/api/admin/limits/{rule.id}/reset", json=body)
        assert response.status_code == 200, response.text
        assert response.json()["reason"] == ""

        stored = (await session.execute(select(QuotaReset))).scalar_one()
        assert stored.reason == ""
        assert stored.created_by == seeded.user.id

    async def test_a_reset_records_who_and_why(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        rule = LimitRule(
            name="m",
            scope=LimitScope.GROUP,
            scope_id=seeded.group.id,
            metric=LimitMetric.COST,
            period=PeriodKind.MONTH,
            limit_value=Decimal(5),
        )
        session.add(rule)
        await session.commit()

        response = await admin_client.post(
            f"/api/admin/limits/{rule.id}/reset", json={"reason": "grant extension approved"}
        )
        assert response.status_code == 200
        assert response.json()["reason"] == "grant extension approved"
        assert response.json()["created_by_email"] == seeded.user.email

        trail = (await admin_client.get(f"/api/admin/limits/{rule.id}/resets")).json()["items"]
        assert [entry["reason"] for entry in trail] == ["grant extension approved"]

    async def test_resetting_an_unknown_rule_is_404(self, admin_client: httpx.AsyncClient) -> None:
        response = await admin_client.post(
            f"/api/admin/limits/{uuid.uuid4()}/reset", json={"reason": "nothing there"}
        )
        assert response.status_code == 404

    async def test_a_reset_changes_enforcement_and_not_the_report(
        self,
        admin_client: httpx.AsyncClient,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
    ) -> None:
        """The property the whole design turns on, end to end over HTTP."""
        rule = LimitRule(
            name="m",
            scope=LimitScope.GROUP,
            scope_id=seeded.group.id,
            metric=LimitMetric.COST,
            period=PeriodKind.MONTH,
            limit_value=Decimal(5),
        )
        session.add(rule)
        await session.commit()
        await record(session, group_id=seeded.group.id, cost="9", at=inside_this_month())

        before = (await admin_client.get("/api/admin/reports/usage")).json()
        quota = engine_for(fallback=DatabaseCounterStore(session_factory))
        assert await quota.rebuild_if_cache_is_cold(session) is True
        with pytest.raises(QuotaExceeded):
            await quota.check_and_reserve(
                session, QuotaSubject(None, seeded.group.id), QuotaAmounts()
            )

        assert (
            await admin_client.post(
                f"/api/admin/limits/{rule.id}/reset", json={"reason": "legitimate overspend"}
            )
        ).status_code == 200

        # Enforcement moved...
        assert not (
            await quota.check_and_reserve(
                session, QuotaSubject(None, seeded.group.id), QuotaAmounts()
            )
        ).is_empty
        # ...and the bill did not.
        after = (await admin_client.get("/api/admin/reports/usage")).json()
        assert after["totals"] == before["totals"]
        assert Decimal(after["totals"]["cost"]) == Decimal(9)


class TestReportAndQuotaAgree:
    async def test_the_same_month_gives_the_same_number(
        self,
        admin_client: httpx.AsyncClient,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
    ) -> None:
        """A monthly budget and a monthly report read the same ledger through the
        same period boundaries. If these two ever disagree, one of them is lying to
        someone about money."""
        await record(session, group_id=seeded.group.id, cost="3.25", at=inside_this_month())
        await record(session, group_id=seeded.group.id, cost="1.75", at=inside_this_month(2))

        report = (
            await admin_client.get(f"/api/admin/reports/usage?group_id={seeded.group.id}")
        ).json()

        rule = LimitRule(
            name="m",
            scope=LimitScope.GROUP,
            scope_id=seeded.group.id,
            metric=LimitMetric.COST,
            period=PeriodKind.MONTH,
            limit_value=Decimal(1000),
        )
        session.add(rule)
        await session.commit()
        await session.refresh(rule, attribute_names=["resets"])

        quota = engine_for(fallback=DatabaseCounterStore(session_factory))
        assert await quota.rebuild_if_cache_is_cold(session) is True
        current = await quota.current_values([rule])

        assert current[rule.id] == Decimal(report["totals"]["cost"])
        assert current[rule.id] == Decimal(5)


class TestSearchesInTheReport:
    """ADR 0058: the count a provider's invoice is itemised by.

    Reported for the reason `images` is, and one sharper: a search charge lands
    on a row that otherwise looks like an ordinary completion, so without the
    count part of the spend has no visible cause.
    """

    async def test_the_count_is_summed_and_disclosed(
        self,
        admin_client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        await record(session, group_id=seeded.group.id, cost="1", searches=3)
        await record(session, group_id=seeded.group.id, cost="2", searches=4)

        response = await admin_client.get(f"/api/admin/reports/usage?period={THIS_MONTH}")
        assert response.status_code == 200
        body = response.json()
        assert body["totals"]["searches"] == 7
        assert any("web search" in note for note in body["disclosures"])

    async def test_a_month_without_searches_says_nothing_about_them(
        self,
        admin_client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        """A disclosure for something that did not happen is noise."""
        await record(session, group_id=seeded.group.id, cost="1")

        response = await admin_client.get(f"/api/admin/reports/usage?period={THIS_MONTH}")
        body = response.json()
        assert body["totals"]["searches"] == 0
        assert not any("web search" in note for note in body["disclosures"])


class TestOwnSearches:
    """Our own search backends, counted and billed per request.

    The whole reason these are a separate column: one is the counterparty
    searching while it serves a chat request, the other is this deployment
    calling Exa or Staan. Added together they reconcile against neither
    invoice, which is the same failure `cost` / `computed_cost` /
    `upstream_cost` are kept apart to avoid.
    """

    async def test_theirs_and_ours_are_reported_apart(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        # Deliberately unequal. Equal numbers would pass against an
        # implementation that summed the wrong column.
        await record(
            session,
            group_id=seeded.group.id,
            cost="1",
            searches=9,
            own_searches=2,
            at=inside_this_month(),
        )

        body = (await admin_client.get(f"/api/admin/reports/usage?period={THIS_MONTH}")).json()
        assert body["totals"]["searches"] == 9
        assert body["totals"]["own_searches"] == 2

    async def test_the_csv_carries_ours_too(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        """The export keeps its own column list, and the last unit added to the
        report reached the screen while silently missing the spreadsheet —
        which is the artefact somebody reconciles an invoice in."""
        await record(
            session,
            group_id=seeded.group.id,
            cost="1",
            searches=9,
            own_searches=2,
            at=inside_this_month(),
        )
        response = await admin_client.get("/api/admin/reports/usage.csv")

        rows = list(csv.DictReader(io.StringIO(response.text)))
        assert [row["own_searches"] for row in rows] == ["2", "2"]
        assert [row["searches"] for row in rows] == ["9", "9"]

    async def test_unpriced_searches_are_named_so_the_total_is_read_as_a_floor(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        """A search nobody priced sits in a report full of prices as zero, and
        reads as free unless the report says otherwise."""
        await record(
            session, group_id=seeded.group.id, cost="1", own_searches=4, at=inside_this_month()
        )

        body = (await admin_client.get(f"/api/admin/reports/usage?period={THIS_MONTH}")).json()
        assert body["totals"]["unpriced_own_searches"] == 4
        note = next(n for n in body["disclosures"] if "no price set" in n)
        assert "4" in note
        assert "floor" in note

    async def test_a_search_priced_at_zero_is_not_called_unpriced(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        """ "Billed out of band" is a decision, and the report must not nag
        about it: it carries a price reference, which unpriced does not."""
        price = SearchPrice(backend="linkup", per_request=Decimal(0), currency="EUR")
        session.add(price)
        await session.flush()
        row = await record(
            session, group_id=seeded.group.id, cost="0", own_searches=3, at=inside_this_month()
        )
        row.search_price_id = price.id
        await session.commit()

        body = (await admin_client.get(f"/api/admin/reports/usage?period={THIS_MONTH}")).json()
        assert body["totals"]["own_searches"] == 3
        assert body["totals"]["unpriced_own_searches"] == 0
        assert not any("no price set" in n for n in body["disclosures"])
        assert any("billed per request" in n for n in body["disclosures"])

    async def test_the_csv_names_the_unpriced_searches(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        await record(
            session, group_id=seeded.group.id, cost="1", own_searches=4, at=inside_this_month()
        )
        response = await admin_client.get("/api/admin/reports/usage.csv")
        rows = list(csv.DictReader(io.StringIO(response.text)))
        assert [row["unpriced_own_searches"] for row in rows] == ["4", "4"]

    async def test_no_disclosure_when_we_searched_nothing(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        await record(
            session, group_id=seeded.group.id, cost="1", searches=3, at=inside_this_month()
        )

        body = (await admin_client.get(f"/api/admin/reports/usage?period={THIS_MONTH}")).json()
        assert body["totals"]["own_searches"] == 0
        assert not any("own search backends" in n for n in body["disclosures"])


async def second_provider(session: AsyncSession) -> ModelDef:
    """A model on a provider other than the seeded ``fake`` one."""
    provider = Provider(name="other-cloud", base_url="https://other.example/v1")
    session.add(provider)
    await session.flush()
    model = ModelDef(
        name="other-model",
        upstream_model="vendor/other-model",
        provider_id=provider.id,
        context_window=8192,
    )
    session.add(model)
    await session.commit()
    return model


class TestByProvider:
    async def test_rows_are_grouped_by_the_serving_provider(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        other = await second_provider(session)
        at = inside_this_month()
        await record(session, model_id=seeded.model.id, cost="1", at=at)
        await record(session, model_id=seeded.model.id, cost="2", at=at)
        await record(session, model="other-model", model_id=other.id, cost="5", at=at)

        body = (await admin_client.get("/api/admin/reports/usage?group_by=provider")).json()
        by_label = {row["label"]: row for row in body["rows"]}
        assert set(by_label) == {"fake", "other-cloud"}
        assert by_label["fake"]["requests"] == 2
        assert Decimal(by_label["fake"]["cost"]) == Decimal(3)
        assert Decimal(by_label["other-cloud"]["cost"]) == Decimal(5)
        assert Decimal(body["totals"]["cost"]) == Decimal(8)

    async def test_an_alias_row_is_attributed_to_the_provider_of_its_target(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        """A request sent to alias ``fast`` and routed to a model on another
        provider records the target's id and name, so its spend belongs to the
        provider that served it, not to whichever provider the caller's usual
        model lives on."""
        other = await second_provider(session)
        at = inside_this_month()
        await record(
            session,
            model="other-model",
            model_id=other.id,
            requested_model="fast",
            cost="7",
            at=at,
        )
        await record(session, model_id=seeded.model.id, cost="1", at=at)

        body = (await admin_client.get("/api/admin/reports/usage?group_by=provider")).json()
        by_label = {row["label"]: row for row in body["rows"]}
        assert Decimal(by_label["other-cloud"]["cost"]) == Decimal(7)
        assert by_label["other-cloud"]["via_alias_requests"] == 1
        assert Decimal(by_label["fake"]["cost"]) == Decimal(1)

    async def test_a_row_whose_model_was_deleted_stays_visible(
        self, admin_client: httpx.AsyncClient, session: AsyncSession
    ) -> None:
        await record(session, model="retired", model_id=None, cost="4", at=inside_this_month())
        body = (await admin_client.get("/api/admin/reports/usage?group_by=provider")).json()
        assert [row["label"] for row in body["rows"]] == ["(unknown provider)"]
        assert body["rows"][0]["key"] is None

    async def test_the_csv_has_the_provider_group(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        await record(session, model_id=seeded.model.id, cost="3", at=inside_this_month())
        response = await admin_client.get("/api/admin/reports/usage.csv?group_by=provider")
        assert f"usage-{THIS_MONTH}-by-provider.csv" in response.headers["content-disposition"]
        rows = list(csv.DictReader(io.StringIO(response.text)))
        assert rows[0]["group_by"] == "provider"
        assert rows[0]["label"] == "fake"


class TestDayBoundary:
    """Which calendar day a record lands on near local midnight and across DST.

    Fixed instants, so the result never depends on the wall clock. On PostgreSQL
    the day is the billing-timezone day (Europe/Rome); SQLite, used by the unit
    tests only, buckets by UTC day (documented on ``_day_expression``).
    """

    async def _days(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, instants: list[datetime]
    ) -> list[str]:
        for at in instants:
            await record(session, at=at)
        body = (
            await admin_client.get("/api/admin/reports/usage?period=2026-10&group_by=day")
        ).json()
        return sorted(row["label"] for row in body["rows"])

    async def test_local_midnight_and_the_dst_change(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        # Rome fell back from UTC+2 to UTC+1 at 01:00 UTC on 2026-10-25.
        days = await self._days(
            admin_client,
            session,
            [
                datetime(2026, 10, 24, 21, 59, tzinfo=UTC),  # 23:59 CEST on the 24th
                datetime(2026, 10, 24, 22, 0, tzinfo=UTC),  # 00:00 CEST on the 25th
                datetime(2026, 10, 25, 22, 59, tzinfo=UTC),  # 23:59 CET on the 25th
                datetime(2026, 10, 25, 23, 0, tzinfo=UTC),  # 00:00 CET on the 26th
            ],
        )
        dialect = session.get_bind().dialect.name
        if dialect == "postgresql":
            assert days == ["2026-10-24", "2026-10-25", "2026-10-26"]
        else:
            assert days == ["2026-10-24", "2026-10-25"]


class TestDailySplit:
    """The chart endpoint is the report endpoint with a second key."""

    async def test_day_by_provider_cells(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        other = await second_provider(session)
        # Noon UTC is the same calendar day in UTC and in the billing timezone, so
        # the expected labels do not depend on when the suite runs. (Taking "48
        # hours ago" put the record on the wrong side of local midnight whenever
        # the suite ran in the last hour or two of the UTC day.) The boundary
        # itself is pinned by TestDayBoundary.
        # A fixed mid-month day, counted from the month's start rather than
        # from "now": clamping "48 hours ago" to the month start and then moving
        # to noon UTC could land *before* the start of the month in the billing
        # timezone (on the 1st), outside the report. Whole days from the start,
        # at noon UTC, are inside the month and the same calendar day in both
        # zones, whatever day the suite runs.
        day1 = (this_month_start() + timedelta(days=10)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        day2 = day1 + timedelta(days=1)
        await record(session, model_id=seeded.model.id, cost="1", at=day1)
        await record(session, model="other-model", model_id=other.id, cost="2", at=day1)
        await record(session, model="other-model", model_id=other.id, cost="4", at=day2)

        body = (
            await admin_client.get("/api/admin/reports/usage?group_by=day&split_by=provider")
        ).json()
        assert body["split_by"] == "provider"
        cells = {(row["label"], row["split_label"]): Decimal(row["cost"]) for row in body["rows"]}
        assert cells[(day1.strftime("%Y-%m-%d"), "fake")] == Decimal(1)
        assert cells[(day1.strftime("%Y-%m-%d"), "other-cloud")] == Decimal(2)
        assert cells[(day2.strftime("%Y-%m-%d"), "other-cloud")] == Decimal(4)
        assert len(cells) == 3
        # Same totals as the unsplit report: one aggregate, one more key.
        plain = (await admin_client.get("/api/admin/reports/usage?group_by=day")).json()
        assert plain["totals"] == body["totals"]
        assert plain["split_by"] is None
        assert all(row["split_key"] is None for row in plain["rows"])

    async def test_split_by_user_and_group(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        await record(
            session, user_id=seeded.user.id, group_id=seeded.group.id, at=inside_this_month()
        )
        for dim, label in (("user", "member@example.org"), ("group", "research")):
            body = (
                await admin_client.get(f"/api/admin/reports/usage?group_by=day&split_by={dim}")
            ).json()
            assert [row["split_label"] for row in body["rows"]] == [label]

    async def test_a_split_by_day_is_refused(self, admin_client: httpx.AsyncClient) -> None:
        response = await admin_client.get("/api/admin/reports/usage?group_by=day&split_by=day")
        assert response.status_code == 400

    async def test_the_csv_carries_the_split_columns(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        await record(session, model_id=seeded.model.id, at=inside_this_month())
        text = (
            await admin_client.get("/api/admin/reports/usage.csv?group_by=day&split_by=provider")
        ).text
        row = next(csv.DictReader(io.StringIO(text)))
        assert (row["split_by"], row["split_label"]) == ("provider", "fake")

    async def test_a_person_only_ever_gets_their_own_cells(
        self,
        app: object,
        client: httpx.AsyncClient,
        session: AsyncSession,
        seeded: Seeded,
    ) -> None:
        other = User(issuer="https://idp.test", subject="other", email="other@example.org")
        session.add(other)
        await session.flush()
        as_user(app, seeded.user)
        at = inside_this_month()
        await record(session, user_id=other.id, model_id=seeded.model.id, cost="99", at=at)
        await record(session, user_id=seeded.user.id, model_id=seeded.model.id, cost="1", at=at)

        for split in ("provider", "model", "group", "api_key"):
            body = (await client.get(f"/api/me/reports/usage?group_by=day&split_by={split}")).json()
            assert Decimal(body["totals"]["cost"]) == Decimal(1)
        body = (await client.get("/api/me/reports/usage?group_by=provider")).json()
        assert Decimal(body["totals"]["cost"]) == Decimal(1)
        # Splitting by user is not offered on the personal surface.
        assert (
            await client.get("/api/me/reports/usage?group_by=day&split_by=user")
        ).status_code == 400
        # And the admin endpoint stays admin-only.
        assert (
            await client.get("/api/admin/reports/usage?group_by=day&split_by=user")
        ).status_code == 403


class TestReconciliationCoverage:
    """The comparison says what it does not cover (it used to say only what it did)."""

    async def _seed(self, session: AsyncSession, seeded: Seeded) -> None:
        at = inside_this_month()
        mid = seeded.model.id
        compared = await record(session, model_id=mid, cost="2", at=at)
        compared.upstream_cost = Decimal("2")
        compared.upstream_cost_currency = "EUR"
        compared.cost_source = CostSource.PROVIDER_REPORTED
        for _ in range(2):
            await record(session, model_id=mid, cost="0.5", at=at)  # catalogue priced
        await record(session, model_id=mid, cost="0.25", at=at, status=UsageStatus.IN_PROGRESS)
        await record(
            session,
            model_id=mid,
            cost="0.125",
            at=at,
            status=UsageStatus.CLIENT_DISCONNECTED,
            source=UsageSource.ESTIMATED,
        )
        await record(session, model_id=mid, cost="0", at=at, source=UsageSource.UNAVAILABLE)
        await record(session, model_id=mid, cost="0", at=at, status=UsageStatus.UPSTREAM_ERROR)
        await record(session, model_id=mid, cost="9", at=at, status=UsageStatus.BLOCKED)
        await session.commit()

    async def test_each_gap_is_counted_by_reason(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        await self._seed(session, seeded)
        body = (await admin_client.get(f"/api/admin/reports/usage?period={THIS_MONTH}")).json()
        [drift] = body["reconciliation"]
        assert drift["requests"] == 1
        gaps = {gap["reason"]: gap for gap in drift["not_compared"]}
        assert {k: v["requests"] for k, v in gaps.items()} == {
            "in_progress": 1,
            "upstream_error": 1,
            "no_usage": 1,
            "estimated_disconnected": 1,
            "catalogue_priced": 2,
        }
        assert Decimal(gaps["catalogue_priced"]["cost"]) == Decimal("1.0")
        assert drift["not_compared_requests"] == 6
        # The blocked row (9) is neither compared nor missed.
        assert Decimal(drift["not_compared_cost"]) == Decimal("1.375")
        assert drift["coverage"].startswith("Compared: 1 request(s)")
        assert "2 request(s) priced from the catalogue" in drift["coverage"]
        assert any(drift["coverage"] in note for note in body["disclosures"])

    async def test_a_fully_compared_provider_says_nothing_is_missing(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        row = await record(session, model_id=seeded.model.id, cost="1", at=inside_this_month())
        row.upstream_cost = Decimal("1")
        row.upstream_cost_currency = "EUR"
        await session.commit()
        body = (await admin_client.get(f"/api/admin/reports/usage?period={THIS_MONTH}")).json()
        [drift] = body["reconciliation"]
        assert drift["not_compared"] == []
        assert drift["coverage"].endswith("Not compared: none.")

    async def test_the_csv_carries_the_coverage(
        self, admin_client: httpx.AsyncClient, session: AsyncSession, seeded: Seeded
    ) -> None:
        await self._seed(session, seeded)
        text = (await admin_client.get("/api/admin/reports/usage.csv")).text
        block = text.split("\r\n\r\n", 1)[1]
        rows = list(csv.DictReader(io.StringIO(block)))
        assert rows[0]["reconciliation_provider"] == "fake"
        assert rows[0]["compared_requests"] == "1"
        assert {r["not_compared_reason"] for r in rows[1:]} == {
            "in_progress",
            "upstream_error",
            "no_usage",
            "estimated_disconnected",
            "catalogue_priced",
        }


class TestDaysCutStatement:
    async def test_the_report_states_the_zone_in_the_api_and_the_csv(
        self, admin_client: httpx.AsyncClient
    ) -> None:
        body = (await admin_client.get("/api/admin/reports/usage?period=2026-03")).json()
        assert body["period"]["days_cut"] == (
            "Days are cut at 00:00 Europe/Rome (UTC+01:00 at the start of this period)."
        )
        csv_text_ = (await admin_client.get("/api/admin/reports/usage.csv?period=2026-03")).text
        row = next(csv.DictReader(io.StringIO(csv_text_)))
        assert row["days_cut"].startswith("Days are cut at 00:00 Europe/Rome")

    async def test_the_users_own_usage_uses_the_same_zone(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        mine = (await client.get("/api/me/reports/usage?period=2026-03")).json()
        assert mine["period"]["timezone"] == "Europe/Rome"
        assert mine["period"]["days_cut"].startswith("Days are cut at 00:00 Europe/Rome")

    def test_utc_reads_plainly(self) -> None:
        from gateway.reporting import days_cut_statement

        assert days_cut_statement("UTC", datetime(2026, 3, 1, tzinfo=UTC)) == (
            "Days are cut at 00:00 UTC."
        )
