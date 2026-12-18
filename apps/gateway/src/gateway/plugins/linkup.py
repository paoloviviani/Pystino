"""Linkup, a web-search backend.

Read at source on 2026-09-11 from the vendor's own OpenAPI document,
``https://api.linkup.so/v1/openapi.json`` — not from their prose
documentation, which disagrees with it (their quickstart shows ``curl -G``,
which would make it a GET with a query string, while the specification defines
``/v1/search`` as POST-only with a required JSON body). Ground rule 2: what is
implemented here is the schema, and where the two disagree the schema wins.

Under the passthrough design (ADR 0071) this plugin is configuration, not
translation: it names the endpoint path and how the stored credential is
presented. Everything else about Linkup — the ``q``/``depth``/``outputType``
request fields, the ``results[].name`` shape, the fact that ``outputType`` is
forced to ``searchResults`` because their other two modes are a second model's
output arriving through a route that meters searches — is the caller's
business, and this deployment's caller is the chat, which owns the adapter.
Two facts from the schema are worth carrying in the adapter, and are recorded
in its docstring there rather than lost:

* ``depth`` is an enum of exactly ``deep``, ``fast``, ``flash``, ``standard``;
* ``outputType`` must be ``searchResults`` — ``sourcedAnswer`` and
  ``structured`` are a second model's output through a route that meters
  searches, with no tokens counted and nothing in the ledger to say a
  generation happened.

ADR 0136 adds a translation beside that. Re-read on 2026-12-03 from the same
document (``info.version`` 1.0): ``maxResults`` is 1-20, ``includeDomains`` and
``excludeDomains`` are string arrays, ``fromDate`` is ``YYYY-MM-DD``, and each
text result carries ``name``, ``url``, ``content``, ``favicon``, ``type`` and
an optional ``publishedAt``. What Linkup **cannot** do, so the unified route
warns rather than guesses: there is no language or country parameter, no
relevance score, and no full-page-text option on a search (``content`` is an
extract; ``maxTokensPerSnippet`` sizes it) — ``include_text`` therefore copies
the extract into ``text`` and says so. Image results (``type: "image"``, no
``content``) are never requested and are skipped if one arrives. The error
responses have no schema: 402 is an ``x402`` challenge (header
``payment-required``) when no key is sent, 429 means rate limit *or*
insufficient credit.

Linkup reports no cost on a search response at all — no ``cost``, ``credits``
or ``usage`` field in any of its four response schemas; the balance lives
behind a separate ``GET /v1/credits/balance`` returning a bare number with no
currency. Nothing here depends on it, and nothing should.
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


class LinkupSearchPlugin(GenericOpenAIPlugin):
    """Linkup's search API: snippets and ranked sources, billed per request."""

    #: Serves no chat, so it cannot judge: no decision models.
    decisions = None

    name = "linkup"
    label = "Linkup (web search)"
    description = (
        "A web-search backend, not an inference endpoint. Searches are metered "
        "as a count of requests and are never priced: the caller speaks the "
        "vendor's own API through the gateway's passthrough."
    )
    kind = ProviderKind.SEARCH
    #: The server the OpenAPI document declares, plus the version segment the
    #: path carries. `search_path` is appended to it.
    default_base_url: str | None = "https://api.linkup.so/v1"
    #: Nothing here reports a cost, so there is nothing to assert and
    #: pass-through billing stays unselectable. That is doubly true for a
    #: search backend: a search has no price row to pass through *to*.
    reports_authoritative_cost = False

    #: ADR 0136: what the model card advertises (`search_capability`).
    unified_options: frozenset[str] = frozenset(
        {"include_text", "freshness", "include_domains", "exclude_domains"}
    )
    vendor_fields: frozenset[str] = frozenset()

    search_path = "/search"

    def auth_headers(self, credential: str) -> Mapping[str, str]:
        """Bearer, which is the only security scheme on the operation."""
        return {"authorization": f"Bearer {credential}"}

    def search_headers(self) -> Mapping[str, str]:
        """Nothing beyond the credential: the unified body already selects
        the ``searchResults`` shape, so no header has to."""
        return {}

    def build_search_body(self, query: str, max_results: int) -> dict[str, Any]:
        """``q``/``depth``/``outputType``/``maxResults``, at the default depth.

        ``depth`` is required and ``standard`` is the vendor's recommended
        default; ``outputType`` is forced to ``searchResults`` because the
        other two modes are a second model's output arriving through a route
        that meters searches, with no tokens counted and nothing in the ledger
        to say a generation happened.
        """
        return {
            "q": query,
            "depth": "standard",
            "outputType": "searchResults",
            "maxResults": max_results,
        }

    def read_search_results(self, payload: Any) -> list[UnifiedSearchResult]:
        """``results[].name``/``url``/``content``, best-effort — note ``name``,
        not ``title``. Entries without a usable URL are dropped, because a
        result that cannot be fetched is not a result."""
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
            name = entry.get("name")
            content = entry.get("content")
            out.append(
                {
                    "title": name if isinstance(name, str) and name else "untitled",
                    "url": url,
                    "snippet": content if isinstance(content, str) else "",
                }
            )
        return out

    # -- ADR 0136: the unified translation ---------------------------------

    def translate_search(self, query: SearchQuery, now: datetime | None = None) -> TranslatedSearch:
        """The unified request in Linkup's words, at the default depth.

        ``include_text`` costs nothing extra here (the extract is already in
        every result), so no tier is set. Freshness is a ``fromDate``, a date
        and not a time: a "day" window therefore reaches back to the start of
        yesterday's date, which the warning does not hide.
        """
        body = self.build_search_body(query.query, query.max_results)
        warnings: list[str] = []
        if query.include_domains:
            body["includeDomains"] = list(query.include_domains)
        if query.exclude_domains:
            body["excludeDomains"] = list(query.exclude_domains)
        since = query.freshness_since(now or datetime.now(UTC))
        if since is not None:
            body["fromDate"] = since.date().isoformat()
            if query.freshness == "day":
                warnings.append(
                    "freshness=day was widened: linkup filters by calendar date, "
                    "so results may be up to two days old."
                )
        if query.language:
            warnings.append("language is not supported by linkup and was ignored.")
        if query.include_text:
            warnings.append("linkup has no full-page text: text holds the same extract as snippet.")
        warnings.extend(
            f"vendor field {key!r} is not recognised by linkup and was ignored."
            for key in sorted(query.vendor)
        )
        return TranslatedSearch(body=body, warnings=warnings)

    def read_search(self, payload: Any, query: SearchQuery) -> SearchReading:
        """Results with ``publishedAt`` as ``published_at``; image results are
        skipped (a result without ``content`` has nothing to cite)."""
        raw = payload.get("results") if isinstance(payload, dict) else None
        text_entries = [
            e
            for e in (raw if isinstance(raw, list) else [])
            if _is_text_result(e) and isinstance(e.get("url"), str) and e["url"]
        ]
        out = self.read_search_results({"results": text_entries})
        for item, entry in zip(out, text_entries, strict=True):
            if query.include_text:
                item["text"] = item["snippet"]
            when = entry.get("publishedAt")
            if isinstance(when, str) and when:
                item["published_at"] = when
        return SearchReading(results=out)


def _is_text_result(entry: Any) -> bool:
    return isinstance(entry, dict) and entry.get("type") != "image"
