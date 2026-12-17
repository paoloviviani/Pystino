"""A gateway reports what it charged the caller, and a downstream Pystino bills from it.

ADR 0145 amendment: the upstream Pystino is authoritative for cost. Every response
carries ``usage.cost`` (a number) and ``usage.cost_currency``: the caller's own
charge, the figure on the ledger row. Never the counterparty's cost behind it.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import httpx
from conftest import FakeUpstream, Seeded
from gateway.models import BillingMode, CostSource, FXRate, GroupModelAccess, ModelDef
from gateway.plugins.pystino import PystinoPlugin
from gateway.types import utcnow
from sqlalchemy.ext.asyncio import AsyncSession
from test_billing_modes import ask, completion, configure, latest
from test_embeddings import add_embedding_model, embedding_body


def sse(obj: dict[str, Any]) -> bytes:
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


class TestUpstreamSide:
    """This gateway as the upstream: its charge, and only its charge."""

    async def test_chat_reports_the_ledger_figure(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        # The seeded price is 1/Mtok input: a million prompt tokens is 1.00 EUR.
        fake_upstream.set_json(completion())
        response = await ask(client, seeded)
        assert response.status_code == 200
        usage = response.json()["usage"]
        assert usage["cost"] == 1.0
        assert usage["cost_currency"] == "EUR"
        record = await latest(session)
        assert Decimal(str(usage["cost"])) == record.cost
        assert usage["prompt_tokens"] == 1_000_000  # nothing else in usage moved

    async def test_the_providers_own_cost_is_never_shown(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        await configure(session, seeded, mode=BillingMode.PROVIDER_REPORTED, plugin="cortecs")
        fake_upstream.set_json(completion(cost=999_999))
        body = (await ask(client, seeded)).json()
        assert body["usage"]["cost"] == 0.999999  # what we charged, from their figure
        assert "cost_details" not in body["usage"]
        # And the ledger still holds theirs: the response was scrubbed, not the record.
        record = await latest(session)
        assert record.upstream_cost == Decimal("0.999999")

    async def test_a_melious_billing_object_is_dropped(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        await configure(session, seeded, mode=BillingMode.OWN_PRICES, plugin="melious")
        fake_upstream.set_json(
            completion() | {"billing_cost": {"energy": "2.6", "credits": "0.000262"}}
        )
        body = (await ask(client, seeded)).json()
        assert "billing_cost" not in body
        assert body["usage"]["cost"] == 1.0

    async def test_streaming_reports_it_on_the_usage_chunk(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        fake_upstream.set_stream(
            [
                sse({"id": "c", "choices": [{"index": 0, "delta": {"content": "x"}}]}),
                sse(
                    {
                        "id": "c",
                        "choices": [],
                        "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0},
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
                "stream_options": {"include_usage": True},
                "messages": [{"role": "user", "content": "hi"}],
            },
            headers=seeded.auth,
        )
        frames = [
            json.loads(line[6:])
            for line in response.text.splitlines()
            if line.startswith("data: ") and line != "data: [DONE]"
        ]
        with_usage = [f for f in frames if f.get("usage")]
        assert len(with_usage) == 1
        assert with_usage[0]["usage"]["cost"] == 1.0
        assert with_usage[0]["usage"]["cost_currency"] == "EUR"
        assert all("cost" not in (f.get("usage") or {}) for f in frames if f is not with_usage[0])
        assert Decimal("1") == (await latest(session)).cost

    async def test_a_client_that_did_not_ask_for_usage_is_shown_no_cost(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: FakeUpstream,
    ) -> None:
        fake_upstream.set_stream(
            [
                sse({"id": "c", "choices": [{"index": 0, "delta": {"content": "x"}}]}),
                sse(
                    {
                        "id": "c",
                        "choices": [],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 1},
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
        assert '"cost"' not in response.text

    async def test_embeddings_report_it(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        await add_embedding_model(session, seeded, input_per_mtok="0.10")
        fake_upstream.set_json(embedding_body(prompt_tokens=1_000_000))
        response = await client.post(
            "/v1/embeddings", json={"model": "embed-1", "input": "x"}, headers=seeded.auth
        )
        usage = response.json()["usage"]
        assert (usage["cost"], usage["cost_currency"]) == (0.1, "EUR")
        assert Decimal("0.1") == (await latest(session)).cost

    async def test_a_refusal_reports_nothing(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: FakeUpstream,
    ) -> None:
        fake_upstream.set_json({"error": {"message": "boom"}}, status=500)
        response = await ask(client, seeded)
        assert response.status_code >= 400
        assert "cost" not in response.text

    async def test_an_unpriced_model_reports_nothing(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        model = ModelDef(name="unpriced", upstream_model="u", provider_id=seeded.provider.id)
        session.add(model)
        await session.flush()
        session.add(GroupModelAccess(group_id=seeded.group.id, model_id=model.id))
        await session.commit()
        fake_upstream.set_json(completion())
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "unpriced", "messages": [{"role": "user", "content": "hi"}]},
            headers=seeded.auth,
        )
        assert response.status_code == 200
        assert "cost" not in response.json()["usage"]


class TestReader:
    def test_it_reads_the_figure_and_the_currency(self) -> None:
        cost = PystinoPlugin().read_reported_cost({"cost": 0.25, "cost_currency": "eur"})
        assert cost is not None
        assert (cost.amount, cost.currency, cost.authoritative) == (
            Decimal("0.25"),
            "EUR",
            True,
        )

    def test_a_figure_without_a_currency_is_not_believed(self) -> None:
        plugin = PystinoPlugin()
        for usage in (
            None,
            {},
            {"cost": 1},
            {"cost": 1, "cost_currency": None},
            {"cost": 1, "cost_currency": "credits"},
            {"cost": True, "cost_currency": "EUR"},
            {"cost": -1, "cost_currency": "EUR"},
            {"cost": "abc", "cost_currency": "EUR"},
            {"cost": "NaN", "cost_currency": "EUR"},
        ):
            assert plugin.read_reported_cost(usage) is None

    def test_zero_is_a_charge(self) -> None:
        cost = PystinoPlugin().read_reported_cost({"cost": 0, "cost_currency": "EUR"})
        assert cost is not None and cost.amount == 0


class TestDownstreamSide:
    """This gateway as the downstream: it bills what the upstream says it charged."""

    async def test_bills_the_reported_cost_not_its_own_price(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        await configure(session, seeded, mode=BillingMode.PROVIDER_REPORTED, plugin="pystino")
        body = completion()
        body["usage"] |= {"cost": 0.25, "cost_currency": "EUR"}
        fake_upstream.set_json(body)
        # The typed price (1/Mtok) would say 1.00; the upstream says 0.25 and wins.
        response = await ask(client, seeded)
        assert response.json()["usage"]["cost"] == 0.25  # passed on as our own charge
        record = await latest(session)
        assert record.cost == Decimal("0.25")
        assert record.cost_source is CostSource.PROVIDER_REPORTED
        assert record.upstream_cost == Decimal("0.25")
        assert record.computed_cost == Decimal(1)

    async def test_the_typed_price_is_the_fallback_when_nothing_is_reported(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        await configure(session, seeded, mode=BillingMode.PROVIDER_REPORTED, plugin="pystino")
        fake_upstream.set_json(completion())
        assert (await ask(client, seeded)).status_code == 200
        record = await latest(session)
        assert record.cost == Decimal(1)
        assert record.cost_source is CostSource.OWN_PRICES_FALLBACK

    async def test_another_currency_converts_at_the_days_rate(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        await configure(session, seeded, mode=BillingMode.PROVIDER_REPORTED, plugin="pystino")
        session.add(FXRate(base="USD", quote="EUR", rate=Decimal("0.5"), fetched_at=utcnow()))
        await session.commit()
        body = completion()
        body["usage"] |= {"cost": 7, "cost_currency": "USD"}
        fake_upstream.set_json(body)
        assert (await ask(client, seeded)).status_code == 200
        record = await latest(session)
        assert (record.cost, record.currency) == (Decimal("3.5"), "EUR")
        assert record.cost_source is CostSource.PROVIDER_REPORTED
        assert (record.upstream_cost, record.upstream_cost_currency) == (Decimal(7), "USD")

    async def test_a_model_with_no_price_is_billed_from_the_report(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        await configure(session, seeded, mode=BillingMode.PROVIDER_REPORTED, plugin="pystino")
        model = ModelDef(name="no-price", upstream_model="u", provider_id=seeded.provider.id)
        session.add(model)
        await session.flush()
        session.add(GroupModelAccess(group_id=seeded.group.id, model_id=model.id))
        await session.commit()
        body = completion()
        body["usage"] |= {"cost": 0.4, "cost_currency": "EUR"}
        fake_upstream.set_json(body)
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "no-price", "messages": [{"role": "user", "content": "hi"}]},
            headers=seeded.auth,
        )
        assert response.status_code == 200
        record = await latest(session)
        assert record.cost == Decimal("0.4")
        assert record.cost_source is CostSource.PROVIDER_REPORTED
        assert response.json()["usage"]["cost"] == 0.4
