"""Pystino as an upstream of Pystino (P37).

The upstream's ``GET /v1/models`` is a brochure: it carries each model's kind,
limits, modalities and features, and **no price** (ADR 0081). Discovery used to
read the price-less entries as bare ids, so a model imported with a hand-typed
price arrived with no features at all, and a downstream client then refused
tools for it.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import Seeded
from gateway.models import BillingMode, ModelDef, ModelKind, Provider
from gateway.plugins import registry as plugin_registry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_admin import as_user, make_admin

PYSTINO_LISTING: dict[str, Any] = {
    "object": "list",
    "data": [
        {
            "id": "chat-multimodal",
            "object": "model",
            "created": 1,
            "owned_by": "upstream",
            "context_window": 200000,
            "max_output_tokens": 32000,
            "max_input_tokens": 150000,
            "default_reasoning_effort": "medium",
            "reasoning_efforts": ["low", "medium", "high"],
            "display_name": "Chat (multimodal)",
            "description": "The everyday model.",
            "input_modalities": ["image", "text"],
            "output_modalities": ["text"],
            "supported_features": ["reasoning", "tool_images", "tools"],
            "kind": "chat",
            "decision_forms": [],
            "ocr": None,
            "search": None,
            "local": False,
            "byok": False,
        },
        {
            "id": "embed-small",
            "object": "model",
            "created": 1,
            "owned_by": "upstream",
            "context_window": 8192,
            "input_modalities": ["text"],
            "output_modalities": ["embeddings"],
            "supported_features": [],
            "kind": "embedding",
            "decision_forms": [],
            "local": False,
            "byok": False,
        },
    ],
}


@pytest.fixture
def pystino_listing(app: object) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=PYSTINO_LISTING)

    app.state.control_http = httpx.AsyncClient(  # type: ignore[attr-defined]
        transport=httpx.MockTransport(handler)
    )


class TestPystinoListingIsNotThrownAway:
    async def test_discovery_keeps_features_and_modalities_of_unpriced_models(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        pystino_listing: None,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        body = (
            await client.get("/api/admin/models/discover?provider_id=" + str(seeded.provider.id))
        ).json()
        rows = {row["upstream_model"]: row for row in body["available"]}
        chat = rows["chat-multimodal"]
        assert chat["supported_features"] == ["reasoning", "tool_images", "tools"]
        assert chat["input_modalities"] == ["image", "text"]
        assert chat["output_modalities"] == ["text"]
        assert chat["context_window"] == 200000
        assert chat["max_output_tokens"] == 32000
        assert rows["embed-small"]["kind"] == "embedding"
        assert rows["embed-small"]["output_modalities"] == ["embeddings"]

    async def test_a_manual_price_import_carries_features_and_modalities(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        pystino_listing: None,
        session_factory: async_sessionmaker[AsyncSession],
        session: AsyncSession,
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        response = await client.post(
            "/api/admin/models/import?provider_id=" + str(seeded.provider.id),
            json={
                "models": [
                    {
                        "upstream_model": "chat-multimodal",
                        "manual_price": {"input_per_mtok": "1", "output_per_mtok": "2"},
                    }
                ]
            },
        )
        assert response.status_code == 201, response.text
        model = (
            await session.execute(
                select(ModelDef).where(ModelDef.upstream_model == "chat-multimodal")
            )
        ).scalar_one()
        assert model.supported_features == ["reasoning", "tool_images", "tools"]
        assert model.input_modalities == ["image", "text"]
        assert model.output_modalities == ["text"]
        assert model.kind is ModelKind.CHAT
        assert model.context_window == 200000
        # A Pystino listing says who it is, so its own metadata is read too.
        assert model.display_name == "Chat (multimodal)"
        assert model.description == "The everyday model."
        assert model.default_reasoning_effort == "medium"
        assert model.reasoning_efforts == ["low", "medium", "high"]
        assert model.max_input_tokens == 150000


class TestPystinoPlugin:
    def test_it_is_an_openai_compatible_entry_not_a_new_type(self) -> None:
        plugin = plugin_registry.resolve("pystino")
        assert plugin_registry.protocol_of(plugin) == "openai"
        assert plugin.name == "pystino"

    async def test_a_pystino_provider_reads_the_same(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        pystino_listing: None,
        session_factory: async_sessionmaker[AsyncSession],
        session: AsyncSession,
    ) -> None:
        provider = await session.get(Provider, seeded.provider.id)
        assert provider is not None
        provider.plugin = "pystino"
        await session.commit()
        as_user(app, await make_admin(session_factory, seeded))
        response = await client.post(
            "/api/admin/models/import?provider_id=" + str(seeded.provider.id),
            json={
                "models": [
                    {
                        "upstream_model": "chat-multimodal",
                        "manual_price": {"input_per_mtok": "1", "output_per_mtok": "2"},
                    }
                ]
            },
        )
        assert response.status_code == 201, response.text
        model = (
            await session.execute(
                select(ModelDef).where(ModelDef.upstream_model == "chat-multimodal")
            )
        ).scalar_one()
        assert model.max_input_tokens == 150000
        assert model.supported_features == ["reasoning", "tool_images", "tools"]


class TestNoPriceIsNeededWhenTheOtherGatewayReportsItsCharge:
    """ADR 0145 amendment: the upstream's reported cost is the cost, a price is a fallback."""

    async def _as_pystino(
        self, session: AsyncSession, seeded: Seeded, *, billing: str = "provider_reported"
    ) -> None:
        provider = await session.get(Provider, seeded.provider.id)
        assert provider is not None
        provider.plugin = "pystino"
        provider.billing_mode = BillingMode(billing)
        await session.commit()

    async def test_discovery_offers_the_rows_without_asking_for_a_price(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        pystino_listing: None,
        session_factory: async_sessionmaker[AsyncSession],
        session: AsyncSession,
    ) -> None:
        await self._as_pystino(session, seeded)
        as_user(app, await make_admin(session_factory, seeded))
        body = (
            await client.get("/api/admin/models/discover?provider_id=" + str(seeded.provider.id))
        ).json()
        rows = {row["upstream_model"]: row for row in body["available"]}
        assert rows["chat-multimodal"]["blocked_reason"] is None
        assert rows["chat-multimodal"]["price_source"] == "reported"

    async def test_a_model_imports_without_a_price_and_is_not_flagged_as_needing_one(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        pystino_listing: None,
        session_factory: async_sessionmaker[AsyncSession],
        session: AsyncSession,
    ) -> None:
        await self._as_pystino(session, seeded)
        as_user(app, await make_admin(session_factory, seeded))
        response = await client.post(
            "/api/admin/models/import?provider_id=" + str(seeded.provider.id),
            json={"models": [{"upstream_model": "chat-multimodal"}, {"upstream_model": "nope"}]},
        )
        assert response.status_code == 201, response.text
        done, refused = response.json()["results"]
        assert (done["imported"], done["priced"], done["price_source"]) == (True, False, "reported")
        assert refused["imported"] is False  # an id the listing does not name is still refused
        model = (
            await session.execute(
                select(ModelDef).where(ModelDef.upstream_model == "chat-multimodal")
            )
        ).scalar_one()
        await session.refresh(model, attribute_names=["prices"])
        assert model.prices == []
        assert model.supported_features == ["reasoning", "tool_images", "tools"]
        listed = (
            await client.get("/api/admin/models?provider_id=" + str(seeded.provider.id))
        ).json()
        assert listed["counts"]["chat"]["needs_price"] == 0

    async def test_a_typed_price_still_imports_as_the_fallback(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        pystino_listing: None,
        session_factory: async_sessionmaker[AsyncSession],
        session: AsyncSession,
    ) -> None:
        await self._as_pystino(session, seeded)
        as_user(app, await make_admin(session_factory, seeded))
        response = await client.post(
            "/api/admin/models/import?provider_id=" + str(seeded.provider.id),
            json={
                "models": [
                    {
                        "upstream_model": "chat-multimodal",
                        "manual_price": {"input_per_mtok": "1", "output_per_mtok": "2"},
                    }
                ]
            },
        )
        assert response.json()["results"][0]["priced"] is True

    async def test_another_provider_still_needs_a_price(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        pystino_listing: None,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        response = await client.post(
            "/api/admin/models/import?provider_id=" + str(seeded.provider.id),
            json={"models": [{"upstream_model": "chat-multimodal"}]},
        )
        assert response.json()["results"][0]["imported"] is False

    async def test_a_row_changed_to_speech_is_refused_for_its_missing_price(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        pystino_listing: None,
        session_factory: async_sessionmaker[AsyncSession],
        session: AsyncSession,
    ) -> None:
        """Speech replies carry no charge, so the upstream's report cannot price it."""
        await self._as_pystino(session, seeded)
        as_user(app, await make_admin(session_factory, seeded))
        response = await client.post(
            "/api/admin/models/import?provider_id=" + str(seeded.provider.id),
            json={"models": [{"upstream_model": "chat-multimodal", "kind": "speech"}]},
        )
        result = response.json()["results"][0]
        assert result["imported"] is False
        assert result["reason"] == (
            "the provider lists it without a price: enter a rate per million characters or "
            "an input rate per million tokens to import it as a speech model"
        )


class TestResyncAfterTheUpstreamChanges:
    async def test_a_changed_listing_is_proposed_for_an_existing_model(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        pystino_listing: None,
        session_factory: async_sessionmaker[AsyncSession],
        session: AsyncSession,
    ) -> None:
        provider = await session.get(Provider, seeded.provider.id)
        assert provider is not None
        provider.plugin = "pystino"
        model = ModelDef(
            name="chat-multimodal",
            upstream_model="chat-multimodal",
            provider_id=provider.id,
            context_window=32000,
            max_output_tokens=4096,
            input_modalities=["text"],
            supported_features=["tools"],
            default_reasoning_effort="low",
        )
        session.add(model)
        await session.commit()
        admin = await make_admin(session_factory, seeded)
        as_user(app, admin)
        body = (await client.post(f"/api/admin/models/{model.id}/probe")).json()
        proposal = body["proposal"]
        assert proposal["context_window"] == 200000
        assert proposal["max_output_tokens"] == 32000
        assert proposal["max_input_tokens"] == 150000
        assert proposal["default_reasoning_effort"] == "medium"
        assert proposal["reasoning_efforts"] == ["low", "medium", "high"]
        assert proposal["add_features"] == ["reasoning", "tool_images"]
        assert proposal["input_modalities"] == ["image", "text"]
        # Nothing is written: the administrator confirms in the console.
        await session.refresh(model)
        assert model.context_window == 32000


class TestRecognisedByItsListing:
    async def test_a_provider_naming_no_plugin_is_read_as_a_pystino(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        pystino_listing: None,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """The env-seeded first provider names no plugin, and needs no setting."""
        as_user(app, await make_admin(session_factory, seeded))
        body = (
            await client.get("/api/admin/models/discover?provider_id=" + str(seeded.provider.id))
        ).json()
        rows = {row["upstream_model"]: row for row in body["available"]}
        assert rows["chat-multimodal"]["max_input_tokens"] == 150000

    async def test_another_servers_listing_does_not_lend_its_description(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        session: AsyncSession,
    ) -> None:
        listing = {
            "data": [
                {
                    "id": "other",
                    "description": "a vendor's marketing line",
                    "max_input_tokens": 1000,
                    "supported_features": ["tools"],
                }
            ]
        }
        app.state.control_http = httpx.AsyncClient(  # type: ignore[attr-defined]
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=listing))
        )
        as_user(app, await make_admin(session_factory, seeded))
        response = await client.post(
            "/api/admin/models/import?provider_id=" + str(seeded.provider.id),
            json={
                "models": [
                    {
                        "upstream_model": "other",
                        "manual_price": {"input_per_mtok": "1", "output_per_mtok": "2"},
                    }
                ]
            },
        )
        assert response.status_code == 201, response.text
        model = (
            await session.execute(select(ModelDef).where(ModelDef.upstream_model == "other"))
        ).scalar_one()
        assert model.supported_features == ["tools"]
        assert model.description is None
        assert model.max_input_tokens is None
