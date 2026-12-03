"""Eden AI web search, a search backend that is itself a router over engines.

Read at source on 2026-12-03 (no Eden AI key was available; nothing here was
observed against a live account, except the unauthenticated
``GET /v3/info/web/search``):

* ``https://www.edenai.co/docs/v3/expert-models/features/web/search`` — the
  ``web/search/{provider}`` feature on ``POST /v3/universal-ai``.
* ``https://www.edenai.co/docs/api-reference/search/search-with-provider.md``
  and ``.../search/search.md`` — the Perplexity-shaped ``POST /v3/search``
  (provider in the body ``model`` or in the path), which this plugin uses
  because its request and answer are flat and it is the documented route for
  exactly this job.
* ``https://www.edenai.co/docs/v3/llms/search-api.md`` — its field list.

What Eden's search takes and returns (``POST /v3/search``, bearer auth):

* ``query`` (required, at most 128 characters on ``deepseek``), ``model`` (the
  engine: ``deepseek``, ``firecrawl``, ``linkup``, ``perplexityai``,
  ``tavily``, ``zai`` per the docs on that date), ``max_results`` (1-20,
  default 10), ``search_domain_filter`` (up to 20 entries; a leading ``-``
  excludes; allow and deny **cannot be mixed**), ``country`` (ISO 3166-1
  alpha-2; **400 on linkup, deepseek and zai**). ``search_recency_filter``,
  the date filters and ``search_language_filter`` are refused with 422, and
  there is **no page-text option and no depth** on this route (``deep`` exists
  only on ``/v3/universal-ai``, and not on three engines).
* The answer: ``id``, ``results[]`` (``title``, ``url``, ``snippet``, ``date``,
  ``last_updated``), ``provider`` (the engine that ran) and ``cost`` (a number,
  USD). **Observed live 2026-12-03** with the owner's key (``linkup`` and
  ``tavily``, ``max_results`` 2): ``date`` *is* returned, although the docs say
  it is always null, and ``cost`` was 0.005 (linkup) and 0.008 (tavily) USD, so
  the unit is USD and Linkup is dearer than the docs' price list says. ``date``
  is mapped to ``published_at`` as an ISO date; an unparsable one is ignored,
  because the format was not recorded. A call without ``model`` answers 400
  ``invalid_parameter`` asking for a provider (this plugin always sends one),
  and ``GET /v3/search/models`` lists the six engines below. The cost is
  reported back as ``vendor.cost_usd`` for reconciliation and never billed from.
* Errors: the OpenAI envelope ``{"error": {...}}``; on Eden's own provider
  accounts 401/402/403/404/410 become 502 and rate limits 429.

The engine is a unified-request vendor field, ``vendor.engine``, because Eden
needs one named and engines differ in price (0.00075 to 0.01 USD a call on the
docs' list) and capability. Absent, ``linkup`` runs: the cheapest engine that
takes domain filters. An engine outside the known list is reported as a
warning and the default runs instead, rather than sending a name Eden would
404 on. Eden is one backend to the ledger: ``own_search_backend`` is this
plugin, whatever engine ran, and the engine is in the response's ``vendor``.

Self-contained: it shares no code with the Eden AI inference provider (PR #79,
plugin ``edenai``) and needs only a provider row of its own with an Eden key.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from typing import Any

from gateway.plugins.base import ProviderKind
from gateway.plugins.generic import GenericOpenAIPlugin
from gateway.plugins.search import (
    SearchQuery,
    SearchReading,
    TranslatedSearch,
    UnifiedSearchResult,
)

#: Engines the docs list for web search on 2026-12-03, and those that take a
#: ``country`` (the rest answer 400).
KNOWN_ENGINES = frozenset({"deepseek", "firecrawl", "linkup", "perplexityai", "tavily", "zai"})
_COUNTRY_ENGINES = frozenset({"tavily", "perplexityai", "firecrawl"})
DEFAULT_ENGINE = "linkup"


class EdenAISearchPlugin(GenericOpenAIPlugin):
    """Eden AI's search route: one key, six engines, results as title/url/snippet."""

    name = "edenai_search"
    label = "Eden AI (web search)"
    description = (
        "A web-search backend routed through Eden AI, which runs one of several "
        "search engines for you. Searches are metered as a count of requests; "
        "the engine is chosen per request."
    )
    kind = ProviderKind.SEARCH
    default_base_url: str | None = "https://api.edenai.run/v3"
    reports_authoritative_cost = False

    #: ADR 0136: what the model card advertises (`search_capability`).
    unified_options: frozenset[str] = frozenset({"include_domains", "exclude_domains"})
    vendor_fields: frozenset[str] = frozenset({"engine", "country"})

    search_path = "/search"

    def auth_headers(self, credential: str) -> Mapping[str, str]:
        return {"authorization": f"Bearer {credential}"}

    def search_headers(self) -> Mapping[str, str]:
        return {}

    def build_search_body(self, query: str, max_results: int) -> dict[str, Any]:
        return {"query": query, "model": DEFAULT_ENGINE, "max_results": max_results}

    def read_search_results(self, payload: Any) -> list[UnifiedSearchResult]:
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            return []
        out: list[UnifiedSearchResult] = []
        for entry in results:
            if not isinstance(entry, dict):
                continue
            url = entry.get("url")
            if not isinstance(url, str) or not url:
                continue
            title = entry.get("title")
            snippet = entry.get("snippet")
            item: UnifiedSearchResult = {
                "title": title if isinstance(title, str) and title else "untitled",
                "url": url,
                "snippet": snippet if isinstance(snippet, str) else "",
            }
            published = _iso_date(entry.get("date"))
            if published is not None:
                item["published_at"] = published
            out.append(item)
        return out

    def translate_search(self, query: SearchQuery, now: datetime | None = None) -> TranslatedSearch:
        vendor = dict(query.vendor)
        warnings: list[str] = []
        engine = DEFAULT_ENGINE
        requested = vendor.pop("engine", None)
        if isinstance(requested, str) and requested in KNOWN_ENGINES:
            engine = requested
        elif requested is not None:
            warnings.append(
                f"vendor engine {requested!r} is not one of {sorted(KNOWN_ENGINES)}; "
                f"{DEFAULT_ENGINE} ran instead."
            )
        body = self.build_search_body(query.query, query.max_results)
        body["model"] = engine
        if query.include_domains:
            body["search_domain_filter"] = list(query.include_domains)
            if query.exclude_domains:
                warnings.append(
                    "eden ai cannot mix include and exclude domains; exclude_domains was ignored."
                )
        elif query.exclude_domains:
            body["search_domain_filter"] = [f"-{d.lstrip('-')}" for d in query.exclude_domains]
        country = vendor.pop("country", None)
        if country is not None:
            if engine in _COUNTRY_ENGINES and isinstance(country, str) and len(country) == 2:
                body["country"] = country.upper()
            else:
                warnings.append(
                    f"vendor field 'country' is not supported by the {engine} engine "
                    "(or is not a two-letter code) and was ignored."
                )
        if query.freshness:
            warnings.append("freshness is not supported by eden ai search and was ignored.")
        if query.language:
            warnings.append("language is not supported by eden ai search and was ignored.")
        if query.include_text:
            warnings.append("eden ai search returns snippets only; include_text was ignored.")
        warnings.extend(
            f"vendor field {key!r} is not recognised by edenai_search and was ignored."
            for key in sorted(vendor)
        )
        return TranslatedSearch(body=body, warnings=warnings)

    def read_search(self, payload: Any, query: SearchQuery) -> SearchReading:
        vendor: dict[str, Any] = {}
        if isinstance(payload, dict):
            provider = payload.get("provider")
            if isinstance(provider, str) and provider:
                vendor["engine"] = provider
            cost = payload.get("cost")
            if isinstance(cost, int | float) and not isinstance(cost, bool):
                vendor["cost_usd"] = cost
        return SearchReading(results=self.read_search_results(payload), vendor=vendor)


def _iso_date(value: Any) -> str | None:
    """``value`` as an ISO date (``YYYY-MM-DD``), or ``None`` when it is not a
    string this can read. Eden's ``date`` format was not recorded, so ISO dates
    and date-times are taken and anything else is ignored rather than guessed."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        return datetime.fromisoformat(text).date().isoformat()
    except ValueError:
        pass
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return None
