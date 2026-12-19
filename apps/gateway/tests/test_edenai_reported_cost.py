"""Eden AI's top-level ``cost`` (USD) is read as the provider-reported cost.

It sits beside ``usage``, not in it, on a whole body and on the last stream chunk
(observed with a sandbox key, 2026-12-19). The default billing is still our own
prices; only a provider in ``provider_reported`` mode is charged this figure.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import httpx
from conftest import FakeUpstream, Seeded
from gateway.models import BillingMode, CostSource, FXRate
from gateway.plugins.edenai import EdenAIPlugin
from gateway.types import utcnow
from sqlalchemy.ext.asyncio import AsyncSession
from test_billing_modes import ask, configure, latest

USAGE = {"prompt_tokens": 1_000_000, "completion_tokens": 0}


def sse(obj: dict[str, Any]) -> bytes:
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


class TestReader:
    def test_the_figure_is_dollars(self) -> None:
        cost = EdenAIPlugin().read_reported_cost({"cost_beside_usage": 0.0042})
        assert cost is not None
        assert (cost.amount, cost.currency, cost.authoritative) == (
            Decimal("0.0042"),
            "USD",
            True,
        )

    def test_zero_is_a_charge(self) -> None:
        cost = EdenAIPlugin().read_reported_cost({"cost_beside_usage": 0})
        assert cost is not None and cost.amount == 0

    def test_absent_or_unreadable_reports_nothing(self) -> None:
        plugin = EdenAIPlugin()
        for usage in (
            None,
            {},
            {"cost_beside_usage": None},
            {"cost_beside_usage": "abc"},
            {"cost_beside_usage": "-1"},
            {"cost_beside_usage": "NaN"},
            {"cost_beside_usage": True},
            # Inside usage is not where Eden AI puts it, and not read.
            {"cost": 5},
        ):
            assert plugin.read_reported_cost(usage) is None


class TestRecorded:
    async def _seed_rate(self, session: AsyncSession) -> None:
        session.add(FXRate(base="USD", quote="EUR", rate=Decimal("0.5"), fetched_at=utcnow()))
        await session.commit()

    async def test_non_streaming_is_converted_and_not_shown_to_the_client(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        await configure(session, seeded, mode=BillingMode.PROVIDER_REPORTED, plugin="edenai")
        await self._seed_rate(session)
        fake_upstream.set_json(
            {
                "id": "c",
                "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "x"}}],
                "usage": USAGE,
                "cost": 7,
                "provider": "mistral",
            }
        )
        response = await ask(client, seeded)
        assert response.status_code == 200
        # Eden AI's own figure is not passed on; the caller sees this gateway's.
        assert "cost" not in response.json()
        record = await latest(session)
        assert record.cost == Decimal("3.5")
        assert record.cost_source is CostSource.PROVIDER_REPORTED
        assert record.upstream_cost == Decimal(7)
        assert record.upstream_cost_currency == "USD"
        assert record.computed_cost == Decimal(1)

    async def test_streaming_on_the_last_chunk(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        await configure(session, seeded, mode=BillingMode.PROVIDER_REPORTED, plugin="edenai")
        await self._seed_rate(session)
        fake_upstream.set_stream(
            [
                sse({"id": "c", "choices": [{"index": 0, "delta": {"content": "x"}}]}),
                sse({"id": "c", "choices": [], "usage": USAGE, "cost": 7.0}),
                b"data: [DONE]\n\n",
            ]
        )
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": seeded.model.name,
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
            headers=seeded.auth,
        )
        assert response.status_code == 200
        assert '"cost": 7' not in response.text
        record = await latest(session)
        assert record.cost == Decimal("3.5")
        assert record.cost_source is CostSource.PROVIDER_REPORTED

    async def test_the_default_still_bills_our_own_prices(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        await configure(session, seeded, mode=BillingMode.OWN_PRICES, plugin="edenai")
        fake_upstream.set_json(
            {
                "id": "c",
                "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "x"}}],
                "usage": USAGE,
                "cost": 7,
            }
        )
        assert (await ask(client, seeded)).status_code == 200
        record = await latest(session)
        assert record.cost == Decimal(1)
        assert record.cost_source is CostSource.OWN_PRICES

    async def test_absent_falls_back_to_own_prices(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        await configure(session, seeded, mode=BillingMode.PROVIDER_REPORTED, plugin="edenai")
        fake_upstream.set_json(
            {
                "id": "c",
                "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "x"}}],
                "usage": USAGE,
            }
        )
        assert (await ask(client, seeded)).status_code == 200
        record = await latest(session)
        assert record.cost == Decimal(1)
        assert record.cost_source is CostSource.OWN_PRICES_FALLBACK
        assert record.upstream_cost is None
