"""Ollama Cloud (the ``ollama_cloud`` type): its lists, requests, Test and bill.

The wire shapes are trimmed from ``https://ollama.com/v1/models`` and
``/api/tags`` and from answers measured with a key on 2027-01-01. Marco Edoardo
Santimaria first contributed the provider (``test_ollama_cloud.py`` then).
"""

from __future__ import annotations

import copy
from decimal import Decimal
from typing import Any, ClassVar

import httpx
import pytest
from conftest import FakeUpstream, Seeded
from gateway.catalogue import load_catalogue
from gateway.config import UpstreamSettings
from gateway.errors import BadRequestError
from gateway.models import (
    ApiSurface,
    FXRate,
    GroupModelAccess,
    ModelDef,
    ModelKind,
    ModelPrice,
    PriceSource,
    Provider,
    UsageRecord,
)
from gateway.plugins import registry
from gateway.pricing import CatalogueUnavailable, facts_by_id, kinds_by_id
from gateway.translate.decisions import translate_request
from gateway.types import utcnow
from gateway.upstream import OpenAICompatibleUpstream
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_admin import as_user, make_admin

BASE = "https://ollama.com/v1"


def _model(slug: str, window: int, inputs: list[str], efforts: list[str], api: bool = True) -> Any:
    return {
        "slug": slug,
        "context_window": window,
        "input_modalities": inputs,
        "supported_reasoning_levels": [{"effort": e, "description": e} for e in efforts],
        "supported_in_api": api,
    }


IDS = ("gpt-oss:20b", "deepseek-v4.1-flash", "ergo", "clef:27b")
#: Listed by Ollama with a date; LiteLLM has it only without one.
DATED = "deepseek-v4.1-flash:1017"
LISTING = {
    "object": "list",
    "data": [{"id": i, "object": "model", "owned_by": "ollama"} for i in IDS],
    "models": [
        _model("gpt-oss:20b", 131072, ["text"], ["low", "medium", "high"]),
        _model("deepseek-v4.1-flash", 1048576, ["text", "image"], ["none", "low", "high", "max"]),
        _model("ergo", 1048576, ["text"], []),
        _model("clef:27b", 65536, ["text", "image"], [], api=False),
        # Not in `data`: the ids are the list.
        _model("not-listed", 1, ["text"], []),
    ],
}
TAGS = {
    "models": [
        {"name": name, "model": name, "capabilities": capabilities}
        for name, capabilities in (
            ("gpt-oss:20b", ["completion", "tools", "thinking"]),
            ("deepseek-v4.1-flash", ["completion", "thinking", "tools", "vision"]),
            ("ergo", ["completion", "thinking"]),
            ("clef:27b", ["decision", "vision"]),
        )
    ]
}


def _client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _plugin() -> Any:
    return registry.resolve("ollama_cloud")


class TestTheType:
    def test_it_is_a_hosted_provider_with_a_key_and_a_decision_api(self) -> None:
        described = {row["name"]: row for row in registry.describe()}["ollama_cloud"]
        assert described["label"] == "Ollama Cloud (OpenAI-compatible)"
        assert described["kind"] == "provider"
        assert described["protocol"] == "openai"
        assert described["default_base_url"] == BASE
        assert described["requires_api_key"] is True
        assert described["self_hosted"] is False
        assert described["supports_decisions"] is True
        support = _plugin().decisions
        assert dict(support.paths) == {"systemone": "/systemone"}
        # Chat returns no logprobs, so a chat model can never judge.
        assert support.judge is False

    def test_the_shipped_entry_uses_it(self) -> None:
        entry = load_catalogue(override_dir=None).entries["ollama-cloud"]
        assert entry.plugin == "ollama_cloud"
        assert entry.thinking_field is None
        assert entry.models == {}


