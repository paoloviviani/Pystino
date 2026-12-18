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

**Each engine is its own search model** (ADR 0136, Eden search follow-up). Eden
needs an engine named on every request and the engines differ in price
(0.00075 to 0.01 USD a call on ``GET /v3/search/models``) and capability, so
which engine runs is an administrator's decision, not a caller's: the admin
imports the engines they want as search models (``linkup``, ``tavily``, ...),
grants and prices each like any other search backend, and the group's search
policy picks one. The model row's ``upstream_model`` is the engine; the
plugin reads it from ``SearchQuery.upstream_model`` and sends it as the
request's ``model``. Each engine's price is a ledger tier named after the
engine (``SearchPrice`` with ``backend='edenai_search'`` and ``tier=<engine>``),
falling back to a backend-wide price where an administrator set one before
engines were models, so no deployment loses its price. A row whose upstream id
is not an engine (the single anchor that every Eden search provider had,
``upstream_model='search'``) runs the default engine, ``linkup``: existing
configuration keeps working unchanged. The old per-request ``vendor.engine`` is
no longer read: it is ignored with a warning in the answer, because honouring
it would let a caller spend on an engine nobody granted it. Eden is still one
backend to the ledger: ``own_search_backend`` is this plugin whatever engine
ran, and the engine is in the response's ``vendor``.

Self-contained: it shares no code with the Eden AI inference provider (PR #79,
plugin ``edenai``) and needs only a provider row of its own with an Eden key.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from gateway.plugins.base import ProviderKind
from gateway.plugins.generic import GenericOpenAIPlugin
from gateway.plugins.search import (
    SearchModelOffer,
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

#: What each engine charged per request on ``GET /v3/search/models`` on
#: 2026-12-05 (USD; the list is public and needs no key). Kept as dated hints
#: for the day that list cannot be read, so Discover still offers the engines
#: with the figure Eden last published instead of none. Linkup was observed at
#: 0.005 on 2026-12-03 against 0.001 here: the list is what Eden publishes, the
#: ledger records what an administrator sets, and ``vendor.cost_usd`` in each
#: answer is how a gap like that is found.
PRICE_HINTS: dict[str, Decimal] = {
    "deepseek": Decimal("0.00075"),
    "firecrawl": Decimal("0.0038"),
    "linkup": Decimal("0.001"),
    "perplexityai": Decimal("0.001"),
    "tavily": Decimal("0.008"),
    "zai": Decimal("0.01"),
}


class EdenAISearchPlugin(GenericOpenAIPlugin):
    """Eden AI's search route: one key, six engines, results as title/url/snippet."""

    #: Serves no chat, so it cannot judge: no decision models.
    decisions = None

    name = "edenai_search"
    label = "Eden AI (web search)"
    description = (
        "A web-search backend routed through Eden AI, which runs one of several "
        "search engines for you. Searches are metered as a count of requests; "
        "each engine is its own search model, enabled and priced by an administrator."
    )
    kind = ProviderKind.SEARCH
    default_base_url: str | None = "https://api.edenai.run/v3"
    reports_authoritative_cost = False

    #: ADR 0136: what the model card advertises (`search_capability`), for an
    #: engine that takes a country. `capability_for` narrows it per engine.
    unified_options: frozenset[str] = frozenset({"include_domains", "exclude_domains"})
    vendor_fields: frozenset[str] = frozenset({"country"})

    search_path = "/search"

    #: Where Eden lists the engines and what each costs, under the base URL.
    search_models_path = "/search/models"
    #: The upstream id a new provider's first model row takes (the default
    #: engine): a search provider always has one model, the grant anchor.
    default_search_model = DEFAULT_ENGINE

    @staticmethod
    def engine_of(upstream_model: str | None) -> str:
        """The engine a model row runs: its upstream id, or the default for a
        row that predates engines-as-models (``upstream_model='search'``)."""
        return upstream_model if upstream_model in KNOWN_ENGINES else DEFAULT_ENGINE

    def price_tier(self, upstream_model: str | None) -> str:
        """The ledger tier an engine's requests are priced at."""
        return self.engine_of(upstream_model)

    def capability_for(self, upstream_model: str | None) -> tuple[frozenset[str], frozenset[str]]:
        """What the card of this engine's model advertises: unified options,
        and ``country`` only for the engines that take one."""
        engine = self.engine_of(upstream_model)
        fields = self.vendor_fields if engine in _COUNTRY_ENGINES else frozenset()
        return self.unified_options, fields

    def parse_search_models(self, payload: Any) -> list[SearchModelOffer]:
        """The engines of ``GET /v3/search/models`` with their per-request
        price. An entry that is not one of the known engines, or whose price is
        not a non-negative number in a single-request unit, is listed with no
        price rather than dropped (a model Eden offers is a model offered)."""
        entries = payload.get("data") if isinstance(payload, dict) else None
        offers: list[SearchModelOffer] = []
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict) or entry.get("id") not in KNOWN_ENGINES:
                continue
            pricing = entry.get("pricing")
            price: Decimal | None = None
            currency = "USD"
            if isinstance(pricing, dict) and pricing.get("price_unit_quantity") == 1:
                try:
                    amount = Decimal(str(pricing.get("price")))
                except (InvalidOperation, ValueError):
                    amount = None
                if amount is not None and amount.is_finite() and amount >= 0:
                    price = amount
                    if isinstance(pricing.get("currency"), str) and pricing["currency"]:
                        currency = pricing["currency"].upper()
            offers.append(SearchModelOffer(entry["id"], price, currency))
        return sorted(offers, key=lambda offer: offer.upstream_model)

    def search_model_hints(self) -> list[SearchModelOffer]:
        """The engines with the dated hint prices, for when the list is unreadable."""
        return [
            SearchModelOffer(engine, price, "USD", source="hint")
            for engine, price in sorted(PRICE_HINTS.items())
        ]

    def pin_passthrough(self, payload: dict[str, Any], upstream_model: str | None) -> str | None:
        """Make a passthrough body run the engine the caller was granted.

        The passthrough forwards the vendor's body verbatim, and Eden's body
        names the engine in ``model``; left alone, a caller granted one engine
        could send another and spend where nobody allowed it. A missing
        ``model`` is filled in with the granted engine; a different one is
        refused, and the returned text says which.
        """
        engine = self.engine_of(upstream_model)
        if payload.get("model") is None:
            payload["model"] = engine
            return None
        if payload["model"] != engine:
            return (
                f"This search model runs the {engine!r} engine; the body asked for "
                f"{payload['model']!r}. Use the search model for that engine."
            )
        return None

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
        engine = self.engine_of(query.upstream_model)
        requested = vendor.pop("engine", None)
        if requested is not None:
            # Not read, and said so: the engine is the search model's, chosen
            # by the administrator who enabled and priced it. Honouring a
            # caller's choice here would be spending on an engine nobody
            # granted, and silently dropping it would answer differently from
            # how the request was asked.
            warnings.append(
                f"vendor field 'engine' is no longer read: the engine is the search model's "
                f"({engine}). Choose the search model for the engine you want."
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
        return TranslatedSearch(body=body, warnings=warnings, tier=self.price_tier(engine))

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
