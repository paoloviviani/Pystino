"""``price_source``: prices from models.dev for a provider that publishes none.

This is money code. The dangerous directions are a model imported free and a
model billed below what the provider charges, so most of what is asserted here
is what must stay unpriced, and which of two figures wins.
"""

from __future__ import annotations

from datetime import date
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
            "providers:\n  - {id: a, name: A, plugin: generic, price_source: models.dev/one}\n",
        )
        _file(over, "providers:\n  - {id: a, price_source: models.dev/two-2.x_y}\n")
        entry = load_catalogue(builtin_dir=builtin, override_dir=over).entries["a"]
        assert entry.price_source == "models.dev/two-2.x_y"
        assert entry.origins["price_source"].layer == "override"

    @pytest.mark.parametrize(
        "value",
        [
            "models.dev",
            "models.dev/",
            "litellm/openai",
            "models.dev/A",
            "models.dev/a/b",
            "https://models.dev/a",
            "models.dev/a b",
        ],
    )
    def test_only_a_models_dev_entry_id_is_accepted(self, tmp_path: Path, value: str) -> None:
        _file(
            tmp_path,
            f'providers:\n  - {{id: a, name: A, plugin: generic, price_source: "{value}"}}\n',
        )
        with pytest.raises(CatalogueError, match="price_source"):
            load_catalogue(builtin_dir=tmp_path)

    def test_a_server_of_ones_own_refuses_it(self, tmp_path: Path) -> None:
        _file(
            tmp_path,
            "providers:\n  - {id: a, name: A, plugin: vllm, price_source: models.dev/a}\n",
        )
        with pytest.raises(CatalogueError, match="price_source"):
            load_catalogue(builtin_dir=tmp_path)


def _parse(models: dict[str, Any], facts: dict[str, Any] | None = None) -> dict[str, Any]:
    return {p.model_id: p for p in parse_models_dev_catalogue(_dev(models), "acme", facts or {})}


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

LISTING = {"data": [{"id": i} for i in ("typed", "dev", "own", "nobody", "lite")]}
DEV = _dev(
    {
        "typed": {"input": 0.1, "output": 0.2},
        "dev": {"input": 1, "output": 2},
        "own": {"input": 100, "output": 200},
        "not-listed": {"input": 1, "output": 2},
    }
)
COMMUNITY = {
    name: {
        "litellm_provider": "acme-lite",
        "input_cost_per_token": 0.000007,
        "output_cost_per_token": 0.000008,
        "mode": "chat",
    }
    for name in ("typed", "dev", "lite")
}
OURS = """
providers:
  - id: sourced
    name: Sourced
    plugin: generic
    price_source: models.dev/acme
    price_file_tag: acme-lite
    prices:
      typed: [{effective_from: 2020-01-01, input_per_mtok: "3", output_per_mtok: "4",
               currency: USD}]
"""


class _Setup:
    """The seeded provider linked to an entry with ``price_source``."""

    dev: Any = DEV
    listing: Any = LISTING
    seen: list[httpx.Request]

    async def link(
        self,
        app: object,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
        tmp_path: Path,
    ) -> None:
        self.seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.seen.append(request)
            if request.url.host == HOST:
                if isinstance(self.dev, httpx.Response):
                    return self.dev
                return httpx.Response(200, json=self.dev)
            if request.url.host == "raw.githubusercontent.com":
                return httpx.Response(200, json=COMMUNITY)
            return httpx.Response(200, json=self.listing)

        app.state.control_http = httpx.AsyncClient(  # type: ignore[attr-defined]
            transport=httpx.MockTransport(handler)
        )
        app.state.catalogue = load_catalogue(builtin_dir=_file(tmp_path, OURS))  # type: ignore[attr-defined]
        async with session_factory() as db:
            provider = await db.get(Provider, seeded.provider.id)
            assert provider is not None
            provider.catalogue_id, provider.plugin = "sourced", "generic"
            await db.commit()
        as_user(app, await make_admin(session_factory, seeded))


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


DOWN = [
    httpx.Response(503),
    httpx.Response(200, content=b"<html>not json"),
    httpx.Response(200, json={"somebody-else": {}}),
]


