"""Refreshing a provider's prices from what it publishes now.

Prices are append-only and dated, so the point is what is *not* touched: a rate
that has not changed, a model the provider dropped, and every row already
recorded. The figure written is the provider's own, never a community one.
"""

from __future__ import annotations

from decimal import Decimal

import httpx
from conftest import Seeded
from gateway.models import ModelDef, ModelPrice, PriceSource
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_admin import as_user, make_admin


def publish(app: object, entries: list[dict[str, object]]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": entries})

    app.state.control_http = httpx.AsyncClient(  # type: ignore[attr-defined]
        transport=httpx.MockTransport(handler)
    )


def entry(model: str, input_: str, output: str) -> dict[str, object]:
    return {
        "id": model,
        "pricing": {"input_token": input_, "output_token": output, "currency": "EUR"},
    }


class TestPriceRefresh:
    async def test_a_changed_rate_is_previewed_then_appended(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        session: AsyncSession,
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        publish(app, [entry("upstream/test-model", "1.5", "2")])
        url = f"/api/admin/providers/{seeded.provider.id}/price-refresh"

        preview = (await client.get(url)).json()
        (item,) = preview["items"]
        assert item["status"] == "changed"
        assert Decimal(item["current"]["input_per_mtok"]) == Decimal("1")
        assert Decimal(item["new"]["input_per_mtok"]) == Decimal("1.5")
        assert preview["applied"] == 0
        # A preview writes nothing.
        rows = (await session.execute(select(ModelPrice))).scalars().all()
        assert len(rows) == 1

        applied = await client.post(url, json={})
        assert applied.status_code == 200, applied.text
        assert applied.json()["applied"] == 1
        await session.rollback()
        rows = (
            (await session.execute(select(ModelPrice).order_by(ModelPrice.effective_from)))
            .scalars()
            .all()
        )
        # The old row stays as it was; a new one is appended, from the catalogue.
        assert [row.input_per_mtok for row in rows] == [Decimal("1"), Decimal("1.5")]
        assert rows[-1].source is PriceSource.CATALOGUE

        again = (await client.get(url)).json()
        assert again["items"][0]["status"] == "unchanged"

    async def test_an_unchanged_rate_is_left_alone(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        session: AsyncSession,
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        publish(app, [entry("upstream/test-model", "1.00", "2.0")])
        url = f"/api/admin/providers/{seeded.provider.id}/price-refresh"

        assert (await client.get(url)).json()["items"][0]["status"] == "unchanged"
        assert (await client.post(url, json={})).json()["applied"] == 0
        assert len((await session.execute(select(ModelPrice))).scalars().all()) == 1

    async def test_a_model_the_provider_dropped_is_reported_and_untouched(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        session: AsyncSession,
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        publish(app, [entry("vendor/something-else", "9", "9")])
        url = f"/api/admin/providers/{seeded.provider.id}/price-refresh"

        assert (await client.get(url)).json()["items"][0]["status"] == "not_listed"
        assert (await client.post(url, json={})).json()["applied"] == 0
        assert len((await session.execute(select(ModelPrice))).scalars().all()) == 1

    async def test_only_the_named_models_are_refreshed(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        session: AsyncSession,
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        async with session_factory() as db:
            other = ModelDef(
                name="other-model",
                upstream_model="upstream/other",
                provider_id=seeded.provider.id,
            )
            db.add(other)
            await db.flush()
            db.add(
                ModelPrice(
                    model_id=other.id,
                    input_per_mtok=Decimal("5"),
                    output_per_mtok=Decimal("5"),
                    currency="EUR",
                )
            )
            await db.commit()
            other_id = other.id
        publish(
            app,
            [entry("upstream/test-model", "2", "3"), entry("upstream/other", "6", "6")],
        )
        url = f"/api/admin/providers/{seeded.provider.id}/price-refresh"

        answer = await client.post(url, json={"model_ids": [str(other_id)]})
        assert answer.json()["applied"] == 1
        statuses = {i["name"]: i["status"] for i in answer.json()["items"]}
        assert statuses == {"other-model": "unchanged", "test-model": "changed"}
