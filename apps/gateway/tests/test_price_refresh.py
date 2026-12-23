"""Refreshing a provider's prices from what it publishes now.

Prices are append-only and dated, so the point is what is *not* touched: a rate
that has not changed, a model the provider dropped, and every row already
recorded. The figure written is the provider's own, never a community one.
"""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest
from conftest import Seeded
from gateway.models import ModelDef, ModelKind, ModelPrice, PriceSource, Provider
from gateway.pricing import CataloguePrice, _differs
from gateway.routers.admin_models import _free_prices
from sqlalchemy import select, update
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

    async def test_a_self_hosted_model_without_a_character_rate_is_unchanged(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        session: AsyncSession,
    ) -> None:
        """A chat model has no rate per character: blank and zero are one price."""
        as_user(app, await make_admin(session_factory, seeded))
        zero = Decimal(0)
        async with session_factory() as db:
            await db.execute(
                update(Provider).where(Provider.id == seeded.provider.id).values(plugin="vllm")
            )
            await db.execute(
                update(ModelPrice).values(
                    input_per_mtok=zero,
                    output_per_mtok=zero,
                    cache_read_per_mtok=zero,
                    cache_write_per_mtok=zero,
                    per_image=zero,
                    per_extra_megapixel=zero,
                    per_page=zero,
                    per_minute=zero,
                )
            )
            await db.commit()
        publish(app, [{"id": "upstream/test-model"}])
        url = f"/api/admin/providers/{seeded.provider.id}/price-refresh"

        assert (await client.get(url)).json()["items"][0]["status"] == "unchanged"
        # A zero stored by an earlier import is the same price as a blank.
        async with session_factory() as db:
            await db.execute(update(ModelPrice).values(per_mchar=zero))
            await db.commit()
        assert (await client.get(url)).json()["items"][0]["status"] == "unchanged"


def test_only_a_free_speech_model_gets_a_zero_character_rate() -> None:
    facts = {"voice": {"kind": ModelKind.SPEECH}, "chat": {"kind": ModelKind.CHAT}}
    free = {p.model_id: p.per_mchar for p in _free_prices(["voice", "chat"], facts, "EUR")}
    assert free == {"voice": Decimal(0), "chat": None}


@pytest.mark.parametrize("kind, differs", [(ModelKind.CHAT, False), (ModelKind.SPEECH, True)])
def test_a_blank_character_rate_is_zero_only_outside_speech(kind: ModelKind, differs: bool) -> None:
    zero = Decimal(0)
    existing = ModelPrice(input_per_mtok=zero, output_per_mtok=zero, currency="EUR")
    published = CataloguePrice(
        model_id="m",
        input_per_mtok=zero,
        output_per_mtok=zero,
        currency="EUR",
        per_mchar=zero,
        kind=kind,
    )
    assert _differs(existing, published) is differs