class TestDiscoverAndImport:
    async def _rows(
        self, client: httpx.AsyncClient, seeded: Seeded, query: str = ""
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        url = f"/api/admin/models/discover?provider_id={seeded.provider.id}{query}"
        response = await client.get(url)
        assert response.status_code == 200, response.text
        body = response.json()
        return {r["upstream_model"]: r for r in body["available"]}, body

    async def test_the_file_then_models_dev_without_the_tick(
        self, client: httpx.AsyncClient, seeded: Seeded, setup: _Setup
    ) -> None:
        rows, body = await self._rows(client, seeded)
        assert set(rows) == {"typed", "dev", "own", "nobody", "lite"}
        assert (Decimal(rows["typed"]["input_per_mtok"]), rows["typed"]["price_source"]) == (
            Decimal(3),
            "hint",
        )
        assert (Decimal(rows["dev"]["input_per_mtok"]), rows["dev"]["price_source"]) == (
            Decimal(1),
            "models_dev",
        )
        assert rows["dev"]["currency"] == "USD"
        assert rows["nobody"]["input_per_mtok"] is None
        assert rows["lite"]["input_per_mtok"] is None
        assert body["warnings"] == []
        assert not [r for r in setup.seen if r.url.host == "raw.githubusercontent.com"]

    async def test_litellm_comes_last_and_only_when_ticked(
        self, client: httpx.AsyncClient, seeded: Seeded, setup: _Setup
    ) -> None:
        rows, _ = await self._rows(client, seeded, "&fill_missing_prices=true")
        assert Decimal(rows["typed"]["input_per_mtok"]) == Decimal(3)
        assert Decimal(rows["dev"]["input_per_mtok"]) == Decimal(1)
        assert (Decimal(rows["lite"]["input_per_mtok"]), rows["lite"]["price_source"]) == (
            Decimal(7),
            "community",
        )

    async def test_the_providers_own_price_wins(
        self, client: httpx.AsyncClient, seeded: Seeded, setup: _Setup
    ) -> None:
        priced = {"id": "own", "pricing": {"input": 5, "output": 6, "currency": "EUR"}}
        setup.listing = {"data": [priced]}
        rows, _ = await self._rows(client, seeded)
        assert (Decimal(rows["own"]["input_per_mtok"]), rows["own"]["price_source"]) == (
            Decimal(5),
            "provider",
        )
        # Nothing left to price, so models.dev is not asked.
        assert not [r for r in setup.seen if r.url.host == HOST]

    async def test_nothing_about_us_is_sent_to_models_dev(
        self, client: httpx.AsyncClient, seeded: Seeded, setup: _Setup
    ) -> None:
        await self._rows(client, seeded)
        (request,) = [r for r in setup.seen if r.url.host == HOST]
        assert str(request.url) == "https://models.dev/api.json"
        assert request.method == "GET"
        assert request.content == b""
        assert "authorization" not in request.headers
        assert "x-api-key" not in request.headers

    async def test_import_records_who_supplied_each_price(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        setup: _Setup,
        session: AsyncSession,
    ) -> None:
        response = await client.post(
            f"/api/admin/models/import?provider_id={seeded.provider.id}",
            json={"models": [{"upstream_model": m} for m in ("typed", "dev", "nobody")]},
        )
        results = {r["upstream_model"]: r for r in response.json()["results"]}
        assert results["dev"]["price_source"] == "models_dev"
        assert results["nobody"]["imported"] is False
        assert "models.dev" in results["nobody"]["reason"]
        rows = (
            await session.execute(
                select(ModelDef.upstream_model, ModelPrice.source).join(
                    ModelPrice, ModelPrice.model_id == ModelDef.id
                )
            )
        ).all()
        sources = dict(rows)
        assert sources["typed"] is PriceSource.HINT
        assert sources["dev"] is PriceSource.MODELS_DEV
        assert "nobody" not in sources

    @pytest.mark.parametrize("broken", DOWN)
    async def test_without_models_dev_the_rest_works_and_the_admin_is_told(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        setup: _Setup,
        broken: httpx.Response,
    ) -> None:
        setup.dev = broken
        rows, body = await self._rows(client, seeded)
        assert Decimal(rows["typed"]["input_per_mtok"]) == Decimal(3)
        assert rows["dev"]["input_per_mtok"] is None
        assert rows["dev"]["price_source"] is None
        (warning,) = body["warnings"]
        assert "models.dev" in warning

        response = await client.post(
            f"/api/admin/models/import?provider_id={seeded.provider.id}",
            json={"models": [{"upstream_model": "typed"}, {"upstream_model": "dev"}]},
        )
        results = {r["upstream_model"]: r for r in response.json()["results"]}
        assert results["typed"]["imported"] is True
        assert results["dev"]["imported"] is False
        assert results["dev"]["reason"] == warning


class TestRefresh:
    async def _stored(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
        upstream: str,
    ) -> None:
        async with session_factory() as db:
            model = await db.get(ModelDef, seeded.model.id)
            assert model is not None
            model.upstream_model = upstream
            await db.commit()

    @pytest.mark.parametrize(
        ("upstream", "rate", "source"),
        [("typed", "3", PriceSource.HINT), ("dev", "1", PriceSource.MODELS_DEV)],
    )
    async def test_the_file_then_models_dev(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        setup: _Setup,
        session_factory: async_sessionmaker[AsyncSession],
        session: AsyncSession,
        upstream: str,
        rate: str,
        source: PriceSource,
    ) -> None:
        await self._stored(session_factory, seeded, upstream)
        url = f"/api/admin/providers/{seeded.provider.id}/price-refresh"
        body = (await client.post(url, json={})).json()
        assert body["applied"] == 1
        latest = (
            (await session.execute(select(ModelPrice).order_by(ModelPrice.effective_from.desc())))
            .scalars()
            .first()
        )
        assert latest is not None
        assert (latest.input_per_mtok, latest.source) == (Decimal(rate), source)
        assert not [r for r in setup.seen if r.url.host == "raw.githubusercontent.com"]

    async def test_a_model_with_neither_keeps_its_stored_price(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        setup: _Setup,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        await self._stored(session_factory, seeded, "nobody")
        url = f"/api/admin/providers/{seeded.provider.id}/price-refresh"
        body = (await client.post(url, json={})).json()
        assert body["applied"] == 0
        assert [i["status"] for i in body["items"]] == ["unpriced"]

    @pytest.mark.parametrize("broken", DOWN)
    async def test_without_models_dev_nothing_is_written(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        setup: _Setup,
        session_factory: async_sessionmaker[AsyncSession],
        session: AsyncSession,
        broken: httpx.Response,
    ) -> None:
        setup.dev = broken
        await self._stored(session_factory, seeded, "dev")
        url = f"/api/admin/providers/{seeded.provider.id}/price-refresh"
        response = await client.post(url, json={})
        assert response.status_code == 502, response.text
        assert "models.dev" in response.text
        assert len((await session.execute(select(ModelPrice))).scalars().all()) == 1


class TestTheShippedOllamaCloudEntry:
    def test_it_is_built_in_and_describes_chat_models_only(self) -> None:
        entry = load_catalogue(override_dir=None).entries["ollama-cloud"]
        assert entry.plugin == "generic"
        assert entry.base_url == "https://ollama.com/v1"
        assert entry.price_source == "models.dev/ollama-cloud"
        assert entry.thinking_field == "reasoning"
        assert len(entry.models) == 29
        assert not [name for name in entry.models if name.startswith("clef")]
        for name, facts in entry.models.items():
            assert facts.context_window and "text" in (facts.input_modalities or ()), name
            assert facts.features == ("tools", "reasoning"), name

    @pytest.mark.parametrize(
        ("model", "rates"),
        [
            ("deepseek-v4.1-flash", ("0.30", "0.006", "1.20")),
            ("deepseek-v4.1-flash:1017", ("0.30", "0.006", "1.20")),
            ("deepseek-v4.1-flash:1214", ("0.30", "0.006", "1.20")),
            ("deepseek-v4-pro:0813", ("1.32", "0.044", "3.96")),
            ("beam", ("0.125", "0.015", "0.40")),
            ("mistral-large-4", ("0.70", "0.07", "2.10")),
        ],
    )
    def test_the_prices_typed_over_models_dev(
        self, model: str, rates: tuple[str, str, str]
    ) -> None:
        entry = load_catalogue(override_dir=None).entries["ollama-cloud"]
        hint = entry.price_hint_for(model, date(2027, 1, 1))
        assert hint is not None
        assert (hint.input_per_mtok, hint.cache_read_per_mtok, hint.output_per_mtok) == tuple(
            Decimal(r) for r in rates
        )
        assert hint.currency == "USD"


class TestImportingFromTheShippedOllamaCloudEntry:
    async def test_deepseek_is_billed_at_peak_and_a_decision_model_is_not_priced(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        setup = _Setup()
        # Trimmed from Ollama's /v1/models and models.dev, 2027-01-01.
        setup.listing = {
            "data": [
                {"id": i, "object": "model", "owned_by": "ollama"}
                for i in ("deepseek-v4.1-flash", "glm-5.3", "clef:27b")
            ]
        }
        setup.dev = {
            "ollama-cloud": {
                "models": {
                    "deepseek-v4.1-flash": {
                        "cost": {"input": 0.15, "output": 0.6, "cache_read": 0.003}
                    },
                    "glm-5.3": {"cost": {"input": 1.4, "output": 4.4, "cache_read": 0.26}},
                }
            }
        }
        await setup.link(app, session_factory, seeded, tmp_path)
        app.state.catalogue = load_catalogue(override_dir=None)  # type: ignore[attr-defined]
        async with session_factory() as db:
            provider = await db.get(Provider, seeded.provider.id)
            assert provider is not None
            provider.catalogue_id = "ollama-cloud"
            await db.commit()

        url = f"/api/admin/models/discover?provider_id={seeded.provider.id}"
        rows = {r["upstream_model"]: r for r in (await client.get(url)).json()["available"]}
        flash = rows["deepseek-v4.1-flash"]
        assert (Decimal(flash["input_per_mtok"]), flash["price_source"]) == (Decimal("0.3"), "hint")
        assert flash["context_window"] == 1048576
        assert {"reasoning", "tools"} <= set(flash["supported_features"])
        assert rows["glm-5.3"]["price_source"] == "models_dev"
        assert rows["clef:27b"]["input_per_mtok"] is None

        response = await client.post(
            f"/api/admin/models/import?provider_id={seeded.provider.id}",
            json={"models": [{"upstream_model": "clef:27b"}]},
        )
        (clef,) = response.json()["results"]
        assert clef["imported"] is False
        assert "no price for it" in clef["reason"]
