"""ADR 0136: the unified search request translated per vendor.

Plugin tests build the request and read the answer against fixtures shaped
like each vendor's documented schema (no live calls: no vendor keys here); the
route tests run the whole pipeline against the fake upstream.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from conftest import FakeUpstream, Seeded, without_charge
from gateway.models import GroupModelAccess, SearchPrice, UsageRecord
from gateway.plugins.edenai_search import EdenAISearchPlugin
from gateway.plugins.exa import ExaSearchPlugin
from gateway.plugins.linkup import LinkupSearchPlugin
from gateway.plugins.search import SearchQuery, vendor_error
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_search_surface import add_backend, latest_record, linkup_body
from test_unified_search import add_search_alias, set_policy

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def q(**kw: Any) -> SearchQuery:
    return SearchQuery(query="eu cloud", **kw)


class TestLinkup:
    plugin = LinkupSearchPlugin()

    def test_filters_and_freshness_map_to_linkups_fields(self) -> None:
        t = self.plugin.translate_search(
            q(
                freshness="week",
                include_domains=("a.org",),
                exclude_domains=("b.org",),
                max_results=3,
            ),
            NOW,
        )
        assert t.body == {
            "q": "eu cloud",
            "depth": "standard",
            "outputType": "searchResults",
            "maxResults": 3,
            "includeDomains": ["a.org"],
            "excludeDomains": ["b.org"],
            "fromDate": "2026-11-26",
        }
        assert t.warnings == []
        assert t.tier is None

    def test_what_linkup_cannot_do_is_a_warning_not_silence(self) -> None:
        t = self.plugin.translate_search(
            q(language="fr", include_text=True, freshness="day", vendor={"x": 1}), NOW
        )
        text = " ".join(t.warnings)
        assert "language is not supported" in text
        assert "no full-page text" in text
        assert "freshness=day was widened" in text
        assert "'x'" in text
        assert "language" not in str(t.body)

    def test_text_is_the_extract_and_images_are_skipped(self) -> None:
        payload = {
            "results": [
                {
                    "type": "text",
                    "name": "A",
                    "url": "https://a",
                    "content": "ext",
                    "publishedAt": "2026-11-01",
                },
                {"type": "image", "name": "I", "url": "https://img"},
            ]
        }
        reading = self.plugin.read_search(payload, q(include_text=True))
        assert reading.results == [
            {
                "title": "A",
                "url": "https://a",
                "snippet": "ext",
                "text": "ext",
                "published_at": "2026-11-01",
            }
        ]


class TestExa:
    plugin = ExaSearchPlugin()

    def test_default_request_is_unchanged_and_asks_for_no_text(self) -> None:
        t = self.plugin.translate_search(q(max_results=4), NOW)
        assert t.body == {"query": "eu cloud", "numResults": 4}
        assert t.tier is None

    def test_text_asks_for_contents_and_sets_the_text_tier(self) -> None:
        t = self.plugin.translate_search(
            q(
                include_text=True,
                freshness="month",
                include_domains=("a.org",),
                vendor={"country": "fr", "category": "news", "bogus": 1},
            ),
            NOW,
        )
        assert t.body["contents"] == {"text": {"maxCharacters": 4000}}
        assert t.body["startPublishedDate"] == "2026-11-03T12:00:00.000Z"
        assert t.body["includeDomains"] == ["a.org"]
        assert t.body["userLocation"] == "FR"
        assert t.body["category"] == "news"
        assert t.tier == "text"
        assert t.warnings == ["vendor field 'bogus' is not recognised by exa and was ignored."]

    def test_language_is_a_warning(self) -> None:
        t = self.plugin.translate_search(q(language="de"), NOW)
        assert t.warnings == ["language is not supported by exa and was ignored."]
        assert "de" not in str(t.body)

    def test_response_is_normalised_with_text_score_date_and_cost(self) -> None:
        payload = {
            "results": [
                {
                    "title": "T",
                    "url": "https://a",
                    "text": "word " * 200,
                    "publishedDate": "2026-11-02T00:00:00.000Z",
                    "score": 0.5,
                },
                {"title": "no url"},
            ],
            "costDollars": {"total": 0.012},
        }
        reading = self.plugin.read_search(payload, q(include_text=True))
        (r,) = reading.results
        assert r["text"].startswith("word word")
        assert len(r["snippet"]) <= 300 and r["snippet"] != r["text"]
        assert r["published_at"] == "2026-11-02T00:00:00.000Z"
        assert r["score"] == 0.5
        assert reading.vendor == {"cost_usd": 0.012}

    def test_without_text_nothing_is_invented(self) -> None:
        reading = self.plugin.read_search(
            {"results": [{"title": "T", "url": "https://a", "text": "ignored"}]}, q()
        )
        assert "text" not in reading.results[0]


class TestEden:
    plugin = EdenAISearchPlugin()

    def test_default_engine_and_domains(self) -> None:
        t = self.plugin.translate_search(q(exclude_domains=("pinterest.com",)), NOW)
        assert t.body == {
            "query": "eu cloud",
            "model": "linkup",
            "max_results": 5,
            "search_domain_filter": ["-pinterest.com"],
        }
        assert t.warnings == []

    def test_the_engine_is_the_models_and_country_follows_it(self) -> None:
        t = self.plugin.translate_search(
            q(upstream_model="tavily", vendor={"country": "fr"}, include_domains=("a.org",)), NOW
        )
        assert t.body["model"] == "tavily"
        assert t.body["country"] == "FR"
        assert t.body["search_domain_filter"] == ["a.org"]
        assert t.warnings == []

    def test_country_on_an_engine_that_refuses_it_is_dropped_with_a_warning(self) -> None:
        t = self.plugin.translate_search(q(vendor={"country": "FR"}), NOW)
        assert "country" not in t.body
        assert "linkup engine" in t.warnings[0]

    def test_a_callers_vendor_engine_no_longer_selects_one(self) -> None:
        """The engine is the search model's: a request carrying the old
        `vendor.engine` runs the model's engine and says it was not read."""
        t = self.plugin.translate_search(q(upstream_model="tavily", vendor={"engine": "zai"}), NOW)
        assert t.body["model"] == "tavily"
        assert len(t.warnings) == 1
        assert "'engine' is no longer read" in t.warnings[0]
        assert "(tavily)" in t.warnings[0]

    def test_a_row_that_is_not_an_engine_runs_the_default(self) -> None:
        """The single anchor every Eden search provider had before engines were
        models (`upstream_model='search'`) keeps working, as linkup."""
        for legacy in ("search", None, "bing"):
            t = self.plugin.translate_search(q(upstream_model=legacy), NOW)
            assert t.body["model"] == "linkup"
            assert t.warnings == []

    def test_mixed_domains_keep_the_allow_list_and_warn(self) -> None:
        t = self.plugin.translate_search(
            q(include_domains=("a.org",), exclude_domains=("b.org",)), NOW
        )
        assert t.body["search_domain_filter"] == ["a.org"]
        assert "cannot mix" in t.warnings[0]

    def test_freshness_language_text_are_all_warned(self) -> None:
        t = self.plugin.translate_search(q(freshness="day", language="fr", include_text=True), NOW)
        assert len(t.warnings) == 3

    def test_reading_reports_engine_cost_and_dates(self) -> None:
        # The shape observed live on 2026-12-03 (POST /v3/search, tavily).
        payload = {
            "id": "9d1c",
            "provider": "tavily",
            "cost": 0.008,
            "results": [
                {
                    "title": "T",
                    "url": "https://a",
                    "snippet": "s",
                    "date": "2026-11-02T08:30:00Z",
                    "last_updated": None,
                },
                {"title": "dateless", "url": "https://b", "snippet": "", "date": None},
                {"title": "odd", "url": "https://c", "snippet": "", "date": "last Tuesday"},
                {"title": "bad"},
            ],
        }
        reading = self.plugin.read_search(payload, q())
        assert reading.results == [
            {"title": "T", "url": "https://a", "snippet": "s", "published_at": "2026-11-02"},
            {"title": "dateless", "url": "https://b", "snippet": ""},
            {"title": "odd", "url": "https://c", "snippet": ""},
        ]
        assert reading.vendor == {"engine": "tavily", "cost_usd": 0.008}

    def test_a_plain_date_is_kept(self) -> None:
        payload = {"results": [{"title": "T", "url": "https://a", "date": "2026-11-02"}]}
        assert self.plugin.read_search(payload, q()).results[0]["published_at"] == "2026-11-02"