class TestTheLists:
    async def _fetch(self, tags: httpx.Response) -> tuple[dict[str, Any], list[httpx.Request]]:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.path == "/api/tags":
                return tags
            return httpx.Response(200, json=LISTING)

        payload = await _plugin().fetch_catalogue(_client(handler), f"{BASE}/models", "k")
        return payload, seen

    async def test_both_lists_are_merged(self) -> None:
        payload, seen = await self._fetch(httpx.Response(200, json=TAGS))
        assert [str(r.url) for r in seen] == [f"{BASE}/models", "https://ollama.com/api/tags"]
        assert {r.headers["authorization"] for r in seen} == {"Bearer k"}
        rows = {row["id"]: row for row in payload["data"]}
        assert list(rows) == list(IDS)
        assert rows["deepseek-v4.1-flash"] == {
            "id": "deepseek-v4.1-flash",
            "context_length": 1048576,
            "input_modalities": ["text", "image"],
            "output_modalities": ["text"],
            "supported_features": ["tools", "reasoning"],
            "reasoning_efforts": ["none", "low", "high", "max"],
        }
        # Only what Ollama lists: no efforts for ergo, and it has no tools.
        assert "reasoning_efforts" not in rows["ergo"]
        assert rows["ergo"]["supported_features"] == ["reasoning"]
        assert kinds_by_id(payload)["clef:27b"] is ModelKind.DECISION
        assert "supported_features" not in rows["clef:27b"]
        assert facts_by_id(payload)["clef:27b"]["context_window"] == 65536
        assert "gateway_warnings" not in payload

    @pytest.mark.parametrize(
        "broken",
        [
            httpx.Response(503),
            httpx.Response(200, content=b"<html>"),
            httpx.Response(200, json={"nothing": []}),
        ],
    )
    async def test_without_the_tags_the_list_still_reads_without_tools(
        self, broken: httpx.Response
    ) -> None:
        payload, _ = await self._fetch(broken)
        rows = {row["id"]: row for row in payload["data"]}
        assert list(rows) == list(IDS)
        assert all("tools" not in row.get("supported_features", []) for row in rows.values())
        # Still not offered as a chat model: Ollama lists it as not in its API.
        assert kinds_by_id(payload)["clef:27b"] is ModelKind.DECISION
        (warning,) = payload["gateway_warnings"]
        assert "/api/tags" in warning

    async def test_a_model_the_tags_do_not_list_is_named(self) -> None:
        tags = {"models": [m for m in TAGS["models"] if m["name"] not in ("ergo", "clef:27b")]}
        payload, _ = await self._fetch(httpx.Response(200, json=tags))
        (warning,) = payload["gateway_warnings"]
        assert "/api/tags" in warning
        assert "ergo, clef:27b" in warning
        assert "gpt-oss" not in warning
        assert [r["id"] for r in payload["data"]] == list(IDS)

    async def test_no_model_list_is_an_error(self) -> None:
        client = _client(lambda _: httpx.Response(200, json={"error": "x"}))
        with pytest.raises(CatalogueUnavailable):
            await _plugin().fetch_catalogue(client, f"{BASE}/models", "k")


class TestDatedNames:
    """A dated release is priced as the undated model too, and the higher counts."""

    def test_four_digits_after_the_colon_are_a_date(self) -> None:
        names = _plugin().public_price_names
        assert names("deepseek-v4.1-flash:1017") == (
            "deepseek-v4.1-flash:1017",
            "deepseek-v4.1-flash",
        )

    @pytest.mark.parametrize(
        "model", ["gpt-oss:120b", "gemma4:31b", "m:675b", "m:10170", "m:101", "m", "m:1017b"]
    )
    def test_a_size_is_never_stripped(self, model: str) -> None:
        assert _plugin().public_price_names(model) == (model,)


