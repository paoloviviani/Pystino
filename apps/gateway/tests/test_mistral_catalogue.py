"""Discovery against Mistral's own model list.

The fixture is **built from Mistral's documentation**, not recorded: the fields
and defaults of ``BaseModelCard`` / ``ModelCapabilities`` in
https://docs.mistral.ai/openapi.yaml (read 2026-12-26). Which model has which
capability is illustrative.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import httpx
import pytest
from conftest import Seeded
from gateway.models import ModelDef, ModelKind, ModelPrice, PriceSource, Provider
from gateway.plugins.registry import resolve
from gateway.pricing import CatalogueUnavailable
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_admin import as_user, make_admin

_CAPABILITIES = (
    "completion_chat",
    "function_calling",
    "reasoning",
    "completion_fim",
    "fine_tuning",
    "vision",
    "ocr",
    "classification",
    "moderation",
    "embedding",
    "audio",
    "audio_transcription",
    "audio_transcription_realtime",
    "audio_speech",
    "unified_resources",
)


def card(model_id: str, *can: str, context: int = 32768, **extra: Any) -> dict[str, Any]:
    """One ``BaseModelCard`` with every documented field present."""
    assert set(can) <= set(_CAPABILITIES)
    return {
        "id": model_id,
        "object": "model",
        "created": 1766700000,
        "owned_by": "mistralai",
        "capabilities": {name: name in can for name in _CAPABILITIES},
        "name": model_id,
        "description": "A model",
        "max_context_length": context,
        "aliases": [],
        "deprecation": None,
        "deprecation_replacement_model": None,
        "default_model_temperature": 0.3,
        "internal": False,
        "billing_model_name": None,
        "type": "base",
        "audio_transcription_capabilities": None,
        "audio_speech_capabilities": None,
        "released_at": None,
        **extra,
    }


CHAT = ("completion_chat", "function_calling")
LISTING = {
    "object": "list",
    "data": [
        card(
            "mistral-large-latest",
            *CHAT,
            "vision",
            "reasoning",
            context=1048576,
            aliases=["mistral-large-4", "mistral-large-4-0"],
        ),
        card("mistral-medium-3-5", *CHAT, "vision", "reasoning", context=262144),
        card("future-reasoner", *CHAT, "reasoning"),
        card("mistral-5-nano", *CHAT, "vision", "reasoning", context=1048576),
        card("codestral-2508", *CHAT, "completion_fim", context=256000),
        card("voxtral-small-2507", *CHAT, "audio", "audio_transcription"),
        card("mistral-embed", "embedding", context=8192),
        card("other-embed", "embedding", context=8192),
        card("mistral-ocr-4-1", "ocr", "vision"),
        card("voxtral-mini-transcribe-3", "audio_transcription"),
        card("voxtral-mini-transcribe-realtime-3-0", "audio_transcription_realtime"),
        card("voxtral-mini-tts-3-0", "audio_speech"),
        card("mistral-moderation-2603", "moderation", "classification"),
    ],
}

#: The community file's shape for these: the key carries the provider's tag.
COMMUNITY = {
    "mistral/mistral-medium-3-5": {
        "litellm_provider": "mistral",
        "mode": "chat",
        "input_cost_per_token": 1.5e-06,
        "output_cost_per_token": 7.5e-06,
        "max_input_tokens": 1000,
    },
    "mistral/other-embed": {
        "litellm_provider": "mistral",
        "mode": "embedding",
        "input_cost_per_token": 1e-07,
    },
    # Text token rates only; Mistral bills its audio per minute on top.
    "mistral/voxtral-small-2507": {
        "litellm_provider": "mistral",
        "mode": "chat",
        "input_cost_per_token": 1e-07,
        "output_cost_per_token": 3e-07,
    },
    # Token rates on what the provider says is speech to text.
    "mistral/voxtral-mini-transcribe-3": {
        "litellm_provider": "mistral",
        "mode": "audio_transcription",
        "input_cost_per_token": 0.0,
        "output_cost_per_token": 0.0,
    },
}


@pytest.fixture
async def mistral(
    app: Any, seeded: Seeded, session_factory: async_sessionmaker[AsyncSession]
) -> str:
    """The seeded provider as a Mistral one; returns its discovery query."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "models.dev":
            return httpx.Response(200, json={"other": {"models": {}}})
        return httpx.Response(200, json=COMMUNITY if "litellm" in str(request.url) else LISTING)

    app.state.control_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with session_factory() as db:
        provider = await db.get(Provider, seeded.provider.id)
        assert provider is not None
        provider.plugin = "mistral"
        await db.commit()
    as_user(app, await make_admin(session_factory, seeded))
    return f"?provider_id={seeded.provider.id}"


