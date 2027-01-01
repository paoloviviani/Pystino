"""Filling missing prices from public sources: LiteLLM's file and models.dev.

This is money code. The dangerous directions are a model imported free and a
model billed below what the provider charges, so most of what is asserted here
is what must stay unpriced, and which of two figures wins.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import Seeded
from gateway.catalogue import CatalogueError, load_catalogue
from gateway.models import ModelDef, ModelKind, ModelPrice, PriceSource, Provider
from gateway.pricing import CatalogueUnavailable, parse_models_dev_catalogue
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_admin import as_user, make_admin

HOST = "models.dev"


def _file(tmp_path: Path, body: str) -> Path:
    (tmp_path / "p.yaml").write_text(body)
    return tmp_path


def _dev(models: dict[str, Any]) -> dict[str, Any]:
    return {"acme": {"id": "acme", "models": {k: {"id": k, "cost": v} for k, v in models.items()}}}


class TestTheField:
    def test_it_loads_with_its_origin_and_an_override_replaces_it(self, tmp_path: Path) -> None:
        builtin, over = tmp_path / "b", tmp_path / "o"
        builtin.mkdir()
        over.mkdir()
        _file(
            builtin,
            "providers:\n  - {id: a, name: A, plugin: generic, models_dev_tag: one}\n",
        )
        _file(over, "providers:\n  - {id: a, models_dev_tag: two-2.x_y}\n")
        entry = load_catalogue(builtin_dir=builtin, override_dir=over).entries["a"]
        assert entry.models_dev_tag == "two-2.x_y"
        assert entry.origins["models_dev_tag"].layer == "override"

    @pytest.mark.parametrize(
        "value",
        ["", "models.dev/a", "A", "a/b", "https://models.dev/a", "a b"],
    )
    def test_only_a_models_dev_entry_id_is_accepted(self, tmp_path: Path, value: str) -> None:
        _file(
            tmp_path,
            f'providers:\n  - {{id: a, name: A, plugin: generic, models_dev_tag: "{value}"}}\n',
        )
        with pytest.raises(CatalogueError, match="models_dev_tag"):
            load_catalogue(builtin_dir=tmp_path)

    def test_a_server_of_ones_own_refuses_it(self, tmp_path: Path) -> None:
        _file(
            tmp_path,
            "providers:\n  - {id: a, name: A, plugin: vllm, models_dev_tag: a}\n",
        )
        with pytest.raises(CatalogueError, match="models_dev_tag"):
            load_catalogue(builtin_dir=tmp_path)


def _parse(models: dict[str, Any], facts: dict[str, Any] | None = None) -> dict[str, Any]:
    return {p.model_id: p for p in parse_models_dev_catalogue(_dev(models), "acme", facts or {})}


def _typed(
    kind: str | None,
    cost: Any,
    facts: dict[str, Any] | None = None,
    *,
    modalities: Any = None,
) -> dict[str, Any]:
    model = {"cost": cost, **({"type": kind} if kind else {})}
    if modalities:
        model["modalities"] = modalities
    payload = {"acme": {"models": {"m": model}}}
    return {p.model_id: p for p in parse_models_dev_catalogue(payload, "acme", facts or {})}


class TestTheParser:
    def test_prices_are_usd_per_million_read_through_strings(self) -> None:
        price = _parse({"m": {"input": 0.15, "output": 0.6, "cache_read": 0.003}})["m"]
        assert (price.input_per_mtok, price.output_per_mtok) == (Decimal("0.15"), Decimal("0.6"))
        assert price.cache_read_per_mtok == Decimal("0.003")
        assert price.cache_write_per_mtok is None
        assert price.currency == "USD"

    def test_the_highest_rate_of_base_and_long_prompt_tiers_is_taken(self) -> None:
        price = _parse(
            {
                "m": {
                    "input": 1,
                    "output": 2,
                    "cache_read": 0.1,
                    "cache_write": 1.25,
                    "tiers": [
                        {"input": 2, "output": 2, "tier": {"type": "context", "size": 200000}},
                        {"input": 1, "output": 5, "cache_read": 0.4},
                    ],
                    "context_over_200k": {"input": 1, "output": 3, "cache_write": 2.5},
                }
            }
        )["m"]
        assert (price.input_per_mtok, price.output_per_mtok) == (Decimal(2), Decimal(5))
        assert (price.cache_read_per_mtok, price.cache_write_per_mtok) == (
            Decimal("0.4"),
            Decimal("2.5"),
        )

    @pytest.mark.parametrize(("reasoning", "billed"), [(9, 9), (1, 2)])
    def test_dearer_reasoning_tokens_set_the_output_rate(self, reasoning: int, billed: int) -> None:
        price = _parse({"m": {"input": 1, "output": 2, "reasoning": reasoning}})["m"]
        assert price.output_per_mtok == Decimal(billed)

    @pytest.mark.parametrize(
        "cost",
        [
            None,
            {},
            {"input": 1},
            {"output": 1},
            {"input": 0, "output": 0},
            {"input": -1, "output": 1},
            {"input": "free", "output": 1},
            {"input": True, "output": 1},
            {"input": "NaN", "output": 1},
            {"input": 1e-40, "output": 1e-40},
            {"input": 1e40, "output": 1},
            {"input": 1, "output": 1, "tiers": [{"input": "?"}]},
            {"input": 1, "output": 1, "tiers": "dearer"},
            {"input": 1, "output": 1, "context_over_200k": 3},
        ],
    )
    def test_what_cannot_be_read_as_a_price_gives_none(self, cost: Any) -> None:
        assert _parse({"m": cost}) == {}

    def test_a_stated_embedding_needs_no_output_price(self) -> None:
        facts = {"e": {"kind": ModelKind.EMBEDDING, "output_modalities": ("embeddings",)}}
        price = _parse({"e": {"input": 0.02}}, facts)["e"]
        assert (price.input_per_mtok, price.output_per_mtok) == (Decimal("0.02"), Decimal(0))
        assert price.kind is ModelKind.EMBEDDING
        # But not free.
        assert _parse({"e": {"input": 0}}, facts) == {}

    @pytest.mark.parametrize("kind", ["image", "video", "speech", "transcription", "realtime"])
    def test_a_type_billed_by_another_unit_is_skipped(self, kind: str) -> None:
        assert _typed(kind, {"input": 1, "output": 1}) == {}

    @pytest.mark.parametrize(
        ("kind", "expected"),
        [("embedding", ModelKind.EMBEDDING), ("reranking", ModelKind.RERANK)],
    )
    def test_the_type_says_the_kind_where_the_listing_does_not(
        self, kind: str, expected: ModelKind
    ) -> None:
        price = _typed(kind, {"input": 1})["m"]
        assert (price.kind, price.output_per_mtok) == (expected, Decimal(0))
        # The listing's word comes first.
        said = {"m": {"kind": ModelKind.CHAT, "output_modalities": ("text",)}}
        assert _typed(kind, {"input": 1}, said) == {}

    @pytest.mark.parametrize(
        ("cost", "modalities"),
        [
            ({"input": 1, "output": 2, "input_audio": 3}, {"input": ["text", "audio"]}),
            ({"input": 1, "output": 2, "output_audio": 3}, {"output": ["text", "audio"]}),
            (
                {"input": 1, "output": 2, "tiers": [{"input_audio": 3}]},
                {"input": ["audio"]},
            ),
        ],
    )
    def test_dearer_audio_the_listing_does_not_speak_of_gives_no_price(
        self, cost: Any, modalities: Any
    ) -> None:
        assert _typed(None, cost, modalities=modalities) == {}
        said = {"m": {"input_modalities": ("text",), "output_modalities": ("text",)}}
        assert "m" in _typed(None, cost, said, modalities=modalities)

    @pytest.mark.parametrize(
        ("cost", "modalities"),
        [
            ({"input": 1, "output": 2, "input_audio": 1}, {"input": ["audio"]}),
            ({"input": 1, "output": 2, "input_audio": 3}, {"input": ["text"]}),
        ],
    )
    def test_audio_that_costs_no_more_or_is_not_taken_changes_nothing(
        self, cost: Any, modalities: Any
    ) -> None:
        assert "m" in _typed(None, cost, modalities=modalities)

    @pytest.mark.parametrize("side", ["input", "output"])
    def test_dearer_audio_the_listing_states_is_not_billed_at_the_text_rate(
        self, side: str
    ) -> None:
        cost = {"input": 1, "output": 2, f"{side}_audio": 9}
        said = {"m": {f"{side}_modalities": ("text", "audio"), "kind": ModelKind.CHAT}}
        assert _typed(None, cost, said) == {}

    def test_token_rates_are_not_given_to_a_model_billed_by_another_unit(self) -> None:
        facts = {"t": {"kind": ModelKind.TRANSCRIPTION}}
        assert _parse({"t": {"input": 1, "output": 1}}, facts) == {}

    @pytest.mark.parametrize(
        "payload", [None, [], "x", {}, {"acme": {}}, {"acme": {"models": []}}, {"other": {}}]
    )
    def test_a_file_without_the_named_entry_is_reported(self, payload: Any) -> None:
        with pytest.raises(CatalogueUnavailable):
            parse_models_dev_catalogue(payload, "acme", {})


# -- through the console's routes ----------------------------------------------


def _lite(rows: dict[str, tuple[float, float] | dict[str, Any]], tag: str = "acme-lite") -> Any:
    """LiteLLM's file: rates written per million here, per token in the file."""
    made: dict[str, Any] = {}
    for name, row in rows.items():
        extra = row if isinstance(row, dict) else {}
        rates = (
            {}
            if isinstance(row, dict)
            else {"input_cost_per_token": row[0] / 1e6, "output_cost_per_token": row[1] / 1e6}
        )
        made[name] = {"litellm_provider": tag, "mode": "chat", **rates, **extra}
    return made