class TestTheRequest:
    def _prepare(self, payload: dict[str, Any], surface: ApiSurface) -> dict[str, Any]:
        result: dict[str, Any] = _plugin().prepare_payload(payload, surface=surface)
        return result

    def test_missing_content_without_tool_calls_becomes_empty(self) -> None:
        call = {"id": "1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": None},
            {"role": "assistant"},
            {"role": "assistant", "content": None, "tool_calls": []},
            {"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "assistant", "content": "ok"},
        ]
        before = copy.deepcopy(messages)
        sent = self._prepare({"model": "m", "messages": messages}, ApiSurface.CHAT_COMPLETIONS)[
            "messages"
        ]
        assert [m.get("content", "absent") for m in sent] == ["hi", "", "", "", None, "ok"]
        # The caller's messages are reused by failover.
        assert messages == before

    #: Measured on Ollama: a boolean is refused directly under ``properties``
    #: and inside ``anyOf``, at any depth, and accepted everywhere else.
    ACCEPTED: ClassVar[dict[str, Any]] = {
        "items": {"type": "array", "items": True},
        "closed": {"type": "object", "additionalProperties": False},
        "one": {"oneOf": [True, False]},
        "all": {"allOf": [True, False]},
        "has": {"type": "array", "contains": True},
        "cond": {
            "if": {"properties": {"a": False, "b": True}},
            "then": {"properties": {"c": False}},
        },
    }
    SCHEMA: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "any": True,
            "never": False,
            "deep": {"type": "array", "items": {"type": "object", "properties": {"x": True}}},
            "either": {"anyOf": [{"properties": {"y": True}}, True, False]},
            "only": {"anyOf": [False]},
            # A property that is called "properties", and data that looks like
            # a schema: neither is one.
            "properties": {"type": "object", "default": {"properties": {"z": True}}},
            "under": {"oneOf": [{"anyOf": [False, {"type": "string"}]}]},
            **ACCEPTED,
        },
        "$defs": {"no": False, "yes": True, "d": {"properties": {"n": False}}},
        "definitions": {"no": False},
        "patternProperties": {"^x": False, "^y": True},
        "required": ["any", "never"],
    }
    CLEAN: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "any": {},
            "deep": {"type": "array", "items": {"type": "object", "properties": {"x": {}}}},
            "either": {"anyOf": [{"properties": {"y": {}}}, {}]},
            "only": {"anyOf": [False]},
            "properties": {"type": "object", "default": {"properties": {"z": True}}},
            "under": {"oneOf": [{"anyOf": [{"type": "string"}]}]},
            **ACCEPTED,
        },
        "$defs": {"no": False, "yes": True, "d": {"properties": {}}},
        "definitions": {"no": False},
        "patternProperties": {"^x": False, "^y": True},
        "required": ["any"],
    }

    @pytest.mark.parametrize(
        ("surface", "tool"),
        [
            (ApiSurface.CHAT_COMPLETIONS, ("function", "parameters")),
            (ApiSurface.RESPONSES, (None, "parameters")),
            (ApiSurface.MESSAGES, (None, "input_schema")),
        ],
    )
    def test_boolean_property_schemas_are_rewritten(
        self, surface: ApiSurface, tool: tuple[str | None, str]
    ) -> None:
        outer, key = tool
        inner = {"name": "f", key: copy.deepcopy(self.SCHEMA)}
        tools = [{"type": "function", outer: inner} if outer else inner]
        before = copy.deepcopy(tools)
        sent = self._prepare({"model": "m", "tools": tools}, surface)["tools"][0]
        assert (sent[outer] if outer else sent)[key] == self.CLEAN
        assert tools == before

    def test_nothing_under_not_is_rewritten(self) -> None:
        """Under ``not``, leaving a property out would reverse what is allowed."""
        schema = {
            "not": {
                "properties": {"a": False, "b": True},
                "anyOf": [False, True],
                "items": {"properties": {"c": False}},
                "required": ["a"],
            }
        }
        tools = [{"type": "function", "function": {"name": "f", "parameters": schema}}]
        sent = self._prepare(
            {"model": "m", "tools": copy.deepcopy(tools)}, ApiSurface.CHAT_COMPLETIONS
        )
        assert sent["tools"] == tools

    def test_nothing_else_is_changed(self) -> None:
        payload = {
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tool_choice": "required",
            "max_completion_tokens": 5,
        }
        assert self._prepare(copy.deepcopy(payload), ApiSurface.CHAT_COMPLETIONS) == payload

    def test_an_image_inside_a_decision_input_is_refused_not_dropped(self) -> None:
        body = {
            "model": "clef:27b",
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "What is this?"},
                        {"type": "input_image", "image_url": "data:image/png;base64,AA=="},
                    ],
                }
            ],
            "questions": [{"type": "predicate", "instructions": "A cat?"}],
        }
        with pytest.raises(BadRequestError, match="images"):
            translate_request(body, source="decisions", target="systemone")
        # Base64 under `images` is how one is sent, and it arrives as it was.
        body = {**body, "input": "What is this?", "images": ["AA=="]}
        wire, _ = translate_request(body, source="decisions", target="systemone")
        assert wire["images"] == ["AA=="]