async def discover(client: httpx.AsyncClient, query: str) -> dict[str, dict[str, Any]]:
    response = await client.get(f"/api/admin/models/discover{query}")
    assert response.status_code == 200, response.text
    return {row["upstream_model"]: row for row in response.json()["available"]}


async def test_discovery_shows_what_mistral_says(client: httpx.AsyncClient, mistral: str) -> None:
    rows = await discover(client, mistral)

    large = rows["mistral-large-latest"]
    assert large["kind"] == "chat"
    assert large["context_window"] == 1048576
    assert large["input_modalities"] == ["image", "text"]
    assert large["output_modalities"] == ["text"]
    assert set(large["supported_features"]) == {"tools", "reasoning", "tool_images"}
    # From the dated hints, found through the entry's aliases.
    assert large["price_source"] == "hint"
    assert large["currency"] == "USD"
    assert float(large["input_per_mtok"]) == 0.7
    assert float(large["output_per_mtok"]) == 2.1
    assert float(large["cache_read_per_mtok"]) == 0.07
    # No price of its own on Mistral's page: offered, and never free.
    assert rows["mistral-medium-3-5"]["price_source"] is None
    assert rows["voxtral-small-2507"]["price_source"] is None
    assert float(rows["mistral-ocr-4-1"]["per_page"]) == 0.004
    assert float(rows["voxtral-mini-transcribe-realtime-3-0"]["per_minute"]) == 0.008
    assert float(rows["voxtral-mini-tts-3-0"]["per_mchar"]) == 13

    assert rows["codestral-2508"]["supported_features"] == ["tools"]
    assert rows["codestral-2508"]["input_modalities"] == ["text"]
    assert rows["mistral-embed"]["context_window"] == 8192
    # A chat model that also transcribes stays on the chat route.
    assert rows["voxtral-small-2507"]["input_modalities"] == ["audio", "text"]
    assert {name: row["kind"] for name, row in rows.items()} == {
        "mistral-large-latest": "chat",
        "mistral-medium-3-5": "chat",
        "future-reasoner": "chat",
        "mistral-5-nano": "chat",
        "codestral-2508": "chat",
        "voxtral-small-2507": "chat",
        "mistral-embed": "embedding",
        "other-embed": "embedding",
        "mistral-ocr-4-1": "ocr",
        "voxtral-mini-transcribe-3": "transcription",
        "voxtral-mini-transcribe-realtime-3-0": "transcription",
        "voxtral-mini-tts-3-0": "speech",
        # No moderation model: nothing here can call it.
    }
    # Not the schema's 32768 default, which says nothing about these.
    assert rows["mistral-ocr-4-1"]["context_window"] is None


async def test_the_community_fill_prices_mistral_and_keeps_its_facts(
    client: httpx.AsyncClient, mistral: str
) -> None:
    rows = await discover(client, f"{mistral}&fill_missing_prices=true")

    medium = rows["mistral-medium-3-5"]
    assert medium["price_source"] == "community"
    assert float(medium["input_per_mtok"]) == 1.5
    # Mistral's figure, not the community file's.
    assert medium["context_window"] == 262144
    assert "tools" in medium["supported_features"]
    assert "image" in medium["input_modalities"]
    # Mistral's own price page before the community file.
    assert rows["mistral-large-latest"]["price_source"] == "hint"

    embed = rows["other-embed"]
    assert (embed["kind"], embed["price_source"]) == ("embedding", "community")
    assert float(embed["output_per_mtok"]) == 0

    # Token rates are no price for a transcription model: it would be free.
    assert rows["voxtral-mini-transcribe-3"]["price_source"] is None
    assert rows["voxtral-mini-transcribe-3"]["kind"] == "transcription"
    # Nor is a price that leaves out the audio.
    assert rows["voxtral-small-2507"]["price_source"] is None


async def test_a_page_rate_never_prices_a_chat_model(
    app: Any, client: httpx.AsyncClient, mistral: str
) -> None:
    """The route it would be called on meters no pages: it would be free."""
    listing = {
        "data": [
            card("mistral-ocr-4-1", "completion_chat", "ocr"),
            # Says nothing about itself: the rate's unit does.
            {"id": "mistral-ocr-2512"},
        ]
    }
    app.state.control_http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=listing))
    )
    rows = await discover(client, mistral)
    assert {name: (row["kind"], row["price_source"]) for name, row in rows.items()} == {
        "mistral-ocr-4-1": ("chat", None),
        "mistral-ocr-2512": ("ocr", "hint"),
    }


