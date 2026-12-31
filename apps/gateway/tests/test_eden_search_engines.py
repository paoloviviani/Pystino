"""Eden AI search engines as separate search models.

Eden names an engine on every search request and the engines differ in price,
so which one runs is the administrator's decision: each engine is its own
search model, enabled, granted and priced like any other search backend, and
the model — not a ``vendor.engine`` field the caller sends — decides the
engine. These tests hold the properties that carry it: the engine comes from
the model, each engine's price is the one recorded per request, a caller
cannot spend on an engine nobody granted it, Discover offers the six engines
with the prices Eden publishes, and a deployment set up before this keeps
working unchanged.

The listing below is the real ``GET /v3/search/models`` answer (public, no key
needed), fetched 2026-12-05.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from conftest import FakeUpstream, Seeded
from gateway.accounting.cost import TokenCounts
from gateway.models import (
    ApiSurface,
    GroupModelAccess,
    LimitMetric,
    LimitRule,
    LimitScope,
    ModelDef,
    ModelKind,
    PriceSource,
    SearchPrice,
    UsageRecord,
)
from gateway.plugins.edenai_search import PRICE_HINTS, EdenAISearchPlugin
from gateway.quota import to_units
from gateway.routers import _metered
from gateway.routers._metered import ResolvedModel
from gateway.types import utcnow
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import joinedload, selectinload
from test_admin import as_user, make_admin
from test_own_search_metering import principal_and_model
from test_search_surface import add_backend, latest_record
from test_unified_search import set_policy

EDEN_SEARCH_MODELS: dict[str, Any] = {
    "object": "list",
    "data": [
        {
            "id": engine,
            "object": "model",
            "provider": engine,
            "pricing": {
                "price": price,
                "price_unit_quantity": 1,
                "price_unit_type": "credit",
                "currency": "USD",
            },
            "regions": [],
            "zero_data_retention": None,
        }
        for engine, price in [
            ("deepseek", 0.00075),
            ("firecrawl", 0.0038),
            ("linkup", 0.001),
            ("perplexityai", 0.001),
            ("tavily", 0.008),
            ("zai", 0.01),
        ]
    ],
}


def eden_answer(engine: str) -> dict[str, Any]:
    return {
        "id": "1",
        "provider": engine,
        "cost": 0.008,
        "results": [{"title": "T", "url": "https://a", "snippet": "s", "date": None}],
    }


async def add_engine(
    session: AsyncSession, seeded: Seeded, backend: ModelDef, engine: str, *, name: str
) -> ModelDef:
    """Another engine of the same Eden provider, granted to the seeded group."""
    model = ModelDef(
        name=name,
        upstream_model=engine,
        provider_id=backend.provider_id,
        kind=ModelKind.SEARCH,
    )
    session.add(model)
    await session.flush()
    session.add(GroupModelAccess(group_id=seeded.group.id, model_id=model.id))
    await session.commit()
    return model


async def tier_price(session: AsyncSession, engine: str, per_request: str) -> SearchPrice:
    row = SearchPrice(
        backend="edenai_search",
        tier=engine,
        per_request=Decimal(per_request),
        currency="EUR",
        effective_from=utcnow() - timedelta(hours=1),
        source=PriceSource.MANUAL,
    )
    session.add(row)
    await session.commit()
    return row


class TestPlugin:
    plugin = EdenAISearchPlugin()

    def test_the_listing_gives_six_engines_with_their_price_per_request(self) -> None:
        offers = self.plugin.parse_search_models(EDEN_SEARCH_MODELS)
        assert [o.upstream_model for o in offers] == [
            "deepseek",
            "firecrawl",
            "linkup",
            "perplexityai",
            "tavily",
            "zai",
        ]
        assert {o.upstream_model: o.per_request for o in offers} == {
            "deepseek": Decimal("0.00075"),
            "firecrawl": Decimal("0.0038"),
            "linkup": Decimal("0.001"),
            "perplexityai": Decimal("0.001"),
            "tavily": Decimal("0.008"),
            "zai": Decimal("0.01"),
        }
        assert {o.currency for o in offers} == {"USD"}
        assert {o.source for o in offers} == {"provider"}

    def test_the_dated_hints_are_the_listing_the_day_it_was_read(self) -> None:
        listed = {
            o.upstream_model: o.per_request
            for o in self.plugin.parse_search_models(EDEN_SEARCH_MODELS)
        }
        assert listed == PRICE_HINTS

    def test_an_entry_priced_in_another_unit_is_listed_unpriced_not_guessed(self) -> None:
        payload = {
            "data": [
                {"id": "tavily", "pricing": {"price": 8, "price_unit_quantity": 1000}},
                {"id": "zai", "pricing": {"price": "free"}},
                {"id": "linkup"},
                {"id": "someone-new", "pricing": {"price": 1, "price_unit_quantity": 1}},
            ]
        }
        offers = {o.upstream_model: o.per_request for o in self.plugin.parse_search_models(payload)}
        assert offers == {"linkup": None, "tavily": None, "zai": None}

    def test_each_engine_is_priced_at_its_own_tier(self) -> None:
        assert self.plugin.price_tier("tavily") == "tavily"
        assert self.plugin.price_tier("search") == "linkup"
        assert self.plugin.price_tier(None) == "linkup"

    def test_country_is_advertised_only_for_the_engines_that_take_one(self) -> None:
        for engine in ("tavily", "perplexityai", "firecrawl"):
            assert self.plugin.capability_for(engine)[1] == frozenset({"country"})
        for engine in ("linkup", "deepseek", "zai", "search"):
            assert self.plugin.capability_for(engine)[1] == frozenset()
        # Engine is not a vendor field any more.
        assert "engine" not in EdenAISearchPlugin.vendor_fields

    def test_the_passthrough_body_is_pinned_to_the_granted_engine(self) -> None:
        body: dict[str, Any] = {"query": "x"}
        assert self.plugin.pin_passthrough(body, "tavily") is None
        assert body["model"] == "tavily"
        same: dict[str, Any] = {"query": "x", "model": "tavily"}
        assert self.plugin.pin_passthrough(same, "tavily") is None
        other: dict[str, Any] = {"query": "x", "model": "zai"}
        refusal = self.plugin.pin_passthrough(other, "tavily")
        assert refusal is not None
        assert "'tavily'" in refusal
        assert "'zai'" in refusal


class TestTheModelDecidesTheEngine:
    async def test_each_model_sends_its_engine_and_is_priced_at_its_own_rate(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        linkup = await add_backend(session, seeded, plugin="edenai_search")
        linkup.upstream_model = "linkup"
        tavily = await add_engine(session, seeded, linkup, "tavily", name="eden-tavily")
        row_linkup = await tier_price(session, "linkup", "0.001")
        row_tavily = await tier_price(session, "tavily", "0.008")

        for model, engine, row, cost in [
            (linkup, "linkup", row_linkup, "0.001"),
            (tavily, "tavily", row_tavily, "0.008"),
        ]:
            await set_policy(session, seeded.group.id, model)
            fake_upstream.set_json(eden_answer(engine))
            response = await client.post("/v1/search", json={"query": "x"}, headers=seeded.auth)
            assert response.status_code == 200, response.text
            assert fake_upstream.last_body["model"] == engine
            record = await latest_record(session)
            # One backend to the ledger, the engine as its tier, the engine's
            # own price: the figure that makes per-engine spend reportable.
            assert record.own_search_backend == "edenai_search"
            assert record.own_search_tier == engine
            assert record.cost == Decimal(cost)
            assert record.search_price_id == row.id

    async def test_a_named_model_beats_the_groups_policy(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        linkup = await add_backend(session, seeded, plugin="edenai_search")
        linkup.upstream_model = "linkup"
        await add_engine(session, seeded, linkup, "zai", name="eden-zai")
        await set_policy(session, seeded.group.id, linkup)
        fake_upstream.set_json(eden_answer("zai"))
        response = await client.post(
            "/v1/search", json={"query": "x", "model": "eden-zai"}, headers=seeded.auth
        )
        assert response.status_code == 200, response.text
        assert fake_upstream.last_body["model"] == "zai"

    async def test_vendor_engine_no_longer_chooses_and_the_answer_says_so(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        backend = await add_backend(session, seeded, plugin="edenai_search")
        backend.upstream_model = "linkup"
        await set_policy(session, seeded.group.id, backend)
        fake_upstream.set_json(eden_answer("linkup"))
        response = await client.post(
            "/v1/search",
            json={"query": "x", "vendor": {"engine": "zai"}},
            headers=seeded.auth,
        )
        # Ignored with a warning, not a 400: an old client keeps working, on the
        # engine its administrator chose, and is told.
        assert response.status_code == 200, response.text
        assert fake_upstream.last_body["model"] == "linkup"
        warnings = response.json()["warnings"]
        assert len(warnings) == 1
        assert "'engine' is no longer read" in warnings[0]

    async def test_the_reservation_is_made_at_the_engines_price_not_the_backends(
        self,
        app: object,
        seeded: Seeded,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """A cost limit holds the dear engine's price while the call is in
        flight. With a backend-wide 0.001 and a 0.01 tier for zai, reserving
        for a zai search holds 0.01 and for the default 0.001: reserved at the
        backend-wide price, zai would be admitted on a number it then exceeds."""
        linkup = await add_backend(session, seeded, plugin="edenai_search", name="eden-linkup")
        linkup.upstream_model = "linkup"
        zai = await add_engine(session, seeded, linkup, "zai", name="eden-zai")
        session.add(
            SearchPrice(
                backend="edenai_search",
                tier="",
                per_request=Decimal("0.001"),
                currency="EUR",
                effective_from=utcnow() - timedelta(hours=2),
                source=PriceSource.MANUAL,
            )
        )
        await tier_price(session, "zai", "0.01")
        session.add(
            LimitRule(
                name="spend",
                scope=LimitScope.GROUP,
                scope_id=seeded.group.id,
                metric=LimitMetric.COST,
                window_seconds=3600,
                limit_value=Decimal("1"),
            )
        )
        await session.commit()
        state = app.state  # type: ignore[attr-defined]

        async def reserved(model_id: Any, tier: str | None, request_id: str) -> Any:
            async with session_factory() as db:
                principal, _seeded_model = await principal_and_model(db, seeded)
                model = (
                    await db.execute(
                        select(ModelDef)
                        .where(ModelDef.id == model_id)
                        .options(selectinload(ModelDef.prices), joinedload(ModelDef.provider))
                    )
                ).scalar_one()
                metered = await _metered.begin(
                    fx=state.fx,
                    session_factory=session_factory,
                    session=db,
                    principal=principal,
                    settings=state.settings,
                    quota=state.quota_engine,
                    estimator=state.token_estimator,
                    resolved=ResolvedModel(model=model, requested_name=model.name),
                    surface=ApiSurface.SEARCH,
                    request_id=request_id,
                    worst_case=TokenCounts(),
                    worst_case_own_searches=1,
                    search_backend="edenai_search",
                    search_tier=tier,
                )
                assert isinstance(metered, _metered.Metered)
                return metered.reservation.reserved[LimitMetric.COST]

        assert await reserved(zai.id, "zai", "req-eden-zai") == to_units(
            LimitMetric.COST, Decimal("0.01")
        )
        # No tier of its own for linkup: the backend-wide price, as before.
        assert await reserved(linkup.id, "linkup", "req-eden-linkup") == to_units(
            LimitMetric.COST, Decimal("0.001")
        )


class TestOldConfigurationKeepsWorking:
    async def test_the_single_anchor_runs_linkup_at_the_backend_wide_price(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        """Every Eden search provider created before this had one anchor with
        ``upstream_model='search'`` and, perhaps, one backend-wide price. Both
        must keep working with no migration: the anchor runs the default engine
        and, with no price of its own for that engine, the backend-wide price."""
        backend = await add_backend(session, seeded, plugin="edenai_search")
        assert backend.upstream_model == "search"
        session.add(
            SearchPrice(
                backend="edenai_search",
                tier="",
                per_request=Decimal("0.005"),
                currency="EUR",
                effective_from=utcnow() - timedelta(hours=1),
                source=PriceSource.MANUAL,
            )
        )
        await session.commit()
        await set_policy(session, seeded.group.id, backend)
        fake_upstream.set_json(eden_answer("linkup"))

        response = await client.post("/v1/search", json={"query": "x"}, headers=seeded.auth)

        assert response.status_code == 200, response.text
        assert fake_upstream.last_body["model"] == "linkup"
        record = await latest_record(session)
        assert record.cost == Decimal("0.005")
        assert record.own_search_tier == "linkup"

    async def test_a_new_eden_search_provider_starts_on_the_default_engine(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        response = await client.post(
            "/api/admin/providers",
            json={"name": "edenai_search", "plugin": "edenai_search", "kind": "search"},
        )
        assert response.status_code == 201, response.text
        async with session_factory() as session:
            anchor = (
                await session.execute(select(ModelDef).where(ModelDef.name == "edenai_search"))
            ).scalar_one()
        assert anchor.upstream_model == "linkup"
        assert anchor.kind == ModelKind.SEARCH


class TestCards:
    async def test_each_engines_card_states_what_that_engine_takes(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        backend = await add_backend(session, seeded, plugin="edenai_search", name="eden-linkup")
        backend.upstream_model = "linkup"
        await add_engine(session, seeded, backend, "tavily", name="eden-tavily")
        await add_engine(session, seeded, backend, "zai", name="eden-zai")
        response = await client.get("/v1/models?include=search", headers=seeded.auth)
        assert response.status_code == 200, response.text
        cards = {card["id"]: card["search"] for card in response.json()["data"]}
        options = ["exclude_domains", "include_domains"]
        assert cards["eden-linkup"] == {
            "unified": True,
            "default": False,
            "options": options,
            "vendor_fields": [],
        }
        assert cards["eden-tavily"] == {
            "unified": True,
            "default": False,
            "options": options,
            "vendor_fields": ["country"],
        }
        assert cards["eden-zai"] == {
            "unified": True,
            "default": False,
            "options": options,
            "vendor_fields": [],
        }


class TestPassthroughStaysOnTheGrantedEngine:
    async def test_a_body_without_an_engine_runs_the_granted_one(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        backend = await add_backend(session, seeded, plugin="edenai_search", name="eden-tavily")
        backend.upstream_model = "tavily"
        await session.commit()
        fake_upstream.set_json(eden_answer("tavily"))
        response = await client.post(
            "/v1/search/eden-tavily", json={"query": "x"}, headers=seeded.auth
        )
        assert response.status_code == 200, response.text
        assert fake_upstream.last_body["model"] == "tavily"

    async def test_another_engine_in_the_body_is_refused_not_forwarded(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        backend = await add_backend(session, seeded, plugin="edenai_search", name="eden-tavily")
        backend.upstream_model = "tavily"
        await session.commit()
        fake_upstream.set_json(eden_answer("zai"))
        response = await client.post(
            "/v1/search/eden-tavily",
            json={"query": "x", "model": "zai"},
            headers=seeded.auth,
        )
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "search_engine_not_granted"
        assert fake_upstream.bodies == []


@pytest.fixture
def eden_listing(app: Any) -> list[httpx.Request]:
    """Eden's public search model list, answered to the control-plane client."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.path.endswith("/search/models"), request.url
        return httpx.Response(200, json=EDEN_SEARCH_MODELS)

    app.state.control_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return seen