IDS = ("typed", "lite-higher", "dev-higher", "mixed", "only-lite", "only-dev", "free", "zero-lite")
LISTING = {"data": [{"id": i} for i in (*IDS, "nobody")]}
DEV = _dev(
    {
        "typed": {"input": 1, "output": 2},
        "lite-higher": {"input": 1, "output": 2},
        "dev-higher": {"input": 5, "output": 6, "cache_read": 0.5},
        "mixed": {"input": 9, "output": 2, "cache_write": 3},
        "only-dev": {"input": 1, "output": 2},
        "free": {"input": 0, "output": 0},
        "zero-lite": {"input": 1, "output": 2},
        "not-listed": {"input": 1, "output": 2},
    }
)
COMMUNITY = _lite(
    {
        "typed": (7, 8),
        "lite-higher": (3, 4),
        "dev-higher": (3, 4),
        "mixed": (3, 4),
        "only-lite": (3, 4),
        "free": (0, 0),
        "zero-lite": (0, 0),
    }
)
OURS = """
providers:
  - id: sourced
    name: Sourced
    plugin: generic
    models_dev_tag: acme
    price_file_tag: acme-lite
    prices:
      typed: [{effective_from: 2020-01-01, input_per_mtok: "11", output_per_mtok: "12",
               currency: USD}]
"""

