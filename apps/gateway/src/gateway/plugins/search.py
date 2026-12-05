"""What makes a plugin a search backend — the minimum plus one translation.

The gateway's job on a search used to be a passthrough only: authenticate,
count, forward the body verbatim, return the answer verbatim (ADR 0071). It
did not translate, so the translation vocabulary this module once carried — a
common query type, a normalised result type, per-vendor ``build_request`` and
``read_results`` — was gone. It is back, deliberately smaller, for the one
reason a passthrough cannot serve: a billing group's search policy
(``groups.search_model_id``) names *which* backend runs, and a backend the
gateway picks is one whose dialect the caller cannot be expected to speak.
``POST /v1/search`` therefore sends one shape and receives one shape, and
the body and answer translations plus the call's own headers are the whole
of what a backend contributes beyond the passthrough:

* ``build_search_body`` — the vendor's own request for a query and a count.
  Always the vendor's default depth: the unified route offers no tier, so the
  ledger records none, and a ceiling counted in requests bounds volume, not
  spend. A caller that needs a dearer tier names the backend on the
  passthrough, where the tier is the caller's own words.
* ``read_search_results`` — the vendor's own answer into title, URL and
  snippet, best-effort. Entries without a usable URL are dropped, not
  repaired: a result that cannot be fetched is not a result.

What a backend must still tell the gateway for the passthrough is unchanged:

* ``search_path`` — where on the vendor the endpoint lives, appended to the
  provider row's base URL. On the plugin rather than in the route because
  where a counterparty puts an endpoint is the plugin's knowledge (ADR 0032),
  and these two already disagree: Linkup's version segment is in its base URL
  and Exa's is not.
* ``auth_headers`` — how the stored credential is presented. Linkup takes a
  bearer; Exa names an ``x-api-key`` header. Both accept the other, and each
  sends the one its own schema names first.
* ``search_headers`` — what else the unified call carries besides the
  credential. Jina needs ``X-Respond-With: no-content`` there so its answer
  arrives as titles and URLs rather than whole pages; Linkup and Exa need
  nothing. It is separate from ``auth_headers`` because those travel on the
  passthrough too, and a header that reshapes the answer must never leak into
  a route that promises the vendor's answer verbatim.

Since ADR 0136 the route offers a little more than that (page text,
freshness, language, domain filters) and translates it through two further
members a plugin may offer, duck-typed for the same reason as the form path
below: ``translate_search(query: SearchQuery, now: datetime) ->
TranslatedSearch`` and ``read_search(payload, query) -> SearchReading``. A
plugin without them still serves the route through ``build_search_body`` and
``read_search_results``, and every option beyond query and count is reported
as ignored. Anything vendor-specific beyond that stays on the passthrough,
where the vendor's own shape survives verbatim.

One backend does not speak JSON at all. DuckDuckGo's ``/html/`` takes a
form-encoded POST and answers HTML, so the JSON body / parsed-payload pair
above cannot carry it, and teaching the route a second media type for one
vendor is the extension this module records. A plugin opts into the form
path by offering three duck-typed members beside the protocol ones —
``build_search_form(query, max_results)``, ``read_search_results_text(text,
max_results)`` and ``is_search_challenge(text)`` — which the unified route
honors per plugin while ``post_json`` serves the existing three unchanged.
Duck-typed rather than protocol members on purpose: ``SearchPlugin`` is
checked with ``isinstance``, and a new required member would unmake every
installed third-party search plugin a search backend at import time. The
transport (``upstream.post_form``) is generic; the media type is vendor
knowledge, so the decision lives on the plugin (ADR 0032). The route's
invariants hold on both paths: the address is base URL plus ``search_path``
from configuration, the shared client never follows redirects, the query is
redacted before either body is built, and the count is taken before the call
and kept on failure.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, NotRequired, Protocol, TypedDict, runtime_checkable

from gateway.plugins.base import ProbeResult

if TYPE_CHECKING:
    import httpx

    from gateway.upstream import OpenAICompatibleUpstream


class UnifiedSearchResult(TypedDict):
    """One result in the gateway's own shape: the intersection every backend
    can supply. ``snippet`` may be empty — a backend that returns links and
    titles and no text still searched — but ``url`` is always usable, because
    entries without one are dropped by the reader rather than repaired."""

    title: str
    url: str
    snippet: str
    #: The rest are optional because a vendor that does not supply them leaves
    #: them out, never fills them with a guess (ADR 0136).
    text: NotRequired[str]
    published_at: NotRequired[str]
    score: NotRequired[float]


#: ``freshness`` words and how far back each reaches. Calendar-free on purpose:
#: "month" is thirty days and "year" is 365, a window rather than a calendar
#: boundary, and the same for every vendor so one word means one window.
FRESHNESS_WINDOWS: dict[str, timedelta] = {
    "day": timedelta(days=1),
    "week": timedelta(days=7),
    "month": timedelta(days=30),
    "year": timedelta(days=365),
}


@dataclass(frozen=True, slots=True)
class SearchQuery:
    """The unified request, as the translating plugins see it (ADR 0136).

    ``query`` is the *redacted* query: redaction runs in the route before any
    plugin is asked to build a body. ``vendor`` carries the caller's optional
    vendor-specific fields (Eden's engine, Exa's category), which only the
    plugin that owns them may interpret; a plugin reports the keys it did not
    recognise as warnings.
    """

    query: str
    max_results: int = 5
    include_text: bool = False
    freshness: str | None = None
    language: str | None = None
    include_domains: tuple[str, ...] = ()
    exclude_domains: tuple[str, ...] = ()
    vendor: Mapping[str, Any] = field(default_factory=dict)
    #: The upstream id of the model row the call went through. Read only by a
    #: backend that serves several engines under one key (Eden AI), where the
    #: row *is* the engine: the admin enables and prices engines one by one,
    #: so the engine cannot be a thing the caller picks per request.
    upstream_model: str | None = None

    def freshness_since(self, now: datetime) -> datetime | None:
        """The start of the freshness window, or ``None`` when none was asked."""
        window = FRESHNESS_WINDOWS.get(self.freshness or "")
        return None if window is None else now - window


@dataclass(slots=True)
class TranslatedSearch:
    """What a plugin builds for a :class:`SearchQuery`.

    ``warnings`` names every option the caller set that this vendor cannot
    honour, and every one it honoured only approximately: the contract is that
    a request is never silently answered differently from how it was asked.
    ``tier`` is the ledger's ``own_search_tier`` for this call — set only when
    the translation made the vendor do something it charges extra for (page
    text), so an administrator can price that call separately.
    """

    body: dict[str, Any]
    warnings: list[str] = field(default_factory=list)
    tier: str | None = None


@dataclass(frozen=True, slots=True)
class SearchModelOffer:
    """One search model a backend offers for import (Discover from providers).

    ``upstream_model`` is what the model row stores and the plugin reads back
    (Eden's engine id). ``per_request`` is the provider's published price for
    one request, ``None`` when it publishes none; it lands in the backend's
    per-request price history as the tier named after the model.
    """

    upstream_model: str
    per_request: Decimal | None
    currency: str = "USD"
    #: "provider" for the vendor's own list, "hint" for a dated figure kept
    #: in the plugin because the list could not be read.
    source: str = "provider"


@dataclass(slots=True)
class SearchReading:
    """What a plugin reads from the vendor's answer: results, plus anything the
    vendor says about how it served them (``engine``, the vendor's own
    reported cost). The latter is logged and shown, never billed from."""

    results: list[UnifiedSearchResult]
    vendor: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def unsupported_options(query: SearchQuery, *, supported: frozenset[str]) -> list[str]:
    """Warnings for each unified option set on ``query`` and not in ``supported``.

    The one place the wording lives, so every plugin (and the route's fallback
    for a third-party plugin that only knows the old three-field protocol)
    says it the same way.
    """
    set_options = {
        "include_text": query.include_text,
        "freshness": query.freshness,
        "language": query.language,
        "include_domains": bool(query.include_domains),
        "exclude_domains": bool(query.exclude_domains),
    }
    return [
        f"{name} is not supported by this search backend and was ignored."
        for name, value in set_options.items()
        if value and name not in supported
    ]


@runtime_checkable
class SearchPlugin(Protocol):
    """A counterparty plugin that can also run a web search.

    Structural, and checked with ``isinstance`` at the route: a provider row
    naming a plugin that is not one of these is refused with a message naming
    the plugin, rather than failing later with an ``AttributeError`` that reads
    like a gateway fault.

    Implementations also satisfy ``ProviderPlugin`` — registered in the same
    registry, resolved by the same ``providers.plugin`` column. What makes
    them a search backend is ``kind == ProviderKind.SEARCH`` plus the members
    here.
    """

    #: The registry name, which is also what lands in
    #: ``usage_records.own_search_backend``.
    name: str
    #: The path appended to the provider row's base URL. See the module
    #: docstring for why it lives on the plugin.
    search_path: str

    def auth_headers(self, credential: str) -> Mapping[str, str]:
        """How the stored credential is presented to this vendor."""
        ...

    def search_headers(self) -> Mapping[str, str]:
        """What else the unified search call carries besides the credential.

        Sent only by the unified route, never by the passthrough: a header
        here may reshape the vendor's answer, and a verbatim route must not
        narrow what the caller asked for.
        """
        ...

    def build_search_body(self, query: str, max_results: int) -> dict[str, Any]:
        """The vendor's own request for this query and count, at its default depth."""
        ...

    def read_search_results(self, payload: Any) -> list[UnifiedSearchResult]:
        """The vendor's own answer into ``title``/``url``/``snippet`` dicts."""
        ...

    def builtin_catalogue(self) -> dict[str, Any] | None:
        """Absent for search backends: there is no model list to read.

        A tier was once published here so the catalogue importer could list
        the depths; the passthrough grants per backend instead, and the
        backend's anchor row is created with the provider. Returning ``None``
        keeps Discover honest about a vendor with no ``/models`` endpoint.
        """
        return None


#: A query with no meaning beyond exercising the endpoint. Every backend here
#: runs it at max_results=1 — the smallest real search that still tells the
#: admin something, rather than the cheapest possible no-op.
_PROBE_QUERY = "Pystino connection test"


async def probe_search_backend(
    plugin: SearchPlugin, upstream: OpenAICompatibleUpstream, client: httpx.AsyncClient
) -> ProbeResult:
    """A real, minimal search — the admin "Test" button for a backend with no
    catalogue endpoint to list.

    ``GET /models`` does not exist on a search vendor's API — Linkup, Exa, Jina
    and DuckDuckGo all answer that with a 404 — so testing a search backend the
    way an OpenAI-compatible one is tested produced "the provider answered 404,
    check the base URL" for a row working exactly as documented. The unified
    route's own mechanics run instead: the vendor's own request shape at its
    default depth, JSON or the DuckDuckGo form, through the row's own
    credential — ``upstream`` already attaches it, the same way ``list_models()``
    does, so this is not a second auth path to keep in step with the first.
    """
    extra_headers = dict(plugin.search_headers()) or None
    build_form = getattr(plugin, "build_search_form", None)
    read_text = getattr(plugin, "read_search_results_text", None)
    is_challenge = getattr(plugin, "is_search_challenge", None)

    try:
        if callable(build_form) and callable(read_text):
            response = await upstream.post_form(
                plugin.search_path, build_form(_PROBE_QUERY, 1), extra_headers=extra_headers
            )
        else:
            response = await upstream.post_json(
                plugin.search_path,
                plugin.build_search_body(_PROBE_QUERY, 1),
                extra_headers=extra_headers,
            )
    except Exception as exc:
        return ProbeResult(ok=False, detail=f"could not reach {upstream.base_url}: {exc}")

    if response.status_code >= 400:
        hint = ""
        if response.status_code in (401, 403):
            hint = " — check the API key"
        elif response.status_code == 429:
            hint = " — rate-limited by the provider"
        return ProbeResult(
            ok=False,
            status_code=response.status_code,
            detail=f"the provider answered {response.status_code}{hint}",
        )

    if callable(read_text):
        text = response.raw.decode("utf-8", errors="replace")
        if callable(is_challenge) and is_challenge(text):
            return ProbeResult(
                ok=False,
                status_code=response.status_code,
                detail=f"{plugin.name} answered with a bot challenge, not results",
            )
        results = read_text(text, 1)
    else:
        results = plugin.read_search_results(response.payload)

    return ProbeResult(
        ok=True,
        status_code=response.status_code,
        detail=f"reachable; a test search returned {len(results)} result(s)",
        model_count=len(results),
        sample=tuple(entry["title"] for entry in results[:5] if entry.get("title")),
    )


def vendor_error(
    backend: str, status: int, message: str | None, headers: Mapping[str, str]
) -> tuple[int, dict[str, Any]]:
    """A vendor's refusal as the status to answer and the gateway's envelope.

    ``{"error": {"message", "type", "code", "backend", "vendor_status"}}`` —
    the OpenAI error shape every ``/v1`` client already parses, plus the
    backend and the vendor's own status so an administrator can find the
    cause. The status mapping answers *whose problem it is*:

    * **402** stays 402, code ``payment_required``. Linkup and Exa answer an
      unfunded key with an ``x402`` challenge (Linkup in a ``payment-required``
      header); the vendor's body would be a payment instruction addressed to a
      wallet, which the caller cannot act on and must not be shown, so the
      message says what it means: the backend's key needs funding.
    * **429** stays 429, ``backend_rate_limited``. (Linkup also uses it for
      insufficient credits, which is why the vendor's message is kept.)
    * **401/403** become 502, ``backend_credentials_rejected``: the key is the
      operator's, so passing 401 on would tell the caller their own sign-in
      failed.
    * **400/422** become 400, ``search_request_rejected``: the vendor refused an
      option combination, which is usually the caller's.
    * anything else is 502, ``backend_error``.
    """
    detail = f" ({message})" if message else ""
    challenge = "payment-required" in {k.lower() for k in headers}
    if status == 402 or challenge:
        return 402, error_envelope(
            f"The {backend} search backend requires payment (x402 or no credit): its API "
            f"key is missing, unfunded or out of budget. An administrator must fund it{detail}.",
            "payment_required",
            backend,
            status,
        )
    if status == 429:
        return 429, error_envelope(
            f"The {backend} search backend is rate limiting or out of credit{detail}.",
            "backend_rate_limited",
            backend,
            status,
        )
    if status in (401, 403):
        return 502, error_envelope(
            f"The {backend} search backend rejected the gateway's credential{detail}.",
            "backend_credentials_rejected",
            backend,
            status,
        )
    if status in (400, 422):
        return 400, error_envelope(
            f"The {backend} search backend refused the request{detail}.",
            "search_request_rejected",
            backend,
            status,
        )
    return 502, error_envelope(
        f"The {backend} search backend failed with HTTP {status}{detail}.",
        "backend_error",
        backend,
        status,
    )


def error_envelope(message: str, code: str, backend: str, vendor_status: int) -> dict[str, Any]:
    return {
        "error": {
            "message": message,
            "type": "search_backend_error",
            "code": code,
            "backend": backend,
            "vendor_status": vendor_status,
        }
    }


def search_capability(plugin: Any, upstream_model: str | None = None) -> dict[str, Any]:
    """What ``POST /v1/search`` does with this backend, for the model card.

    ``unified`` is always true on a gateway that has this function: the field's
    *presence* is how a client learns the route accepts the unified options
    without probing for a 400. ``options`` are the unified options the backend
    acts on (an approximation counts, and warns); the rest are accepted and
    reported as ignored. ``vendor_fields`` are the ``vendor`` keys it reads.
    A plugin states them with two optional class attributes,
    ``unified_options`` and ``vendor_fields``; one with neither (Jina,
    DuckDuckGo, a third-party plugin) acts on none.

    A backend whose models are engines (Eden AI) differ in what they take, so
    it may offer ``capability_for(upstream_model) -> (options, vendor_fields)``
    and the card of each model states what *that* engine does.
    """
    options: frozenset[str] = getattr(plugin, "unified_options", frozenset())
    fields: frozenset[str] = getattr(plugin, "vendor_fields", frozenset())
    per_model = getattr(plugin, "capability_for", None)
    if callable(per_model):
        options, fields = per_model(upstream_model)
    return {"unified": True, "options": sorted(options), "vendor_fields": sorted(fields)}
