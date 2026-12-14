"""Melious's ``billing_cost`` is read as the provider-reported cost (EUR credits).

The object sits beside ``usage``, not in it, and on a stream rides the final usage
chunk. Shapes follow https://melious.ai/docs/reference/chat-completions (read
2026-12-14): decimal strings, ``energy`` units and ``credits`` in EUR.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import httpx
from conftest import FakeUpstream, Seeded
from gateway.models import BillingMode, CostSource
from gateway.plugins.melious import MeliousPlugin
from sqlalchemy.ext.asyncio import AsyncSession
from test_billing_modes import ask, configure, latest

BILLING = {"energy": "2.62", "credits": "0.000262", "paid_with": "credits"}


def body(billing: Any = BILLING) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": "c",
        "object": "chat.completion",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "x"}}],
        "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0},
    }
    if billing is not None:
        out["billing_cost"] = billing
    return out


def sse(obj: dict[str, Any]) -> bytes:
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


class TestReader:
    def test_credits_are_euro(self) -> None:
        cost = MeliousPlugin().read_reported_cost({"billing_cost": BILLING})
        assert cost is not None
        assert (cost.amount, cost.currency, cost.authoritative) == (
            Decimal("0.000262"),
            "EUR",
            True,
        )
        assert cost.details["energy"] == "2.62"

    def test_absent_or_unreadable_reports_nothing(self) -> None:
        plugin = MeliousPlugin()
        for usage in (
            None,
            {},
            {"billing_cost": None},
            {"billing_cost": {}},
            {"billing_cost": {"credits": None}},
            {"billing_cost": {"credits": "abc"}},
            {"billing_cost": {"credits": "-1"}},
            {"billing_cost": {"credits": "NaN"}},
            {"billing_cost": {"credits": True}},
        ):
            assert plugin.read_reported_cost(usage) is None

    def test_zero_is_a_charge(self) -> None:
        cost = MeliousPlugin().read_reported_cost({"billing_cost": {"credits": "0"}})
        assert cost is not None and cost.amount == 0


class TestRecorded:
    async def test_non_streaming(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        await configure(session, seeded, mode=BillingMode.PROVIDER_REPORTED, plugin="melious")
        fake_upstream.set_json(body())
        assert (await ask(client, seeded)).status_code == 200
        record = await latest(session)
        assert record.cost == Decimal("0.000262")
        assert record.cost_source is CostSource.PROVIDER_REPORTED
        assert record.upstream_cost == Decimal("0.000262")
        assert record.computed_cost == Decimal(1)

    async def test_streaming_on_the_usage_chunk(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        await configure(session, seeded, mode=BillingMode.PROVIDER_REPORTED, plugin="melious")
        fake_upstream.set_stream(
            [
                sse({"id": "c", "choices": [{"index": 0, "delta": {"content": "x"}}]}),
                sse(
                    {
                        "id": "c",
                        "choices": [],
                        "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0},
                        "billing_cost": BILLING,
                    }
                ),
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
        record = await latest(session)
        assert record.cost == Decimal("0.000262")
        assert record.cost_source is CostSource.PROVIDER_REPORTED

    async def test_absent_falls_back_to_own_prices(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        await configure(session, seeded, mode=BillingMode.PROVIDER_REPORTED, plugin="melious")
        fake_upstream.set_json(body(billing=None))
        assert (await ask(client, seeded)).status_code == 200
        record = await latest(session)
        assert record.cost == Decimal(1)
        assert record.cost_source is CostSource.OWN_PRICES_FALLBACK
        assert record.upstream_cost is None