TICK = "&fill_missing_prices=true"


class _Setup:
    """The seeded provider linked to an entry that names both public lists."""

    dev: Any = DEV
    community: Any = COMMUNITY
    listing: Any = LISTING
    seen: list[httpx.Request]

    async def link(
        self,
        app: object,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
        tmp_path: Path,
        *,
        entry: str = OURS,
        plugin: str = "generic",
    ) -> None:
        self.seen = []

        def answer(canned: Any) -> httpx.Response:
            if isinstance(canned, httpx.Response):
                return canned
            return httpx.Response(200, json=canned)

        def handler(request: httpx.Request) -> httpx.Response:
            self.seen.append(request)
            if request.url.host == HOST:
                return answer(self.dev)
            if request.url.host == "raw.githubusercontent.com":
                return answer(self.community)
            return answer(self.listing)

        app.state.control_http = httpx.AsyncClient(  # type: ignore[attr-defined]
            transport=httpx.MockTransport(handler)
        )
        app.state.catalogue = load_catalogue(builtin_dir=_file(tmp_path, entry))  # type: ignore[attr-defined]
        async with session_factory() as db:
            provider = await db.get(Provider, seeded.provider.id)
            assert provider is not None
            provider.catalogue_id, provider.plugin = "sourced", plugin
            await db.commit()
        as_user(app, await make_admin(session_factory, seeded))

    def asked(self, host: str) -> list[httpx.Request]:
        return [r for r in self.seen if r.url.host == host]