async def eden_provider(client: httpx.AsyncClient) -> str:
    response = await client.post(
        "/api/admin/providers",
        json={"name": "edenai_search", "plugin": "edenai_search", "kind": "search"},
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


class TestDiscoveryOffersTheEngines:
    async def test_discovery_lists_the_other_five_with_their_prices(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        eden_listing: list[httpx.Request],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        provider_id = await eden_provider(client)
        body = (await client.get(f"/api/admin/models/discover?provider_id={provider_id}")).json()

        assert body["provider_model_count"] == 6
        rows = {row["upstream_model"]: row for row in body["available"]}
        # The provider's own first model is the default engine, so six engines
        # are offered minus the one already there.
        assert set(rows) == {"deepseek", "firecrawl", "perplexityai", "tavily", "zai"}
        tavily = rows["tavily"]
        assert tavily["kind"] == "search"
        assert Decimal(tavily["per_search"]) == Decimal("0.008")
        assert tavily["currency"] == "USD"
        assert tavily["price_source"] == "provider"
        assert tavily["suggested_name"] == "edenai_search-tavily"
        assert tavily["blocked_reason"] is None
        assert [row["upstream_model"] for row in body["catalogued"]] == ["linkup"]
        assert body["missing_upstream"] == []

    async def test_the_legacy_anchor_counts_as_the_default_engine(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        eden_listing: list[httpx.Request],
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        backend = await add_backend(session, seeded, plugin="edenai_search")
        assert backend.upstream_model == "search"
        as_user(app, await make_admin(session_factory, seeded))
        body = (
            await client.get(f"/api/admin/models/discover?provider_id={backend.provider_id}")
        ).json()
        assert "linkup" not in {row["upstream_model"] for row in body["available"]}
        assert len(body["available"]) == 5

    async def test_an_unreadable_list_falls_back_to_the_dated_hints_and_says_so(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        app.state.control_http = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(503))
        )
        as_user(app, await make_admin(session_factory, seeded))
        provider_id = await eden_provider(client)
        body = (await client.get(f"/api/admin/models/discover?provider_id={provider_id}")).json()
        assert len(body["available"]) == 5
        tavily = next(r for r in body["available"] if r["upstream_model"] == "tavily")
        assert Decimal(tavily["per_search"]) == PRICE_HINTS["tavily"]
        assert tavily["price_source"] == "hint"
        assert "dated hints" in body["warnings"][0]


class TestImportingEngines:
    async def test_import_creates_the_models_and_their_per_request_prices(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        eden_listing: list[httpx.Request],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        provider_id = await eden_provider(client)
        response = await client.post(
            f"/api/admin/models/import?provider_id={provider_id}",
            json={"models": [{"upstream_model": "tavily"}, {"upstream_model": "zai"}]},
        )
        assert response.status_code == 201, response.text
        results = {r["upstream_model"]: r for r in response.json()["results"]}
        assert results["tavily"]["imported"] is True
        assert results["tavily"]["priced"] is True
        assert results["tavily"]["name"] == "edenai_search-tavily"

        async with session_factory() as session:
            models = (
                (await session.execute(select(ModelDef).where(ModelDef.kind == ModelKind.SEARCH)))
                .scalars()
                .all()
            )
            assert {m.upstream_model for m in models} == {"linkup", "tavily", "zai"}
            prices = {
                p.tier: p
                for p in (await session.execute(select(SearchPrice))).scalars().all()
                if p.backend == "edenai_search"
            }
            assert set(prices) == {"tavily", "zai"}
            assert prices["tavily"].per_request == Decimal("0.008")
            assert prices["tavily"].currency == "USD"
            assert prices["tavily"].source == PriceSource.CATALOGUE
            # Access is never granted by an import.
            tavily = next(m for m in models if m.upstream_model == "tavily")
            grants = (
                (
                    await session.execute(
                        select(GroupModelAccess).where(GroupModelAccess.model_id == tavily.id)
                    )
                )
                .scalars()
                .all()
            )
            assert grants == []

    async def test_a_price_an_administrator_already_set_is_kept(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        eden_listing: list[httpx.Request],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        provider_id = await eden_provider(client)
        async with session_factory() as session:
            await tier_price(session, "tavily", "0.02")
        response = await client.post(
            f"/api/admin/models/import?provider_id={provider_id}",
            json={"models": [{"upstream_model": "tavily"}]},
        )
        result = response.json()["results"][0]
        assert result["imported"] is True
        assert "already set" in result["reason"]
        async with session_factory() as session:
            rows = (
                (await session.execute(select(SearchPrice).where(SearchPrice.tier == "tavily")))
                .scalars()
                .all()
            )
        assert [r.per_request for r in rows] == [Decimal("0.02")]

    async def test_an_engine_already_there_or_not_offered_is_refused_per_item(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        eden_listing: list[httpx.Request],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        provider_id = await eden_provider(client)
        response = await client.post(
            f"/api/admin/models/import?provider_id={provider_id}",
            json={
                "models": [
                    {"upstream_model": "linkup"},
                    {"upstream_model": "bing"},
                    {"upstream_model": "zai"},
                ]
            },
        )
        results = {r["upstream_model"]: r for r in response.json()["results"]}
        assert results["linkup"]["reason"] == "already in the catalogue"
        assert results["bing"]["reason"] == "not offered by the provider"
        assert results["zai"]["imported"] is True

    async def test_an_imported_engine_serves_once_granted_and_is_billed_at_its_price(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        eden_listing: list[httpx.Request],
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        fake_upstream: FakeUpstream,
    ) -> None:
        """End to end: import, grant, search, and the ledger says which engine
        and what it cost (USD converted at admission, as every USD price is)."""
        from gateway.models import FXRate

        # Seeded, not fetched: 1 USD = 0.5 EUR exactly, and no network.
        session.add(FXRate(base="USD", quote="EUR", rate=Decimal("0.5"), fetched_at=utcnow()))
        await session.commit()
        as_user(app, await make_admin(session_factory, seeded))
        provider_id = await eden_provider(client)
        await client.post(
            f"/api/admin/models/import?provider_id={provider_id}",
            json={"models": [{"upstream_model": "tavily"}]},
        )
        tavily = (
            await session.execute(select(ModelDef).where(ModelDef.upstream_model == "tavily"))
        ).scalar_one()
        session.add(GroupModelAccess(group_id=seeded.group.id, model_id=tavily.id))
        await session.commit()
        fake_upstream.set_json(eden_answer("tavily"))
        response = await client.post(
            "/v1/search",
            json={"query": "x", "model": "edenai_search-tavily"},
            headers=seeded.auth,
        )
        assert response.status_code == 200, response.text
        record = (
            (await session.execute(select(UsageRecord).order_by(UsageRecord.created_at.desc())))
            .scalars()
            .first()
        )
        assert record is not None
        assert record.own_search_tier == "tavily"
        assert record.cost_native == Decimal("0.008")
        assert record.cost_currency == "USD"
        assert record.cost == Decimal("0.004")
        assert record.search_price_id is not None