async def test_an_import_stores_the_details_and_the_documented_efforts(
    client: httpx.AsyncClient, mistral: str, session: AsyncSession
) -> None:
    # Typed for all; the ones with a hint keep the hint.
    typed = {"input_per_mtok": "1", "output_per_mtok": "2"}
    response = await client.post(
        f"/api/admin/models/import{mistral}",
        json={
            "models": [
                {"upstream_model": name, "manual_price": typed}
                for name in (
                    "mistral-large-latest",
                    "mistral-medium-3-5",
                    "mistral-5-nano",
                    "future-reasoner",
                )
            ]
        },
    )
    assert response.status_code == 201, response.text
    assert all(result["imported"] for result in response.json()["results"])

    found = {
        model.upstream_model: model
        for model in (await session.execute(select(ModelDef))).scalars().all()
    }
    large = found["mistral-large-latest"]
    assert large.kind is ModelKind.CHAT
    assert large.context_window == 1048576
    assert "image" in large.input_modalities
    # By its aliases: the id itself is not one Mistral documents levels for.
    assert large.reasoning_efforts == ["low", "medium", "high"]
    # What Mistral does without one is its own default, so none is imposed.
    assert large.default_reasoning_effort is None
    assert found["mistral-medium-3-5"].reasoning_efforts == ["none", "high"]
    assert "reasoning" in found["mistral-medium-3-5"].supported_features
    assert found["mistral-5-nano"].reasoning_efforts == ["low", "high", "max"]
    # Reasons, with no published levels: unknown, not guessed.
    assert "reasoning" in found["future-reasoner"].supported_features
    assert found["future-reasoner"].reasoning_efforts is None


async def test_the_eu_endpoint_is_priced_at_its_upcharge(
    client: httpx.AsyncClient,
    mistral: str,
    seeded: Seeded,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1.1 times list price per token, on hints and on the community fill."""
    async with session_factory() as db:
        provider = await db.get(Provider, seeded.provider.id)
        assert provider is not None
        provider.base_url = "https://api.eu.mistral.ai/v1"
        await db.commit()
    rows = await discover(client, f"{mistral}&fill_missing_prices=true")
    assert float(rows["mistral-medium-3-5"]["input_per_mtok"]) == 1.65
    # The upcharge is on tokens.
    assert float(rows["mistral-ocr-4-1"]["per_page"]) == 0.004

    response = await client.post(
        f"/api/admin/models/import{mistral}",
        json={"models": [{"upstream_model": "mistral-large-latest"}]},
    )
    assert response.json()["results"][0]["imported"] is True, response.text
    model = (
        await session.execute(
            select(ModelDef).where(ModelDef.upstream_model == "mistral-large-latest")
        )
    ).scalar_one()
    price = (
        await session.execute(select(ModelPrice).where(ModelPrice.model_id == model.id))
    ).scalar_one()
    assert model.context_window == 1048576
    assert model.reasoning_efforts == ["low", "medium", "high"]
    assert price.source is PriceSource.HINT
    assert price.currency == "USD"
    assert price.input_per_mtok == Decimal("0.77")
    assert price.output_per_mtok == Decimal("2.31")
    assert price.cache_read_per_mtok == Decimal("0.077")


async def _entries(payload: Any) -> list[dict[str, Any]]:
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    async with httpx.AsyncClient(transport=transport) as http:
        body = await resolve("mistral").fetch_catalogue(http, "https://m/v1/models", "k")  # type: ignore[attr-defined]
    return list(body["data"])


async def test_an_entry_without_capabilities_claims_nothing() -> None:
    (entry,) = await _entries({"data": [{"id": "new", "max_context_length": 5}]})
    assert entry == {"id": "new", "context_length": 5}


async def test_aliases_that_disagree_give_no_efforts() -> None:
    listed = card("x", *CHAT, "reasoning", aliases=["mistral-large-4-0", "mistral-small-2603"])
    (entry,) = await _entries({"data": [listed]})
    assert "reasoning_efforts" not in entry


async def test_an_alias_row_is_read_by_the_name_it_stands_for() -> None:
    alias = card("mistral-small-latest", *CHAT, "reasoning", name="mistral-small-2603")
    (entry,) = await _entries({"data": [alias]})
    assert entry["reasoning_efforts"] == ["none", "high"]
    assert entry["aliases"] == ["mistral-small-2603"]


async def test_a_model_listed_as_not_reasoning_gets_no_efforts() -> None:
    (entry,) = await _entries({"data": [card("mistral-small-2603", *CHAT)]})
    assert "reasoning_efforts" not in entry
    assert entry["supported_features"] == ["tools"]


async def test_an_answer_that_is_no_list_is_an_error() -> None:
    with pytest.raises(CatalogueUnavailable):
        await _entries({"detail": "no"})