class TestDecisionInput:
    """``input`` for a System One provider: text is read, anything else refused."""

    def _state(self, value: Any) -> Any:
        body = {
            "model": "clef:27b",
            "input": value,
            "questions": [{"type": "predicate", "instructions": "A cat?"}],
        }
        return translate_request(body, source="decisions", target="systemone")[0]["state"]

    def test_bare_text_parts_are_read(self) -> None:
        assert self._state([{"type": "input_text", "text": "A cat."}]) == "A cat."
        parts = [{"type": "input_text", "text": t} for t in ("A cat.", "It sits.")]
        assert self._state(parts) == "A cat.\nIt sits."

    @pytest.mark.parametrize(
        "value",
        [
            [{"type": "input_image", "image_url": "data:x"}],
            [{"type": "input_text", "text": "a"}, {"type": "input_image", "image_url": "x"}],
            [{"role": "user", "content": {"type": "input_image", "image_url": "x"}}],
            [{"role": "user", "content": None}],
            [{"role": "user", "content": 3}],
            [{"role": "user", "content": [3]}],
            [{"type": "function_call", "name": "f"}],
        ],
    )
    def test_what_is_not_text_is_refused_not_dropped(self, value: Any) -> None:
        with pytest.raises(BadRequestError):
            self._state(value)


