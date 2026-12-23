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


def endpoint(model_id: str, **fields: Any) -> dict[str, Any]:
    return {"id": model_id, "object": "model", "capabilities": CAPS, **fields}


# One routable name with two endpoints at different prices, the way GET /v3/models
# nests them. The group's own ``pricing`` is the cheapest endpoint's.
FLASH_CHEAP = endpoint(
    "tencent/hy4-flash",
    context_length=1000000,
    max_output_tokens=64000,
    pricing={
        "input_cost_per_token": 3.5e-08,
        "output_cost_per_token": 1.405e-07,
        "cache_read_input_token_cost": 1.5e-09,
    },
)
FLASH_DEAR = endpoint(
    "deepinfra/tencent/Hy4-flash",
    context_length=104857,
    max_output_tokens=None,
    capabilities={**CAPS, "supports_reasoning": False, "input_modalities": ["text"]},
    pricing={
        "input_cost_per_token": 1e-07,
        "output_cost_per_token": 3e-07,
        "cache_read_input_token_cost": 1e-08,
    },
)
CHAT_LIST: dict[str, Any] = {
    "object": "list",
    "data": [
        {
            "id": "hy4-flash",
            "object": "model",
            "mode": "chat",
            "pricing": FLASH_CHEAP["pricing"],
            "endpoints": [FLASH_CHEAP, FLASH_DEAR],
        },
        {
            "id": "~gemini-flash-latest",
            "object": "model",
            "mode": "chat",
            "alias_of": "gemini-4-hydrogen",
            "pricing": {"input_cost_per_token": 3e-07, "output_cost_per_token": 2.5e-06},
            "endpoints": [
                endpoint(
                    "google/gemini-4-hydrogen",
                    pricing={"input_cost_per_token": 3e-07, "output_cost_per_token": 2.5e-06},
                )
            ],
        },
        # The caller's own routing policy (listed only with an API key): no endpoints.
        {"id": "policy/cheapest", "object": "model", "mode": "chat", "endpoints": []},
        # No usable price at all: left out rather than imported as free.
        {
            "id": "unpriced",
            "object": "model",
            "mode": "chat",
            "endpoints": [endpoint("acme/unpriced", pricing={})],
        },
    ],
}
EMBEDDING_ENDPOINT = {
    "id": "nebius/Qwen/Qwen3-Embedding-8B",
    "object": "model",
    "context_length": 40960,
    "capabilities": {"output_modalities": ["text", "embeddings"]},
    "pricing": {"input_cost_per_token": 1e-08, "output_cost_per_token": 0.0},
}
EMBEDDING_LIST: dict[str, Any] = {
    "object": "list",
    "data": [
        {
            "id": "qwen3-embedding-8b",
            "object": "model",
            "mode": "embedding",
            "pricing": EMBEDDING_ENDPOINT["pricing"],
            "endpoints": [EMBEDDING_ENDPOINT],
        }
    ],
}
TRANSCRIPTION_ENDPOINT = {
    "id": "mistral/voxtral-mini-transcribe-latest",
    "object": "model",
    "capabilities": {"input_modalities": ["text"], "output_modalities": ["text"]},
    "pricing": {"input_cost_per_second": 0.0000583333},
}
TRANSCRIPTION_LIST: dict[str, Any] = {
    "object": "list",
    "data": [
        {
            "id": "voxtral-mini-transcribe-latest",
            "object": "model",
            "mode": "stt",
            "pricing": TRANSCRIPTION_ENDPOINT["pricing"],
            "endpoints": [TRANSCRIPTION_ENDPOINT],
        }
    ],
}
# As GET /v3/audio/speech/models answers (2026-12-23): most models price per
# character, the Gemini ones per token with audio output.
SPEECH_TTS = {
    "id": "openai/tts-1",
    "object": "model",
    "max_input_tokens": None,
    "capabilities": {"input_modalities": ["text"], "output_modalities": ["text"]},
    "pricing": {"input_cost_per_character": 0.000015},
}
SPEECH_GEMINI = {
    "id": "google/gemini-tts",
    "object": "model",
    "capabilities": {"input_modalities": ["text"], "output_modalities": ["audio"]},
    "pricing": {
        "input_cost_per_token": 5e-07,
        "output_cost_per_token": 1e-05,
        "output_cost_per_audio_token": 1e-05,
    },
}
SPEECH_LIST: dict[str, Any] = {
    "object": "list",
    "data": [
        {"id": "tts-1", "object": "model", "endpoints": [SPEECH_TTS]},
        {"id": "gemini-tts", "object": "model", "endpoints": [SPEECH_GEMINI]},
    ],
}
LISTS = {
    "/v3/audio/speech/models": SPEECH_LIST,
    "/v3/models": CHAT_LIST,
    "/v3/embeddings/models": EMBEDDING_LIST,
    "/v3/audio/transcriptions/models": TRANSCRIPTION_LIST,
    # Decisions and OCR have their own tests (test_edenai_ocr_decisions.py).
    "/v3/alpha/decisions/models": {"object": "list", "data": []},
    "/v3/info/ocr/ocr_async": {"models": []},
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
        # A router: where it is processed is the upstream's, so no region.
        assert entry.region is None
        assert entry.retention.status == "various"
        assert entry.retention.zero_data_retention_available is True
        assert entry.sources and all(s.retrieved for s in entry.sources)

    def test_it_makes_no_claim_it_has_no_source_for(self) -> None:
        retention = load_catalogue(override_dir=None).entries["edenai"].retention
        # Eden AI lists some upstreams as able to train on data: it cannot say "no".
        assert retention.trains_on_customer_data is None

    def test_it_is_a_router_on_the_openai_protocol_that_reports_its_cost(self) -> None:
        plugin = resolve("edenai")
        assert plugin.kind is ProviderKind.ROUTER
        assert plugin.protocol == "openai"  # type: ignore[attr-defined]
        assert plugin.reports_authoritative_cost is True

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
            "https://api.eu.edenai.run/v3/alpha/decisions/models",
            "https://api.eu.edenai.run/v3/audio/speech/models",
            "https://api.eu.edenai.run/v3/info/ocr/ocr_async",
        ]

    async def test_by_default_only_pinned_provider_models_are_offered(self) -> None:
        payload, _ = await discovered()
        assert {e["id"] for e in payload["data"]} == {
            "tencent/hy4-flash",
            "deepinfra/tencent/Hy4-flash",
            "google/gemini-4-hydrogen",
            "nebius/Qwen/Qwen3-Embedding-8B",
            "mistral/voxtral-mini-transcribe-latest",
            "openai/tts-1",
        }

    async def test_per_token_usd_prices_become_per_million_each_at_its_own_rate(self) -> None:
        payload, _ = await discovered()
        prices, unpriced = parse_catalogue(payload)
        by_id = {p.model_id: p for p in prices}
        cheap, dear = by_id["tencent/hy4-flash"], by_id["deepinfra/tencent/Hy4-flash"]
        # 3.5e-08 USD per token is 0.035 per million: reading it as already per
        # million would price the model a million times too low.
        assert (cheap.input_per_mtok, cheap.output_per_mtok) == (
            Decimal("0.035"),
            Decimal("0.1405"),
        )
        assert cheap.cache_read_per_mtok == Decimal("0.0015") and cheap.currency == "USD"
        assert (dear.input_per_mtok, dear.output_per_mtok) == (Decimal("0.1"), Decimal("0.3"))
        # Not imported as free, and not reported as a model somebody should find.
        assert not {"acme/unpriced", "unpriced", "policy/cheapest"} & set(by_id)
        assert unpriced == []

    async def test_an_opted_in_bare_name_is_priced_at_the_highest_endpoint(self) -> None:
        payload, seen = await discovered(url="https://api.edenai.run/v3/models?routed=true")
        # The option is not sent to Eden AI.
        assert seen[0] == "https://api.edenai.run/v3/models"
        prices, _ = parse_catalogue(payload)
        by_id = {p.model_id: p for p in prices}
        routed = by_id["hy4-flash"]
        # The group's own price is the cheap endpoint's (0.035 / 0.1405): never used.
        assert (routed.input_per_mtok, routed.output_per_mtok) == (Decimal("0.1"), Decimal("0.3"))
        assert routed.cache_read_per_mtok == Decimal("0.01")
        # The weakest endpoint's limits and features, not the union.
        assert routed.context_window == 104857 and routed.max_output_tokens is None
        assert set(routed.supported_features) == {"tools", "json_mode"}
        assert set(routed.input_modalities) == {"text"}
        assert by_id["~gemini-flash-latest"].output_per_mtok == Decimal("2.5")
        # The pinned ids are still there, and the policy and unpriced stay out.
        assert {"tencent/hy4-flash", "deepinfra/tencent/Hy4-flash"} <= set(by_id)
        assert not {"unpriced", "policy/cheapest"} & set(by_id)

    async def test_limits_modalities_and_features_come_with_each_pinned_model(self) -> None:
        payload, _ = await discovered()
        prices, _ = parse_catalogue(payload)
        flash = {p.model_id: p for p in prices}["tencent/hy4-flash"]
        assert flash.kind is ModelKind.CHAT
        assert flash.context_window == 1000000 and flash.max_output_tokens == 64000
        assert set(flash.input_modalities) == {"image", "text"}
        assert set(flash.supported_features) == {"tools", "json_mode", "reasoning"}

    async def test_embedding_and_transcription_models_are_their_own_kinds(self) -> None:
        payload, _ = await discovered()
        kinds = kinds_by_id(payload)
        assert kinds["nebius/Qwen/Qwen3-Embedding-8B"] is ModelKind.EMBEDDING
        assert kinds["mistral/voxtral-mini-transcribe-latest"] is ModelKind.TRANSCRIPTION
        assert kinds["tencent/hy4-flash"] is ModelKind.CHAT
        prices, _ = parse_catalogue(payload)
        by_id = {p.model_id: p for p in prices}
        assert by_id["nebius/Qwen/Qwen3-Embedding-8B"].input_per_mtok == Decimal("0.01")
        assert by_id["nebius/Qwen/Qwen3-Embedding-8B"].output_per_mtok == 0
        # 0.0000583333 per second.
        assert by_id["mistral/voxtral-mini-transcribe-latest"].per_minute == Decimal("0.003499998")

    async def test_speech_models_are_priced_per_character(self) -> None:
        payload, _ = await discovered(url="https://api.edenai.run/v3/models?routed=true")
        prices, _unparsable = parse_catalogue(payload)
        speech = {p.model_id: p for p in prices if p.kind is ModelKind.SPEECH}
        # The token-priced one is not offered, under either name: the gateway
        # cannot count audio tokens.
        assert set(speech) == {"openai/tts-1", "tts-1"}
        price = speech["openai/tts-1"]
        assert price.per_mchar == Decimal("15")
        assert (price.input_per_mtok, price.output_per_mtok) == (Decimal(0), Decimal(0))
        assert price.currency == "USD"

    async def test_a_failing_side_list_leaves_its_models_out(self) -> None:
        payload, _ = await discovered(fail=frozenset({"/v3/embeddings/models"}))
        assert "nebius/Qwen/Qwen3-Embedding-8B" not in {e["id"] for e in payload["data"]}
        assert "tencent/hy4-flash" in {e["id"] for e in payload["data"]}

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
