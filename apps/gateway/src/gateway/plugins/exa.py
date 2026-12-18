"""Exa, a web-search backend.

Under the passthrough design (ADR 0071) this plugin is configuration, not
translation: it names the endpoint path and how the stored credential is
presented. Everything else about Exa — the ``query``/``type``/``numResults``
request fields, the ``results[].title``/``summary`` response shape — is the
caller's business, and this deployment's caller is the chat, which owns the
adapter. The facts the adapter needs were read at source on 2026-09-11 from
``https://api.exa.ai/openapi.json`` (``info.version`` 2.0.0), and one of them
is a trap worth recording here rather than losing:

* A *different* copy of that document — the one a documentation-rendering
  fetch follows — still serves the old three-value search-type enum
  ``neural``/``keyword``/``auto``. Implementing against that would produce a
  400 on every request at the dearer tiers. The live document is
  authoritative: ``type`` is ``instant``, ``fast``, ``auto``, ``deep-lite``,
  ``deep``, ``deep-reasoning``, defaulting to ``auto``.
* Without ``contents``, Exa returns links and titles and no text whatsoever —
  text is a separate charge on the same call, so an adapter wanting passages
  asks for ``contents: {"text": true}`` deliberately.
* The response carries ``costDollars``, whose own description says it is not
  an invoice record. It is read, if at all, to be logged and reconciled
  against — never billed from.

ADR 0136 adds a translation beside that, re-read from the same live
document on 2026-12-03 (``info.version`` 2.0.0): ``numResults`` is 1-100 (the
unified route caps it at ten), ``includeDomains``/``excludeDomains`` are string
arrays (up to 1200), ``startPublishedDate`` is an ISO 8601 date-time,
``userLocation`` takes a two-letter country, ``category`` is one of
``company``/``publication``/``news``/``personal site``/``financial report``/
``people`` (``company`` and ``people`` refuse date filters, ``people`` refuses
``excludeDomains``: Exa answers 400, which the route normalises), and
``contents.text`` is a boolean or an object with ``maxCharacters``. The result
fields ``publishedDate`` and ``score`` are from Exa's public documentation and
were *not* re-read from the schema (the fetch did not reach ``SearchResult``).
What Exa **cannot** do here: no language filter (``userLocation`` is a country,
reachable through the vendor field ``country``), and no snippet unless contents
are requested: without ``include_text`` a result is a title and a link, as the
old route's was. ``include_text`` asks for ``contents.text`` capped at
``_TEXT_CHARACTERS`` and records the ledger tier ``text``, because that is the
extra charge the trap above describes and the tier is how an administrator
prices it.

Exa has moved to per-call payment (an ``x402`` challenge on an unfunded key),
which the gateway passes through verbatim like any other vendor answer.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from gateway.plugins.base import ProviderKind
from gateway.plugins.generic import GenericOpenAIPlugin
from gateway.plugins.search import (
    SearchQuery,
    SearchReading,
    TranslatedSearch,
    UnifiedSearchResult,
)

#: How much page text one result may carry: enough to answer from, small enough
#: that ten results stay a reasonable response.
_TEXT_CHARACTERS = 4000
#: The snippet derived from text when Exa supplies no summary.
_SNIPPET_CHARACTERS = 300


class ExaSearchPlugin(GenericOpenAIPlugin):
    """Exa's search API: ranked pages, with text as a separate charge."""

    #: Serves no chat, so it cannot judge: no decision models.
    decisions = None

    name = "exa"
    label = "Exa (web search)"
    description = (
        "A web-search backend, not an inference endpoint. Searches are metered "
        "as a count of requests and are never priced: the caller speaks the "
        "vendor's own API through the gateway's passthrough."
    )
    kind = ProviderKind.SEARCH
    default_base_url: str | None = "https://api.exa.ai"
    reports_authoritative_cost = False

    #: ADR 0136: what the model card advertises (`search_capability`).
    unified_options: frozenset[str] = frozenset(
        {"include_text", "freshness", "include_domains", "exclude_domains"}
    )
    vendor_fields: frozenset[str] = frozenset({"country", "category"})

    search_path = "/search"

    def auth_headers(self, credential: str) -> Mapping[str, str]:
        """``x-api-key``. Exa also accepts a bearer token; this sends the
        header its schema names first, so a key that works with their own
        examples works here."""
        return {"x-api-key": credential}

    def search_headers(self) -> Mapping[str, str]:
        """Nothing beyond the credential: omitting ``contents`` already keeps
        page text — a separate charge — out of the answer."""
        return {}

    def build_search_body(self, query: str, max_results: int) -> dict[str, Any]:
        """``query`` and ``numResults``, and nothing else.

        No ``type``: omitting it asks for Exa's default (``auto``), which is
        what the unified route always runs — it offers no tier, so the ledger
        records none. No ``contents`` either: page text is a separate charge
        on the same call, and a unified answer of titles, links and snippets
        must not smuggle one in.
        """
        return {"query": query, "numResults": max_results}

    def read_search_results(self, payload: Any) -> list[UnifiedSearchResult]:
        """``results[].title``/``url``/``summary``, best-effort.

        The summary is preferred and the text is the fallback; without either
        the entry still counts — a link and a title searched — with an empty
        snippet. Entries without a usable URL are dropped, because a result
        that cannot be fetched is not a result.
        """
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
            summary = entry.get("summary")
            text = entry.get("text")
            out.append(
                {
                    "title": title if isinstance(title, str) and title else "untitled",
                    "url": url,
                    "snippet": (
                        (summary if isinstance(summary, str) else "")
                        or (text if isinstance(text, str) else "")
                    ),
                }
            )
        return out

    # -- ADR 0136: the unified translation ---------------------------------

    def translate_search(self, query: SearchQuery, now: datetime | None = None) -> TranslatedSearch:
        """The unified request in Exa's words, at its default ``type``.

        Page text is the one thing that costs extra, so it is the one thing
        that sets a tier: ``text``.
        """
        body = self.build_search_body(query.query, query.max_results)
        warnings: list[str] = []
        tier: str | None = None
        if query.include_domains:
            body["includeDomains"] = list(query.include_domains)
        if query.exclude_domains:
            body["excludeDomains"] = list(query.exclude_domains)
        since = query.freshness_since(now or datetime.now(UTC))
        if since is not None:
            body["startPublishedDate"] = since.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        if query.language:
            warnings.append("language is not supported by exa and was ignored.")
        if query.include_text:
            body["contents"] = {"text": {"maxCharacters": _TEXT_CHARACTERS}}
            tier = "text"
        vendor = dict(query.vendor)
        country = vendor.pop("country", None)
        if isinstance(country, str) and len(country) == 2:
            body["userLocation"] = country.upper()
        elif country is not None:
            warnings.append("vendor field 'country' must be a two-letter code and was ignored.")
        category = vendor.pop("category", None)
        if isinstance(category, str) and category:
            body["category"] = category
        elif category is not None:
            warnings.append("vendor field 'category' must be a string and was ignored.")
        warnings.extend(
            f"vendor field {key!r} is not recognised by exa and was ignored."
            for key in sorted(vendor)
        )
        return TranslatedSearch(body=body, warnings=warnings, tier=tier)

    def read_search(self, payload: Any, query: SearchQuery) -> SearchReading:
        """Results with ``publishedDate``, ``score`` and, when asked, ``text``.
        ``costDollars`` is reported back as ``vendor.cost_usd`` and never billed."""
        out = self.read_search_results(payload)
        raw = payload.get("results") if isinstance(payload, dict) else None
        entries = [
            e
            for e in (raw if isinstance(raw, list) else [])
            if isinstance(e, dict) and isinstance(e.get("url"), str) and e["url"]
        ]
        for item, entry in zip(out, entries, strict=True):
            text = entry.get("text")
            if query.include_text and isinstance(text, str) and text:
                item["text"] = text
                summary = entry.get("summary")
                item["snippet"] = (
                    summary
                    if isinstance(summary, str) and summary
                    else _excerpt(text, _SNIPPET_CHARACTERS)
                )
            published = entry.get("publishedDate")
            if isinstance(published, str) and published:
                item["published_at"] = published
            score = entry.get("score")
            if isinstance(score, int | float) and not isinstance(score, bool):
                item["score"] = float(score)
        vendor: dict[str, Any] = {}
        cost = payload.get("costDollars") if isinstance(payload, dict) else None
        if isinstance(cost, dict) and isinstance(cost.get("total"), int | float):
            vendor["cost_usd"] = cost["total"]
        return SearchReading(results=out, vendor=vendor)


def _excerpt(text: str, limit: int) -> str:
    """The start of ``text`` to ``limit`` characters, cut at a word boundary."""
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0]