class TestTheTypesOwnTags:
    async def test_a_provider_without_the_entry_still_finds_its_prices(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        linked: None,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as db:
            provider = await db.get(Provider, seeded.provider.id)
            assert provider is not None
            provider.catalogue_id = None
            await db.commit()
        url = (
            f"/api/admin/models/discover?provider_id={seeded.provider.id}&fill_missing_prices=true"
        )
        rows = {r["upstream_model"]: r for r in (await client.get(url)).json()["available"]}
        assert Decimal(rows[DATED]["input_per_mtok"]) == Decimal("0.3")
        assert rows["gpt-oss:20b"]["price_lists"] == ["models_dev"]


class TestTheProbe:
    BALANCE: ClassVar[dict[str, Any]] = {
        "included": {"balance_usd": 0, "allowance_usd": 0, "period": {}},
        "purchased": {"balance_usd": 4.99},
    }

    async def _probe(
        self,
        balance: httpx.Response | Exception,
        *,
        base: str = BASE,
        key: str = "k",
    ) -> tuple[Any, list[httpx.Request]]:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            path = request.url.path
            if path == "/api/balance":
                if isinstance(balance, Exception):
                    raise balance
                return balance
            if path == "/v1/models":
                return httpx.Response(200, json=LISTING)
            if path == "/models":
                return httpx.Response(307, headers={"location": "https://ollama.com/library"})
            return httpx.Response(404, json={"error": "not found"})

        client = _client(handler)
        upstream = OpenAICompatibleUpstream(
            UpstreamSettings(base_url=base, api_key=key), client, plugin=_plugin()
        )
        return await upstream.probe(client), seen

    @pytest.mark.parametrize(
        "body",
        [
            BALANCE,
            {
                "included": {"session": {"remaining_percent": 75}},
                "purchased": {"balance_usd": 25},
            },
        ],
    )
    async def test_a_working_key_passes_without_showing_the_credit(
        self, body: dict[str, Any]
    ) -> None:
        result, seen = await self._probe(httpx.Response(200, json=body))
        assert result.ok is True
        assert result.model_count == 4
        assert ". The key works" in result.detail
        assert "not checked" not in result.detail
        assert "$" not in result.detail
        assert "%" not in result.detail
        assert "credit" not in result.detail
        assert [str(r.url) for r in seen] == [f"{BASE}/models", "https://ollama.com/api/balance"]
        assert seen[-1].headers["authorization"] == "Bearer k"

    @pytest.mark.parametrize(("status", "says"), [(401, "refused the API key"), (403, "suspended")])
    async def test_a_refused_key_fails(self, status: int, says: str) -> None:
        result, _ = await self._probe(httpx.Response(status, json={"error": "x"}))
        assert (result.ok, result.status_code) == (False, status)
        assert says in result.detail

    @pytest.mark.parametrize(
        "balance",
        [
            httpx.Response(429, headers={"retry-after": "30"}),
            httpx.Response(503),
            httpx.Response(200, content=b"<html>"),
            httpx.Response(200, json={}),
            httpx.ConnectError("no"),
        ],
    )
    async def test_when_the_balance_cannot_be_read_the_key_is_not_checked(
        self, balance: httpx.Response | Exception
    ) -> None:
        result, _ = await self._probe(balance)
        assert result.ok is True
        assert "the key was not checked" in result.detail

    @pytest.mark.parametrize(
        "base",
        ["https://ollama.com", "https://ollama.com/api", "https://ollama.com/api/v1"],
    )
    async def test_a_wrong_address_names_the_right_one(self, base: str) -> None:
        result, seen = await self._probe(httpx.Response(200, json=self.BALANCE), base=base)
        assert result.ok is False
        assert BASE in result.detail
        assert {r.url.host for r in seen} == {"ollama.com"}

    async def test_only_the_providers_own_origin_is_asked(self) -> None:
        _, seen = await self._probe(
            httpx.Response(200, json=self.BALANCE), base="https://proxy.example/v1"
        )
        assert {r.url.host for r in seen} == {"proxy.example"}


# -- through the gateway --------------------------------------------------------


@pytest.fixture
async def linked(
    app: object,
    seeded: Seeded,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The seeded provider as the shipped Ollama Cloud entry."""

    listing = {**LISTING, "data": [*LISTING["data"], {"id": DATED}]}
    tags = {"models": [*TAGS["models"], {"name": DATED, "capabilities": ["completion"]}]}
    cheap = {"input": 0.15, "output": 0.6, "cache_read": 0.003}
    dev = {
        "gpt-oss:20b": {"cost": {"input": 0.07, "output": 0.3, "cache_read": 0.035}},
        DATED: {"cost": cheap},
    }
    lite = {
        "ollama/deepseek-v4.1-flash": {
            "litellm_provider": "ollama",
            "mode": "chat",
            "input_cost_per_token": 0.0000003,
            "output_cost_per_token": 0.0000012,
        },
        "ollama/gpt-oss:20b": {
            "litellm_provider": "ollama",
            "mode": "chat",
            "input_cost_per_token": 0.0,
            "output_cost_per_token": 0.0,
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "models.dev":
            return httpx.Response(200, json={"ollama-cloud": {"models": dev}})
        if request.url.host == "raw.githubusercontent.com":
            return httpx.Response(200, json=lite)
        if request.url.path == "/api/tags":
            return httpx.Response(200, json=tags)
        return httpx.Response(200, json=listing)

    app.state.control_http = httpx.AsyncClient(  # type: ignore[attr-defined]
        transport=httpx.MockTransport(handler)
    )
    app.state.catalogue = load_catalogue(override_dir=None)  # type: ignore[attr-defined]
    async with session_factory() as db:
        provider = await db.get(Provider, seeded.provider.id)
        assert provider is not None
        provider.catalogue_id, provider.plugin = "ollama-cloud", "ollama_cloud"
        provider.base_url = BASE
        db.add(FXRate(base="USD", quote="EUR", rate=Decimal("0.5"), fetched_at=utcnow()))
        await db.commit()
    as_user(app, await make_admin(session_factory, seeded))


TYPED = {"input_per_mtok": "0.24", "output_per_mtok": "0", "currency": "USD"}


class TestThroughTheGateway:
    async def _import(
        self, client: httpx.AsyncClient, seeded: Seeded, *models: str
    ) -> dict[str, Any]:
        response = await client.post(
            f"/api/admin/models/import?provider_id={seeded.provider.id}&fill_missing_prices=true",
            json={"models": [{"upstream_model": m} for m in models]},
        )
        assert response.status_code == 201, response.text
        return {r["upstream_model"]: r for r in response.json()["results"]}

    async def test_discovery_offers_what_the_lists_say(
        self, client: httpx.AsyncClient, seeded: Seeded, linked: None
    ) -> None:
        url = (
            f"/api/admin/models/discover?provider_id={seeded.provider.id}&fill_missing_prices=true"
        )
        body = (await client.get(url)).json()
        rows = {row["upstream_model"]: row for row in body["available"]}
        assert rows["clef:27b"]["kind"] == "decision"
        # No list has it: it is typed by hand.
        assert rows["clef:27b"]["input_per_mtok"] is None
        assert {"tools", "reasoning"} <= set(rows["gpt-oss:20b"]["supported_features"])
        # LiteLLM's row is 0 and 0: a local model's, not this one's.
        assert Decimal(rows["gpt-oss:20b"]["input_per_mtok"]) == Decimal("0.07")
        assert rows["gpt-oss:20b"]["price_lists"] == ["models_dev"]
        # LiteLLM has only the undated name, at the higher rate.
        assert Decimal(rows[DATED]["input_per_mtok"]) == Decimal("0.3")
        assert Decimal(rows[DATED]["output_per_mtok"]) == Decimal("1.2")
        assert Decimal(rows[DATED]["cache_read_per_mtok"]) == Decimal("0.003")
        assert rows["ergo"]["input_per_mtok"] is None
        assert body["warnings"] == []

    async def test_a_decision_model_imports_on_its_input_price_and_bills_it(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        linked: None,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        response = await client.post(
            f"/api/admin/models/import?provider_id={seeded.provider.id}&fill_missing_prices=true",
            json={
                "models": [
                    {"upstream_model": "clef:27b", "manual_price": TYPED},
                    {"upstream_model": "gpt-oss:20b"},
                ]
            },
        )
        assert response.status_code == 201, response.text
        assert all(r["imported"] for r in response.json()["results"]), response.text
        model = (
            await session.execute(select(ModelDef).where(ModelDef.upstream_model == "clef:27b"))
        ).scalar_one()
        assert (model.kind, model.context_window) == (ModelKind.DECISION, 65536)
        price = (
            await session.execute(select(ModelPrice).where(ModelPrice.model_id == model.id))
        ).scalar_one()
        assert (price.input_per_mtok, price.output_per_mtok) == (Decimal("0.24"), Decimal(0))
        assert (price.currency, price.source) == ("USD", PriceSource.MANUAL)
        gpt = (
            await session.execute(select(ModelDef).where(ModelDef.upstream_model == "gpt-oss:20b"))
        ).scalar_one()
        assert gpt.reasoning_efforts == ["low", "medium", "high"]
        session.add(GroupModelAccess(group_id=seeded.group.id, model_id=model.id))
        await session.commit()

        answer = {
            "model": "clef:27b",
            "answers": {"q": {"type": "noul", "noul": 0.9}},
            "usage": {"input_tokens": 262, "output_tokens": 0},
        }
        fake_upstream.set_json(answer)
        body = {
            "model": model.name,
            "state": "A cat.",
            "images": ["AA=="],
            "questions": {"q": {"type": "noul", "instructions": "A cat?"}},
        }
        response = await client.post("/v1/systemone", json=body, headers=seeded.auth)
        assert response.status_code == 200, response.text
        assert fake_upstream.urls[-1] == f"{BASE}/systemone"
        assert fake_upstream.last_body["images"] == ["AA=="]
        record = (await session.execute(select(UsageRecord))).scalar_one()
        assert (record.prompt_tokens, record.completion_tokens) == (262, 0)
        # 262 x 0.24 USD per million, at 0.5 EUR per USD.
        assert record.cost == pytest.approx(Decimal("0.00003144"), abs=Decimal("1e-8"))

    async def test_an_import_without_the_tags_says_it_has_no_tools(
        self, app: object, client: httpx.AsyncClient, seeded: Seeded, linked: None
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/models":
                return httpx.Response(200, json=LISTING)
            return httpx.Response(503)

        app.state.control_http = httpx.AsyncClient(  # type: ignore[attr-defined]
            transport=httpx.MockTransport(handler)
        )
        url = f"/api/admin/models/discover?provider_id={seeded.provider.id}"
        (warning,) = (await client.get(url)).json()["warnings"]
        assert "/api/tags" in warning
        response = await client.post(
            f"/api/admin/models/import?provider_id={seeded.provider.id}",
            json={"models": [{"upstream_model": "gpt-oss:20b", "manual_price": TYPED}]},
        )
        (result,) = response.json()["results"]
        assert result["imported"] is True
        assert result["warnings"] == [warning]

    async def test_out_of_credit_reaches_the_caller_and_marks_the_provider(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        linked: None,
        session_factory: async_sessionmaker[AsyncSession],
        fake_upstream: FakeUpstream,
    ) -> None:
        refusal = {"error": {"message": "add usage credits", "type": "api_error"}}
        fake_upstream.set_json(refusal, status=402)
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "test-model", "messages": [{"role": "user", "content": "hi"}]},
            headers=seeded.auth,
        )
        assert response.status_code == 402
        assert "add usage credits" in response.text
        async with session_factory() as db:
            provider = await db.get(Provider, seeded.provider.id)
            assert provider is not None
            assert provider.out_of_credit_at is not None


def test_the_entry_has_no_hand_written_models() -> None:
    entry = load_catalogue(override_dir=None).entries["ollama-cloud"]
    assert entry.models == {}
    assert not any("Do not import" in note for note in entry.notes)
