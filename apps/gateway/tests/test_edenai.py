"""Eden AI: a vendor entry on the OpenAI-compatible protocol (catalogue + one plugin).

The listings are entries of ``GET /v3/models``, ``/v3/embeddings/models`` and
``/v3/audio/transcriptions/models`` as the public, key-less endpoints answered on
2026-12-03, cut to the fields that matter. The chat answers are what Eden AI
documents (OpenAI shape); none of it was observed with an account key.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import httpx
import pytest
from conftest import FakeUpstream, Seeded
from gateway.catalogue import load_catalogue
from gateway.models import ModelKind, Provider, UsageRecord, UsageSource
from gateway.plugins.base import ProviderKind
from gateway.plugins.registry import resolve
from gateway.pricing import CatalogueUnavailable, kinds_by_id, parse_catalogue
from helpers import chunk, completion_body, sse, usage_only_frame
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

CAPS = {
    "input_modalities": ["text", "image"],
    "output_modalities": ["text"],
    "supports_reasoning": True,
    "supports_function_calling": True,
    "supports_response_schema": True,
}

CHAT_LIST: dict[str, Any] = {
    "object": "list",
    "data": [
        {
            "id": "hy4-flash",
            "object": "model",
            "mode": "chat",
            "context_length": 1048576,
            "max_output_tokens": 64000,
            "capabilities": CAPS,
            "pricing": {
                "input_cost_per_token": 3.5e-08,
                "output_cost_per_token": 1.405e-07,
                "cache_read_input_token_cost": 1.5e-09,
            },
        },
        {
            "id": "~gemini-flash-latest",
            "object": "model",
            "mode": "chat",
            "context_length": None,
            "max_output_tokens": None,
            "capabilities": {"input_modalities": ["text"]},
            "pricing": {"input_cost_per_token": 3e-07, "output_cost_per_token": 2.5e-06},
        },
        # The caller's own routing policy (listed only with an API key): no price.
        {"id": "policy/cheapest", "object": "model", "mode": "chat", "pricing": None},
        # No usable price at all: left out rather than imported as free.
        {"id": "unpriced", "object": "model", "mode": "chat", "pricing": {}},
    ],
}
EMBEDDING_LIST: dict[str, Any] = {
    "object": "list",
    "data": [
        {
            "id": "qwen3-embedding-8b",
            "object": "model",
            "mode": "embedding",
            "context_length": 40960,
            "capabilities": {"output_modalities": ["text", "embeddings"]},
            "pricing": {"input_cost_per_token": 1e-08, "output_cost_per_token": 0.0},
        }
    ],
}
TRANSCRIPTION_LIST: dict[str, Any] = {
    "object": "list",
    "data": [
        {
            "id": "voxtral-mini-transcribe-latest",
            "object": "model",
            "mode": "stt",
            "capabilities": {"input_modalities": ["text"], "output_modalities": ["text"]},
            "pricing": {"input_cost_per_second": 0.0000583333},
        }
    ],
}
LISTS = {
    "/v3/models": CHAT_LIST,
    "/v3/embeddings/models": EMBEDDING_LIST,
    "/v3/audio/transcriptions/models": TRANSCRIPTION_LIST,
}


async def discovered(
    *, fail: frozenset[str] = frozenset(), url: str = "https://api.edenai.run/v3/models"
) -> tuple[dict[str, Any], list[str]]:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path in fail:
            return httpx.Response(500)
        return httpx.Response(200, json=LISTS[request.url.path])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        payload = await resolve("edenai").fetch_catalogue(http, url, "k")  # type: ignore[attr-defined]
    return payload, seen


class TestEntry:
    def test_the_catalogue_entry_loads_with_the_plugin(self) -> None:
        entry = load_catalogue(override_dir=None).entries["edenai"]
        assert entry.plugin == "edenai"
        assert entry.effective_base_url == "https://api.edenai.run/v3"
        assert resolve("edenai").default_base_url == entry.base_url
        # A router: where it is processed is the upstream's, not a place.
        assert entry.region == "various"
        assert entry.retention.status == "various"
        assert entry.retention.zero_data_retention_available is True
        assert entry.sources and all(s.retrieved for s in entry.sources)

    def test_it_makes_no_claim_it_has_no_source_for(self) -> None:
        retention = load_catalogue(override_dir=None).entries["edenai"].retention
        # Eden AI lists some upstreams as able to train on data: it cannot say "no".
        assert retention.trains_on_customer_data is None

    def test_it_is_a_provider_on_the_openai_protocol_with_no_authoritative_cost(self) -> None:
        plugin = resolve("edenai")
        assert plugin.kind is ProviderKind.PROVIDER
        assert plugin.protocol == "openai"  # type: ignore[attr-defined]
        assert plugin.reports_authoritative_cost is False

    def test_it_offers_the_global_and_the_eu_host(self) -> None:
        options = dict(resolve("edenai").base_url_options)  # type: ignore[attr-defined]
        assert list(options) == ["https://api.edenai.run/v3", "https://api.eu.edenai.run/v3"]

    def test_bearer_auth(self) -> None:
        assert dict(resolve("edenai").auth_headers("k")) == {"authorization": "Bearer k"}


class TestDiscovery:
    async def test_each_list_is_asked_for_under_the_base(self) -> None:
        _, seen = await discovered(url="https://api.eu.edenai.run/v3/models")
        assert seen == [
            "https://api.eu.edenai.run/v3/models",
            "https://api.eu.edenai.run/v3/embeddings/models",
            "https://api.eu.edenai.run/v3/audio/transcriptions/models",
        ]

    async def test_per_token_usd_prices_become_per_million(self) -> None:
        payload, _ = await discovered()
        prices, unpriced = parse_catalogue(payload)
        by_id = {p.model_id: p for p in prices}
        flash = by_id["hy4-flash"]
        # 3.5e-08 USD per token is 0.035 per million: reading it as already per
        # million would price the model a million times too low.
        assert (flash.input_per_mtok, flash.output_per_mtok) == (
            Decimal("0.035"),
            Decimal("0.1405"),
        )
        assert flash.cache_read_per_mtok == Decimal("0.0015") and flash.currency == "USD"
        assert by_id["~gemini-flash-latest"].output_per_mtok == Decimal("2.5")
        # Not imported as free, and not reported as a model somebody should find.
        assert "unpriced" not in by_id and "policy/cheapest" not in by_id
        assert unpriced == []

    async def test_limits_modalities_and_features_come_with_each_model(self) -> None:
        payload, _ = await discovered()
        prices, _ = parse_catalogue(payload)
        flash = {p.model_id: p for p in prices}["hy4-flash"]
        assert flash.kind is ModelKind.CHAT
        assert flash.context_window == 1048576 and flash.max_output_tokens == 64000
        assert set(flash.input_modalities) == {"image", "text"}
        assert set(flash.supported_features) == {"tools", "json_mode", "reasoning"}

    async def test_embedding_and_transcription_models_are_their_own_kinds(self) -> None:
        payload, _ = await discovered()
        assert kinds_by_id(payload) == {
            "hy4-flash": ModelKind.CHAT,
            "~gemini-flash-latest": ModelKind.CHAT,
            "qwen3-embedding-8b": ModelKind.EMBEDDING,
            "voxtral-mini-transcribe-latest": ModelKind.TRANSCRIPTION,
        }
        prices, _ = parse_catalogue(payload)
        by_id = {p.model_id: p for p in prices}
        assert by_id["qwen3-embedding-8b"].input_per_mtok == Decimal("0.01")
        assert by_id["qwen3-embedding-8b"].output_per_mtok == 0
        # 0.0000583333 per second.
        assert by_id["voxtral-mini-transcribe-latest"].per_minute == Decimal("0.003499998")

    async def test_a_failing_side_list_leaves_its_models_out(self) -> None:
        payload, _ = await discovered(fail=frozenset({"/v3/embeddings/models"}))
        assert {e["id"] for e in payload["data"]} == {
            "hy4-flash",
            "~gemini-flash-latest",
            "voxtral-mini-transcribe-latest",
        }

    async def test_a_failing_chat_list_fails_the_discovery(self) -> None:
        with pytest.raises(CatalogueUnavailable):
            await discovered(fail=frozenset({"/v3/models"}))


# -- accounting through the gateway against a fake Eden upstream ---------------------


@pytest.fixture
async def edenai_model(session: AsyncSession, seeded: Seeded) -> Seeded:
    await session.execute(
        update(Provider).where(Provider.id == seeded.provider.id).values(plugin="edenai")
    )
    await session.commit()
    return seeded


async def latest_record(session: AsyncSession) -> UsageRecord:
    session.expire_all()
    return (
        (
            await session.execute(
                select(UsageRecord).order_by(UsageRecord.created_at.desc()).limit(1)
            )
        )
        .scalars()
        .one()
    )


def request(seeded: Seeded, **extra: Any) -> dict[str, Any]:
    return {
        "model": seeded.model.name,
        "messages": [{"role": "user", "content": "hi"}],
        **extra,
    }


class TestAccounting:
    """The seeded model is priced 1 per million in and 2 per million out."""

    async def test_a_chat_completion_is_priced_from_the_reported_tokens(
        self,
        client: httpx.AsyncClient,
        session: AsyncSession,
        edenai_model: Seeded,
        fake_upstream: FakeUpstream,
    ) -> None:
        fake_upstream.set_json(
            completion_body(prompt=1_000_000, completion=250_000)
            | {
                "usage": {
                    "prompt_tokens": 1_000_000,
                    "completion_tokens": 250_000,
                    "total_tokens": 1_250_000,
                    "prompt_tokens_details": {"cached_tokens": 0},
                }
            }
        )
        response = await client.post(
            "/v1/chat/completions", json=request(edenai_model), headers=edenai_model.auth
        )
        assert response.status_code == 200, response.text
        # Not asked for usage on a non-streamed call.
        assert "stream_options" not in fake_upstream.last_body
        assert fake_upstream.headers[-1]["authorization"] == "Bearer upstream-key"

        record = await latest_record(session)
        assert record.usage_source is UsageSource.UPSTREAM_EXACT
        assert (record.prompt_tokens, record.completion_tokens) == (1_000_000, 250_000)
        # 1.00 in + 0.50 out; Eden's own figure (if any) is not what is billed.
        assert record.cost == Decimal("1.5")

    async def test_a_streamed_completion_is_asked_for_usage_and_priced(
        self,
        client: httpx.AsyncClient,
        session: AsyncSession,
        edenai_model: Seeded,
        fake_upstream: FakeUpstream,
    ) -> None:
        fake_upstream.set_stream(
            [
                sse(chunk("hel")),
                sse(chunk("lo")),
                sse(chunk(finish_reason="stop")),
                sse(usage_only_frame(2_000_000, 500_000)),
                sse("[DONE]"),
            ]
        )
        response = await client.post(
            "/v1/chat/completions",
            json=request(edenai_model, stream=True),
            headers=edenai_model.auth,
        )
        assert response.status_code == 200, response.text
        # Without this a streamed Eden AI call would record zero tokens.
        assert fake_upstream.last_body["stream_options"] == {"include_usage": True}

        record = await latest_record(session)
        assert record.usage_source is UsageSource.UPSTREAM_EXACT
        assert (record.prompt_tokens, record.completion_tokens) == (2_000_000, 500_000)
        assert record.assistant_text == "hello"
        # 2.00 in + 1.00 out.
        assert record.cost == Decimal("3")