GITHUB = "raw.githubusercontent.com"


@pytest.fixture
async def setup(
    app: object,
    seeded: Seeded,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> _Setup:
    made = _Setup()
    await made.link(app, session_factory, seeded, tmp_path)
    return made


async def _discover(
    client: httpx.AsyncClient, seeded: Seeded, query: str = TICK
) -> tuple[dict[str, Any], dict[str, Any]]:
    url = f"/api/admin/models/discover?provider_id={seeded.provider.id}{query}"
    response = await client.get(url)
    assert response.status_code == 200, response.text
    body = response.json()
    return {r["upstream_model"]: r for r in body["available"]}, body


def _rates(row: dict[str, Any]) -> tuple[Decimal | None, ...]:
    return tuple(
        None if row[name] is None else Decimal(row[name])
        for name in ("input_per_mtok", "output_per_mtok")
    )


async def _import(
    client: httpx.AsyncClient, seeded: Seeded, *models: str, query: str = TICK
) -> dict[str, Any]:
    response = await client.post(
        f"/api/admin/models/import?provider_id={seeded.provider.id}{query}",
        json={"models": [{"upstream_model": m} for m in models]},
    )
    assert response.status_code == 201, response.text
    return {r["upstream_model"]: r for r in response.json()["results"]}


#: The model the fixtures seed, which has its price already.
SEEDED = "upstream/test-model"


async def _stored(session: AsyncSession) -> dict[str, ModelPrice]:
    rows = await session.execute(
        select(ModelDef.upstream_model, ModelPrice).join(
            ModelPrice, ModelPrice.model_id == ModelDef.id
        )
    )
    return dict(rows.tuples().all())


DOWN = [
    httpx.Response(503),
    httpx.Response(200, content=b"<html>not json"),
    httpx.Response(200, json={"error": "x"}),
]


class TestTheChoice:
    async def test_without_the_tick_neither_list_is_asked_and_no_tag_prices_anything(
        self, client: httpx.AsyncClient, seeded: Seeded, setup: _Setup
    ) -> None:
        rows, body = await _discover(client, seeded, "")
        assert all(row["input_per_mtok"] is None for row in rows.values())
        assert body["warnings"] == []
        assert not setup.asked(HOST)
        assert not setup.asked(GITHUB)

    @pytest.mark.parametrize("query", [TICK, TICK + "&public_source=both"])
    async def test_both_is_the_default_and_takes_the_higher_of_each_rate(
        self, client: httpx.AsyncClient, seeded: Seeded, setup: _Setup, query: str
    ) -> None:
        rows, body = await _discover(client, seeded, query)
        got = {name: (_rates(row), row["price_lists"]) for name, row in rows.items()}
        both = ["litellm", "models_dev"]
        assert got == {
            "typed": ((11, 12), []),
            "lite-higher": ((3, 4), ["litellm"]),
            "dev-higher": ((5, 6), ["models_dev"]),
            "mixed": ((9, 4), both),
            "only-lite": ((3, 4), ["litellm"]),
            "only-dev": ((1, 2), ["models_dev"]),
            "free": ((None, None), []),
            "zero-lite": ((1, 2), ["models_dev"]),
            "nobody": ((None, None), []),
        }
        # A cache rate only one list states is used as it is.
        assert Decimal(rows["dev-higher"]["cache_read_per_mtok"]) == Decimal("0.5")
        assert Decimal(rows["mixed"]["cache_write_per_mtok"]) == Decimal(3)
        assert {rows[n]["price_source"] for n in ("mixed", "only-lite", "only-dev")} == {
            "community"
        }
        assert rows["typed"]["price_source"] == "hint"
        assert body["warnings"] == []

    async def test_litellm_alone(
        self, client: httpx.AsyncClient, seeded: Seeded, setup: _Setup
    ) -> None:
        rows, _ = await _discover(client, seeded, TICK + "&public_source=litellm")
        assert _rates(rows["dev-higher"]) == (3, 4)
        assert _rates(rows["only-dev"]) == (None, None)
        # 0 and 0 is no price, not a free model.
        assert _rates(rows["zero-lite"]) == (None, None)
        assert rows["dev-higher"]["price_lists"] == ["litellm"]
        assert not setup.asked(HOST)

    async def test_models_dev_alone(
        self, client: httpx.AsyncClient, seeded: Seeded, setup: _Setup
    ) -> None:
        rows, _ = await _discover(client, seeded, TICK + "&public_source=models_dev")
        assert _rates(rows["lite-higher"]) == (1, 2)
        assert _rates(rows["only-lite"]) == (None, None)
        assert not setup.asked(GITHUB)

    async def test_another_word_is_refused(
        self, client: httpx.AsyncClient, seeded: Seeded, setup: _Setup
    ) -> None:
        url = f"/api/admin/models/discover?provider_id={seeded.provider.id}{TICK}"
        response = await client.get(url + "&public_source=cheapest")
        assert response.status_code == 400, response.text

    async def test_the_providers_own_price_wins(
        self, client: httpx.AsyncClient, seeded: Seeded, setup: _Setup
    ) -> None:
        priced = {"id": "mixed", "pricing": {"input": 5, "output": 6, "currency": "EUR"}}
        setup.listing = {"data": [priced]}
        rows, _ = await _discover(client, seeded)
        assert (_rates(rows["mixed"]), rows["mixed"]["price_source"]) == ((5, 6), "provider")
        assert not setup.asked(HOST)
        assert not setup.asked(GITHUB)

    async def test_nothing_about_us_is_sent_to_models_dev(
        self, client: httpx.AsyncClient, seeded: Seeded, setup: _Setup
    ) -> None:
        await _discover(client, seeded)
        (request,) = setup.asked(HOST)
        assert str(request.url) == "https://models.dev/api.json"
        assert request.method == "GET"
        assert request.content == b""
        assert "authorization" not in request.headers
        assert "x-api-key" not in request.headers

    @pytest.mark.parametrize(
        ("source", "rates"),
        [("both", (9, 4)), ("litellm", (3, 4)), ("models_dev", (9, 2))],
    )
    async def test_import_writes_what_the_preview_showed(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        setup: _Setup,
        session: AsyncSession,
        source: str,
        rates: tuple[int, int],
    ) -> None:
        query = f"{TICK}&public_source={source}"
        results = await _import(client, seeded, "mixed", "typed", "free", query=query)
        assert results["mixed"]["price_source"] == "community"
        assert results["free"]["imported"] is False
        assert "public" in results["free"]["reason"]
        stored = await _stored(session)
        assert (stored["mixed"].input_per_mtok, stored["mixed"].output_per_mtok) == rates
        assert stored["mixed"].source is PriceSource.COMMUNITY
        assert stored["typed"].source is PriceSource.HINT
        assert "free" not in stored


class TestOneSourceDown:
    """A list that cannot be read never lowers a price: nothing is filled."""

    @pytest.mark.parametrize("down", ["dev", "community"])
    @pytest.mark.parametrize("broken", DOWN)
    async def test_both_fills_nothing_and_says_what_to_do(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        setup: _Setup,
        session: AsyncSession,
        down: str,
        broken: httpx.Response,
    ) -> None:
        setattr(setup, down, broken)
        rows, body = await _discover(client, seeded)
        assert {_rates(r) for n, r in rows.items() if n != "typed"} == {(None, None)}
        # A typed price is not from a public list.
        assert _rates(rows["typed"]) == (11, 12)
        (warning,) = body["warnings"]
        assert ("models.dev" if down == "dev" else "LiteLLM") in warning
        assert "try again" in warning.lower()
        assert "For more information" not in warning
        assert "public" in rows["mixed"]["blocked_reason"]
        results = await _import(client, seeded, "mixed", "typed")
        assert results["mixed"]["imported"] is False
        assert results["mixed"]["reason"] == warning
        assert results["typed"]["imported"] is True
        assert results["typed"]["warnings"] == []
        assert set(await _stored(session)) == {SEEDED, "typed"}

    @pytest.mark.parametrize("down", ["dev", "community"])
    async def test_a_list_lost_between_preview_and_import_writes_nothing_lower(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        setup: _Setup,
        session: AsyncSession,
        down: str,
    ) -> None:
        rows, _ = await _discover(client, seeded)
        assert _rates(rows["mixed"]) == (9, 4)
        setattr(setup, down, httpx.Response(503))
        results = await _import(client, seeded, "mixed")
        assert results["mixed"]["imported"] is False
        assert set(await _stored(session)) == {SEEDED}

    async def test_a_typed_price_imports_while_a_list_is_down(
        self, client: httpx.AsyncClient, seeded: Seeded, setup: _Setup, session: AsyncSession
    ) -> None:
        setup.dev = httpx.Response(503)
        url = f"/api/admin/models/import?provider_id={seeded.provider.id}{TICK}"
        typed = {"input_per_mtok": "20", "output_per_mtok": "30", "currency": "USD"}
        body = {"models": [{"upstream_model": "mixed", "manual_price": typed}]}
        (result,) = (await client.post(url, json=body)).json()["results"]
        assert (result["imported"], result["price_source"]) == (True, "manual")
        assert result["warnings"] == []

    @pytest.mark.parametrize(
        ("source", "name"), [("litellm", "LiteLLM"), ("models_dev", "models.dev")]
    )
    async def test_a_single_source_down_leaves_the_models_unpriced(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        setup: _Setup,
        session: AsyncSession,
        source: str,
        name: str,
    ) -> None:
        setup.community = setup.dev = httpx.Response(503)
        query = f"{TICK}&public_source={source}"
        rows, body = await _discover(client, seeded, query)
        assert _rates(rows["mixed"]) == (None, None)
        assert _rates(rows["typed"]) == (11, 12)
        (warning,) = body["warnings"]
        assert name in warning
        results = await _import(client, seeded, "mixed", query=query)
        assert results["mixed"]["imported"] is False
        assert results["mixed"]["reason"] == warning
        assert set(await _stored(session)) == {SEEDED}

    async def test_both_down_names_both(
        self, client: httpx.AsyncClient, seeded: Seeded, setup: _Setup, session: AsyncSession
    ) -> None:
        setup.community = setup.dev = httpx.Response(503)
        _, body = await _discover(client, seeded)
        assert len(body["warnings"]) == 2
        results = await _import(client, seeded, "mixed")
        assert results["mixed"]["imported"] is False
        assert set(await _stored(session)) == {SEEDED}


class TestWhatModelsDevRejects:
    """A model models.dev knows better than to price per token is not priced from
    LiteLLM alone under "both"."""

    @pytest.mark.parametrize(
        "model",
        [
            {"type": "image", "cost": {"input": 1, "output": 2}},
            {"cost": {"input": "?", "output": 2}},
            {"cost": "free"},
            {
                "cost": {"input": 1, "output": 2, "input_audio": 9},
                "modalities": {"input": ["text", "audio"]},
            },
        ],
    )
    async def test_both_gives_it_no_price(
        self, client: httpx.AsyncClient, seeded: Seeded, setup: _Setup, model: dict[str, Any]
    ) -> None:
        setup.dev = {"acme": {"models": {"mixed": model}}}
        rows, body = await _discover(client, seeded)
        assert _rates(rows["mixed"]) == (None, None)
        assert _rates(rows["only-lite"]) == (3, 4)
        assert body["warnings"] == []
        results = await _import(client, seeded, "mixed")
        assert results["mixed"]["imported"] is False
        # Chosen alone, LiteLLM's word is taken.
        rows, _ = await _discover(client, seeded, TICK + "&public_source=litellm")
        assert _rates(rows["mixed"]) == (3, 4)

    @pytest.mark.parametrize("cost", [None, {}, {"output": 1}, {"input": 0, "output": 0}])
    async def test_a_model_it_merely_has_no_price_for_takes_litellms(
        self, client: httpx.AsyncClient, seeded: Seeded, setup: _Setup, cost: Any
    ) -> None:
        setup.dev = {"acme": {"models": {"mixed": {"cost": cost} if cost is not None else {}}}}
        rows, _ = await _discover(client, seeded)
        assert _rates(rows["mixed"]) == (3, 4)


class TestTheNames:
    """Which entry of each list a provider type reads."""

    async def _linked(
        self,
        app: object,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
        tmp_path: Path,
        plugin: str,
    ) -> _Setup:
        made = _Setup()
        made.dev = {**DEV, "cortecs": DEV["acme"], "generic": DEV["acme"]}
        made.community = _lite({"only-lite": (3, 4)}, tag=plugin)
        entry = f"providers:\n  - {{id: sourced, name: S, plugin: {plugin}}}\n"
        await made.link(app, session_factory, seeded, tmp_path, entry=entry, plugin=plugin)
        return made

    async def test_without_tags_the_types_own_name_is_used(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        await self._linked(app, session_factory, seeded, tmp_path, "cortecs")
        rows, body = await _discover(client, seeded)
        assert rows["only-lite"]["price_lists"] == ["litellm"]
        assert rows["only-dev"]["price_lists"] == ["models_dev"]
        assert body["warnings"] == []

    async def test_a_generic_provider_reads_no_models_dev_entry_by_its_types_name(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        made = await self._linked(app, session_factory, seeded, tmp_path, "generic")
        rows, body = await _discover(client, seeded)
        assert rows["only-dev"]["input_per_mtok"] is None
        assert body["warnings"] == []
        assert not made.asked(HOST)

    async def test_a_named_entry_that_models_dev_lacks_is_reported(
        self, client: httpx.AsyncClient, seeded: Seeded, setup: _Setup
    ) -> None:
        setup.dev = {"other": {"models": {"m": {}}}}
        _, body = await _discover(client, seeded)
        (warning,) = body["warnings"]
        assert "acme" in warning
        assert "models_dev_tag" in warning
        assert "try again" not in warning.lower()


class TestRefresh:
    """A refresh reads the provider's own prices and nothing else."""

    @pytest.mark.parametrize("upstream", ["typed", "mixed"])
    async def test_neither_the_file_nor_a_public_list_is_used(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        setup: _Setup,
        session_factory: async_sessionmaker[AsyncSession],
        session: AsyncSession,
        upstream: str,
    ) -> None:
        async with session_factory() as db:
            model = await db.get(ModelDef, seeded.model.id)
            assert model is not None
            model.upstream_model = upstream
            await db.commit()
        url = f"/api/admin/providers/{seeded.provider.id}/price-refresh"
        body = (await client.post(url, json={})).json()
        assert body["applied"] == 0
        assert [i["status"] for i in body["items"]] == ["unpriced"]
        assert len((await session.execute(select(ModelPrice))).scalars().all()) == 1
        assert not setup.asked(HOST)
        assert not setup.asked(GITHUB)


class TestTheShippedOllamaCloudEntry:
    def test_it_names_both_lists_and_types_no_price(self) -> None:
        entry = load_catalogue(override_dir=None).entries["ollama-cloud"]
        assert entry.plugin == "ollama_cloud"
        assert entry.base_url == "https://ollama.com/v1"
        assert (entry.price_file_tag, entry.models_dev_tag) == ("ollama", "ollama-cloud")
        assert entry.prices == ()
        assert any("estimate" in note for note in entry.notes)