class TestErrorEnvelope:
    def test_payment_challenge_by_status(self) -> None:
        status, body = vendor_error("exa", 402, None, {})
        assert status == 402
        assert body["error"]["code"] == "payment_required"
        assert "x402" in body["error"]["message"]

    def test_payment_challenge_by_header_even_on_another_status(self) -> None:
        status, body = vendor_error("linkup", 401, "no key", {"Payment-Required": "eyJ..."})
        assert (status, body["error"]["code"]) == (402, "payment_required")

    @pytest.mark.parametrize(
        ("vendor", "status", "code"),
        [
            (429, 429, "backend_rate_limited"),
            (401, 502, "backend_credentials_rejected"),
            (403, 502, "backend_credentials_rejected"),
            (400, 400, "search_request_rejected"),
            (422, 400, "search_request_rejected"),
            (500, 502, "backend_error"),
            (404, 502, "backend_error"),
        ],
    )
    def test_mapping(self, vendor: int, status: int, code: str) -> None:
        got, body = vendor_error("exa", vendor, "m", {})
        assert (got, body["error"]["code"], body["error"]["vendor_status"]) == (
            status,
            code,
            vendor,
        )
        assert body["error"]["type"] == "search_backend_error"


class TestRoute:
    async def test_linkup_request_built_from_the_unified_fields(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        anchor = await add_backend(session, seeded)
        await set_policy(session, seeded.group.id, anchor)
        fake_upstream.set_json(linkup_body(count=1))

        response = await client.post(
            "/v1/search",
            json={
                "query": "eu cloud",
                "model": "linkup",
                "include_domains": ["a.org"],
                "language": "fr",
            },
            headers=seeded.auth,
        )
        assert response.status_code == 200, response.text
        assert fake_upstream.last_body["includeDomains"] == ["a.org"]
        answer = response.json()
        assert answer["model"] == "linkup"
        assert answer["usage"] == {"requests": 1}
        assert answer["warnings"] == ["language is not supported by linkup and was ignored."]
        assert "text" not in answer["results"][0]

    async def test_model_and_backend_are_the_same_field_and_may_not_disagree(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        await add_backend(session, seeded)
        response = await client.post(
            "/v1/search",
            json={"query": "x", "model": "linkup", "backend": "exa"},
            headers=seeded.auth,
        )
        assert response.status_code == 400, response.text

    async def test_invalid_freshness_is_refused(
        self, client: httpx.AsyncClient, seeded: Seeded, session: AsyncSession
    ) -> None:
        await add_backend(session, seeded)
        response = await client.post(
            "/v1/search", json={"query": "x", "freshness": "decade"}, headers=seeded.auth
        )
        assert response.status_code == 400, response.text

    async def test_exa_text_records_the_text_tier_and_is_priced_by_it(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        anchor = await add_backend(session, seeded, plugin="exa")
        await set_policy(session, seeded.group.id, anchor)
        async with session.begin():
            for tier, amount in (("", "0.007"), ("text", "0.012")):
                session.add(
                    SearchPrice(
                        backend="exa",
                        tier=tier,
                        per_request=Decimal(amount),
                        currency="EUR",
                        effective_from=datetime(2026, 1, 1, tzinfo=UTC),
                    )
                )
        fake_upstream.set_json(
            {"results": [{"title": "T", "url": "https://a", "text": "full text here"}]}
        )

        plain = await client.post("/v1/search", json={"query": "x"}, headers=seeded.auth)
        assert plain.status_code == 200, plain.text
        assert "contents" not in fake_upstream.bodies[-1]
        assert (await latest_record(session)).own_search_tier is None

        rich = await client.post(
            "/v1/search", json={"query": "x", "include_text": True}, headers=seeded.auth
        )
        assert rich.status_code == 200, rich.text
        assert fake_upstream.last_body["contents"] == {"text": {"maxCharacters": 4000}}
        assert rich.json()["results"][0]["text"] == "full text here"
        assert without_charge(rich.json())["usage"] == {"requests": 1, "text_results": 1}
        record = await latest_record(session)
        assert record.own_search_tier == "text"
        assert record.own_search_requests == 1
        assert record.cost == Decimal("0.012")
        rows = (await session.execute(select(UsageRecord))).scalars().all()
        assert len(rows) == 2

    async def test_a_payment_challenge_is_surfaced_and_still_counted(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        anchor = await add_backend(session, seeded, plugin="exa")
        await set_policy(session, seeded.group.id, anchor)
        fake_upstream.set_json(
            {"tag": "X402_PAYMENT_REQUIRED", "accepts": [{"payTo": "0xabc"}]},
            status=402,
            headers={"payment-required": "eyJ4NDAyIjoxfQ=="},
        )

        response = await client.post("/v1/search", json={"query": "x"}, headers=seeded.auth)
        assert response.status_code == 402
        error = response.json()["error"]
        assert error["code"] == "payment_required"
        assert error["backend"] == "exa"
        assert "0xabc" not in response.text
        record = await latest_record(session)
        assert record.own_search_requests == 1
        assert record.upstream_status == 402

    async def test_eden_runs_the_models_engine_and_reports_it(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        anchor = await add_backend(session, seeded, plugin="edenai_search")
        # The model row is the engine (ADR 0136, Eden search follow-up).
        anchor.upstream_model = "tavily"
        await session.flush()
        await set_policy(session, seeded.group.id, anchor)
        fake_upstream.set_json(
            {
                "id": "1",
                "provider": "tavily",
                "cost": 0.008,
                "results": [
                    {
                        "title": "T",
                        "url": "https://a",
                        "snippet": "s",
                        "date": "2026-11-02",
                        "last_updated": None,
                    }
                ],
            }
        )

        response = await client.post(
            "/v1/search",
            json={"query": "x", "freshness": "week"},
            headers=seeded.auth,
        )
        assert response.status_code == 200, response.text
        assert fake_upstream.last_body["model"] == "tavily"
        answer = response.json()
        assert answer["backend"] == "edenai_search"
        assert answer["vendor"] == {"engine": "tavily", "cost_usd": 0.008}
        assert answer["results"][0]["published_at"] == "2026-11-02"
        assert answer["warnings"] == [
            "freshness is not supported by eden ai search and was ignored."
        ]
        assert (await latest_record(session)).own_search_backend == "edenai_search"

    async def test_a_plugin_without_the_translation_reports_every_extra_option(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        """Jina predates ADR 0136 and keeps the three-field protocol: nothing
        beyond query and count is honoured, and each option says so."""
        anchor = await add_backend(session, seeded, plugin="jina")
        await set_policy(session, seeded.group.id, anchor)
        from test_search_surface import jina_body

        fake_upstream.set_json(jina_body())
        response = await client.post(
            "/v1/search",
            json={"query": "x", "freshness": "day", "include_text": True},
            headers=seeded.auth,
        )
        assert response.status_code == 200, response.text
        assert len(response.json()["warnings"]) == 2
        assert set(fake_upstream.last_body) == {"q", "num"}

    async def test_the_passthrough_still_forwards_the_vendors_own_body_verbatim(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        await add_backend(session, seeded)
        fake_upstream.set_json({"vendor": "answer", "nothing": "normalised"})
        body = {"q": "x", "depth": "deep", "outputType": "searchResults", "fromDate": "2026-01-01"}

        response = await client.post("/v1/search/linkup", json=body, headers=seeded.auth)
        assert response.status_code == 200, response.text
        assert fake_upstream.last_body == body
        assert response.json() == {"vendor": "answer", "nothing": "normalised"}

        fake_upstream.set_json({"error": "insufficient credits"}, status=402)
        refused = await client.post("/v1/search/linkup", json=body, headers=seeded.auth)
        assert refused.status_code == 402
        assert refused.json() == {"error": "insufficient credits"}


class TestCapabilityAdvertised:
    """ADR 0136: a search backend's card says what the unified route does with
    it, so the chat reads it up front instead of probing for a 400."""

    async def _cards(self, client: httpx.AsyncClient, seeded: Seeded) -> dict[str, dict[str, Any]]:
        response = await client.get("/v1/models?include=search", headers=seeded.auth)
        assert response.status_code == 200, response.text
        return {card["id"]: card for card in response.json()["data"]}

    async def test_each_backend_states_its_options_and_vendor_fields(
        self, client: httpx.AsyncClient, seeded: Seeded, session: AsyncSession
    ) -> None:
        for plugin in ("linkup", "exa", "edenai_search", "jina"):
            await add_backend(session, seeded, plugin=plugin)
        cards = await self._cards(client, seeded)
        assert cards["linkup"]["search"] == {
            "unified": True,
            "default": False,
            "options": ["exclude_domains", "freshness", "include_domains", "include_text"],
            "vendor_fields": [],
        }
        assert cards["exa"]["search"]["vendor_fields"] == ["category", "country"]
        assert "include_text" in cards["exa"]["search"]["options"]
        assert cards["edenai_search"]["search"] == {
            "unified": True,
            "default": False,
            "options": ["exclude_domains", "include_domains"],
            # The legacy anchor runs linkup, which takes no country; the
            # per-engine cards are asserted in test_eden_search_engines.
            "vendor_fields": [],
        }
        # A backend with no translation is still unified (the route accepts the
        # options and warns) but acts on none.
        assert cards["jina"]["search"] == {
            "unified": True,
            "default": False,
            "options": [],
            "vendor_fields": [],
        }

    async def test_the_billing_groups_backend_is_marked_default(
        self, client: httpx.AsyncClient, seeded: Seeded, session: AsyncSession
    ) -> None:
        jina = await add_backend(session, seeded, plugin="jina")
        await add_backend(session, seeded)
        await set_policy(session, seeded.group.id, jina)

        cards = await self._cards(client, seeded)
        assert {name: card["search"]["default"] for name, card in cards.items()} == {
            "jina": True,
            "linkup": False,
        }
        for name, expected in (("jina", True), ("linkup", False)):
            one = await client.get(f"/v1/models/{name}", headers=seeded.auth)
            assert one.status_code == 200, one.text
            assert one.json()["search"]["default"] is expected

    async def test_nothing_is_default_when_the_group_is_off(
        self, client: httpx.AsyncClient, seeded: Seeded, session: AsyncSession
    ) -> None:
        await add_backend(session, seeded)
        cards = await self._cards(client, seeded)
        assert cards["linkup"]["search"]["default"] is False

    async def test_an_anonymous_caller_has_no_default(
        self, client: httpx.AsyncClient, seeded: Seeded, session: AsyncSession
    ) -> None:
        anchor = await add_backend(session, seeded)
        await set_policy(session, seeded.group.id, anchor)
        response = await client.get("/v1/models?include=search")
        assert response.status_code == 200, response.text
        assert [card["search"]["default"] for card in response.json()["data"]] == [False]

    async def test_an_alias_chosen_as_default_is_marked_and_not_its_target(
        self, client: httpx.AsyncClient, seeded: Seeded, session: AsyncSession
    ) -> None:
        target = await add_backend(session, seeded)
        alias = await add_search_alias(session, "web", target)
        session.add(GroupModelAccess(group_id=seeded.group.id, model_id=alias.id))
        await session.commit()
        await set_policy(session, seeded.group.id, alias)

        cards = await self._cards(client, seeded)
        assert cards["web"]["search"]["default"] is True
        assert cards["linkup"]["search"]["default"] is False
        one = await client.get("/v1/models/web", headers=seeded.auth)
        assert one.json()["search"]["default"] is True

    async def test_a_chat_model_has_no_search_capability(
        self, client: httpx.AsyncClient, seeded: Seeded
    ) -> None:
        response = await client.get("/v1/models", headers=seeded.auth)
        assert response.status_code == 200, response.text
        assert all(card["search"] is None for card in response.json()["data"])
