"""Search, in two shapes sharing one ledger.

``POST /v1/search/{backend}`` is an authenticated, metering passthrough — and
stays one. ``POST /v1/search`` (no backend) is the unified route: one request
shape in, one response shape out, through the backend the caller's
*billing group* searches with (``groups.search_model_id``).

The unified route revisits ADR 0071's refusal to translate, narrowly and for
a reason that did not exist then: a group's choice is unenforceable while the
vendor dialect lives in the caller. Linkup wants ``q``/``depth`` and Exa
wants ``query``/``numResults``; a chat that must send the right one per group
is a chat that chooses backends, which is exactly what the choice takes away
from it. The translation surface is three fields in and three fields out —
query, count; title, URL, snippet — and it lives on the plugins, where vendor
quirks belong (ADR 0032). Anything fancier stays on the passthrough, whose
body and answer still travel verbatim.

What the pipeline keeps from every other metered route — resolve, check
access, reserve, call, record, settle — it keeps through ``routers/_metered.py``
and not beside it, for the reason ingestion goes through it too: a second
private copy of reserve → record → settle would make search spend invisible
to the reports built to catch it.

Six things about the unified surface, each forced by the shape of the operation:

**The backend is the group's unless the request names one it is granted.**
The body carries no depth and no tier, and an optional ``backend`` — a model
name, resolved exactly as the passthrough resolves ``/search/{backend}`` — so
an application with its own setting (Cerea's admin screen) can choose among
the backends its caller already holds. A name outside the caller's grants is
a 404, never a fallback to the group's choice. Without one, the choice is one
backend anchor row; the
grant check runs against it exactly as the passthrough checks the backend in
the path, so a choice pointing somewhere the group may not go is as invisible
as a backend that does not exist: a 404, not a 403. A group that is Off
cannot use this route at all — also a 404, with a message an administrator
can act on rather than one the caller can route around.

**ADR 0136 widened the request** (page text, freshness, language, domain
filters, a vendor field) and the answer (``model``, ``usage``, ``warnings``,
optional ``text``/``published_at``/``score``), and vendor refusals now arrive
as one error envelope (``plugins/search.py:vendor_error``). Each plugin
translates what it can and reports the rest as a warning, never silently.
Only page text is ever dearer, and it is the one tier the route records.

**It runs at the vendor's default depth.** The unified body offers no
tier, so the ledger records none — the honest state, matching the
passthrough's ``tier=None``. A caller that needs Linkup ``deep`` or Exa
``deep-reasoning`` names the backend on the passthrough, where the tier is
the caller's own words and the spend is the operator's to reconcile.

**The unit is a request, priced per request.** As on the passthrough: the
count is recorded on ``LimitMetric.OWN_SEARCH_REQUESTS``, and the reservation
is ``worst_case_own_searches=1`` with ``search_backend`` so the backend's price
(``SearchPrice``) joins the cost reservation; ``worst_case`` stays empty because
there are no tokens to bound. Unpriced until an administrator sets a price.

**The search is counted before it is made, and a failure does not refund it.**
``observe_own_search`` runs before the HTTP request, so a vendor error, a
timeout and a torn-down connection all leave the count in the ledger. A
misconfigured backend burns a caller's search budget while returning nothing
— the cheaper of the two wrong answers, and visible, because the row records
the backend it went to.

**The query is redacted, because the route knows which field holds it.** The
passthrough gives this up — a body it promises not to read cannot be screened
— and records the gap in this docstring's place. The unified route reads
exactly one field, so the standard engine screens it under the effective
policy before any vendor sees it.

**Nothing a caller sends reaches a URL.** The address is
``provider.base_url`` + the plugin's ``search_path``, both configuration; the
rebuilt body travels as data. Redirects are not followed
(``build_http_client`` sets ``follow_redirects=False``), so a vendor
answering 302 to a link-local address does not make this gateway fetch it.

**A form/HTML backend runs here and not on the passthrough.** DuckDuckGo's
``/html/`` takes a form-encoded POST and answers HTML, so the unified route
honors the form capability the search protocol documents (``build_search_form``
/ ``read_search_results_text`` / ``is_search_challenge``) while ``post_json``
serves the JSON three unchanged. The passthrough refuses such a backend with
a 400: its promise is the vendor's answer verbatim as JSON, and there is no
verbatim JSON in an HTML page. A non-2xx from a form backend is summarised —
the HTML error cannot travel as JSON, so the status and the backend are named
instead — and a bot challenge (a 2xx carrying ``anomaly-modal`` rather than
results) degrades to a named 502 rather than an empty answer, because zero
results for a blocked search states the wrong fact. Both keep the count.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import joinedload, selectinload

from gateway.access import accessible_models
from gateway.accounting import TokenCounts
from gateway.deps import (
    EstimatorDep,
    PrincipalDep,
    ProvidersDep,
    QuotaDep,
    RedactorDep,
    SecretsDep,
    SessionDep,
    SettingsDep,
)
from gateway.errors import BadRequestError, NotFoundError
from gateway.models import ApiSurface, ModelDef, ModelKind
from gateway.plugins import registry as plugin_registry
from gateway.plugins.search import (
    SearchPlugin,
    SearchQuery,
    SearchReading,
    TranslatedSearch,
    error_envelope,
    unsupported_options,
    vendor_error,
)
from gateway.routers import _metered
from gateway.routers._metered import ResolvedModel
from gateway.schemas import SearchRequest, SearchResponse, SearchResultItem

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["openai"])

SURFACE = ApiSurface.SEARCH


async def _policy_backend(
    backend_id: uuid.UUID, principal: PrincipalDep, session: SessionDep
) -> tuple[ResolvedModel, SearchPlugin]:
    """The billing group's chosen backend, as its plugin and its grant anchor.

    The grant check runs against the chosen anchor row through the same
    access predicate every other surface uses — group grants, personal grants
    and public models alike — so a choice pointing somewhere the group may not
    go resolves to nothing: a 404, not a 403, because which backends exist is
    not the caller's business. A choice naming a row of the wrong kind is a
    400 instead, a mistake the administrator can fix.
    """
    stmt = (
        accessible_models(
            user_id=principal.user.id, group_ids=[principal.require_billing_group().id]
        )
        .where(ModelDef.id == backend_id)
        # Prices and the provider, like `accessible_model_by_name`: the
        # metering path needs both immediately, and touching an unloaded
        # relationship from async code raises MissingGreenlet rather than
        # quietly emitting a query.
        .options(selectinload(ModelDef.prices), joinedload(ModelDef.provider))
    )
    model = (await session.execute(stmt)).scalars().first()
    if model is None:
        raise NotFoundError("No search backend is available to your billing group.")
    # A group's choice may name an alias, in which case the kind that matters is the
    # target's — checked after dereferencing, below, for the same reason the
    # request path checks the target's kind.
    resolved = ResolvedModel(model=model, requested_name=model.name)
    resolved = await _metered.dereference(session, resolved)
    model = resolved.model
    if model.kind != ModelKind.SEARCH:
        raise BadRequestError(
            f"{model.name!r} is a {model.kind.value} model, not a search backend. "
            "Choose a search backend for the group on Web search.",
            code="wrong_model_kind",
        )
    provider = model.provider
    name = provider.plugin if provider is not None else None
    try:
        plugin = plugin_registry.resolve(name)
    except plugin_registry.UnknownPluginError as exc:
        raise BadRequestError(str(exc), code="unknown_search_backend") from exc

    if not isinstance(plugin, SearchPlugin):
        raise BadRequestError(
            f"The backend {model.name!r} is served by the {plugin.name!r} plugin, "
            "which is not a search backend.",
            code="not_a_search_backend",
        )
    return resolved, plugin


@router.post("/search", response_model=None)
async def unified_search(
    payload: SearchRequest,
    request: Request,
    principal: PrincipalDep,
    session: SessionDep,
    settings: SettingsDep,
    quota: QuotaDep,
    redactor: RedactorDep,
    providers: ProvidersDep,
    estimator: EstimatorDep,
    secrets: SecretsDep,
) -> JSONResponse:
    request_id = _metered.request_id_for(request, settings)

    if payload.backend_name is not None:
        # A named backend, chosen by the caller's application (Cerea's admin
        # setting). It resolves through the passthrough's own access-checked
        # path, so it must be one this caller is granted: an ungranted or
        # unknown name is a 404 and is *not* retried against the group's choice — a
        # silent fallback would spend on a backend nobody asked for and hide a
        # stale setting from whoever has to fix it.
        resolved, plugin = await _backend(payload.backend_name, principal, session)
    else:
        # No name: the group's choice names the backend. None means the group cannot
        # use this route at all — a 404 with a message an administrator can act
        # on, rather than a backend the caller could route around.
        backend_id = principal.require_billing_group().search_model_id
        if backend_id is None:
            raise NotFoundError(
                "No search provider is configured for your billing group.",
                code="no_search_provider",
            )
        resolved, plugin = await _policy_backend(backend_id, principal, session)
    # The target, when the name came from an alias (ADR 0101). A group's choice may name
    # an alias just as a caller may send one.
    resolved = await _metered.dereference(session, resolved)
    model = resolved.model
    upstream = await _metered.resolve_upstream(providers, resolved)

    # -- redaction ----------------------------------------------------------
    # The one field the route reads is the one field it screens, under the
    # effective policy, before any vendor sees it. A block is recorded by
    # `redact_or_block` itself and never reaches metering.
    outcome = await _metered.redact_or_block(
        request,
        [{"role": "user", "content": payload.query}],
        redactor=redactor,
        session=session,
        principal=principal,
        model=model,
        settings=settings,
        surface=SURFACE,
        request_id=request_id,
    )
    query = str(outcome.messages[0].get("content") or "")
    if not query.strip():
        raise BadRequestError("The search needs a query.", code="empty_query")

    # -- reservation --------------------------------------------------------
    # One call, one search. `worst_case` is empty because there are no tokens to
    # bound; the search's own price is reserved through `search_backend`.
    metered = await _metered.begin(
        fx=request.app.state.fx,
        session_factory=request.app.state.session_factory,
        session=session,
        principal=principal,
        settings=settings,
        quota=quota,
        estimator=estimator,
        resolved=resolved,
        surface=SURFACE,
        request_id=request_id,
        worst_case=TokenCounts(),
        worst_case_own_searches=1,
        search_backend=plugin.name,
        search_tier=_price_tier(plugin, model),
        outcome=outcome,
        streamed=False,
    )
    if isinstance(metered, JSONResponse):
        return metered

    # The unified request as the plugin sees it, with the *redacted* query.
    search_query = SearchQuery(
        query=query,
        max_results=payload.max_results,
        include_text=payload.include_text,
        freshness=payload.freshness,
        language=payload.language,
        include_domains=tuple(payload.include_domains),
        exclude_domains=tuple(payload.exclude_domains),
        vendor=payload.vendor,
        upstream_model=model.upstream_model,
    )
    form_capable = callable(getattr(plugin, "build_search_form", None)) and callable(
        getattr(plugin, "read_search_results_text", None)
    )
    translated = _translate(plugin, search_query, form=form_capable)

    # Counted *before* the call, and never unwound — see the module docstring.
    # The tier is set only when the translation asked the vendor for something
    # it charges extra for (page text), so that call can be priced apart; it is
    # otherwise none, the vendor's default depth.
    metered.accounting.observe_own_search(
        1, backend=plugin.name, tier=translated.tier or _price_tier(plugin, model)
    )

    # The backend's own credential, attached here and nowhere else: the caller
    # never sees a vendor key, and the gateway never forwards a caller body.
    provider = model.provider
    credential = ""
    if provider is not None and provider.api_key_encrypted:
        try:
            credential = secrets.decrypt(provider.api_key_encrypted)
        except Exception as exc:
            raise BadRequestError(
                f"backend {provider.name!r}: {exc}", code="backend_key_unreadable"
            ) from exc

    # The vendor's own request, rebuilt by its plugin at the vendor's default
    # depth — the only depth this route offers — plus whatever headers the
    # plugin needs beyond the credential (Jina's content-excluding header is
    # the case that matters; the passthrough never sends them, because a
    # verbatim answer must stay the caller's own shape).
    call_headers = dict(plugin.auth_headers(credential)) if credential else {}
    call_headers.update(plugin.search_headers())

    # The form path, taken per plugin: a backend offering `build_search_form`
    # speaks form-encoded POST and answers HTML (`plugins/search.py` records
    # why the capability is duck-typed). The query below is the redacted one
    # — redaction ran before either body is built — and the address is the
    # same configured base URL plus `search_path` the JSON path uses, sent
    # through the same never-redirecting client.
    build_form = getattr(plugin, "build_search_form", None)
    read_text = getattr(plugin, "read_search_results_text", None)
    if form_capable:
        form_body: dict[str, str] = build_form(query, payload.max_results)  # type: ignore[misc]
        try:
            response = await upstream.post_form(
                plugin.search_path,
                form_body,
                request_id=request_id,
                extra_headers=call_headers or None,
            )
        except Exception as exc:
            raise await metered.upstream_unreachable(exc) from exc

        if response.status_code >= 400:
            # The vendor's error is HTML and cannot travel as JSON, so the
            # envelope names the backend and the status instead.
            return await _refused(metered, plugin, response, None)

        html = response.raw.decode("utf-8", errors="replace")
        is_challenge = getattr(plugin, "is_search_challenge", None)
        if callable(is_challenge) and is_challenge(html):
            # A block is not "no results": answering zero hits would state a
            # fact the vendor never gave. A named 502, counted like every
            # other vendor failure — the ledger keeps `upstream_status` as
            # what the vendor actually did (often a 202 carrying the
            # challenge), while the caller gets the number it can act on.
            challenged = (
                f"{plugin.name} answered a bot challenge instead of results "
                f"(HTTP {response.status_code}); the search was counted."
            )
            return await metered.upstream_refused(
                status_code=502,
                message=challenged,
                content=error_envelope(
                    challenged, "backend_challenge", plugin.name, response.status_code
                ),
                upstream_status=response.status_code,
            )

        reading = SearchReading(results=read_text(html, payload.max_results))  # type: ignore[misc]
    else:
        try:
            response = await upstream.post_json(
                plugin.search_path,
                translated.body,
                request_id=request_id,
                extra_headers=call_headers or None,
            )
        except Exception as exc:
            raise await metered.upstream_unreachable(exc) from exc

        if response.status_code >= 400:
            return await _refused(metered, plugin, response, _metered.error_text(response.payload))

        read_search = getattr(plugin, "read_search", None)
        reading = (
            read_search(response.payload, search_query)
            if callable(read_search)
            else SearchReading(results=plugin.read_search_results(response.payload))
        )

    # Normalised, not verbatim: the caller asked in the gateway's shape and
    # gets the gateway's shape back, with the backend named because one
    # search never mixes backends and the ledger says the same.
    usage = {"requests": 1}
    if translated.tier == "text":
        usage["text_results"] = sum(1 for r in reading.results if r.get("text"))
    answer = SearchResponse(
        results=[SearchResultItem(**r) for r in reading.results],
        backend=plugin.name,
        model=resolved.requested_name,
        usage=usage,
        warnings=[*translated.warnings, *reading.warnings],
        vendor=reading.vendor or None,
    )
    content = answer.model_dump(exclude_none=True)
    await metered.report_charge(content)
    return JSONResponse(
        status_code=200,
        content=content,
        background=metered.completed_after_response(upstream_status=response.status_code),
    )


def _price_tier(plugin: SearchPlugin, model: ModelDef) -> str | None:
    """The ledger tier this model's searches are priced at, or None for the
    backend's own price. Only a backend whose models are engines (Eden AI)
    has one: each engine is priced on its own, and a request is reserved at
    that price before it is made, not at the backend-wide one."""
    tier_of = getattr(plugin, "price_tier", None)
    if not callable(tier_of):
        return None
    tier = tier_of(model.upstream_model)
    return tier if isinstance(tier, str) and tier else None


def _translate(plugin: SearchPlugin, query: SearchQuery, *, form: bool) -> TranslatedSearch:
    """The plugin's own translation, or the old three-field one with every
    other option reported as ignored (a third-party plugin that predates
    ADR 0136, and the form backend)."""
    translate = getattr(plugin, "translate_search", None)
    if callable(translate) and not form:
        result = translate(query, datetime.now(UTC))
        assert isinstance(result, TranslatedSearch)
        return result
    warnings = unsupported_options(query, supported=frozenset())
    warnings.extend(
        f"vendor field {key!r} is not recognised by {plugin.name} and was ignored."
        for key in sorted(query.vendor)
    )
    body = {} if form else plugin.build_search_body(query.query, query.max_results)
    return TranslatedSearch(body=body, warnings=warnings)


async def _refused(
    metered: _metered.Metered, plugin: SearchPlugin, response: Any, message: str | None
) -> JSONResponse:
    """A vendor refusal as the gateway's error envelope (ADR 0136).

    The ledger keeps what the vendor actually answered in ``upstream_status``;
    the caller gets the status that says whose problem it is.
    """
    status, content = vendor_error(plugin.name, response.status_code, message, response.headers)
    return await metered.upstream_refused(
        status_code=status,
        message=message or content["error"]["message"],
        content=content,
        upstream_status=response.status_code,
    )


async def _backend(
    backend_name: str, principal: PrincipalDep, session: SessionDep
) -> tuple[ResolvedModel, SearchPlugin]:
    """The backend to search with, as its plugin and its grant anchor.

    The anchor is the one model row a backend owns — named after it — and it
    is what the caller's grant sits on. Resolving it through the same
    access-checked path every other surface uses means an ungranted backend is
    exactly as invisible as one that does not exist: a 404, not a 403, because
    which backends exist is not the caller's business.
    """
    try:
        resolved = await _metered.resolve_model(
            session, backend_name, principal=principal, surface=SURFACE
        )
    except NotFoundError as exc:
        raise NotFoundError(f"No such search backend: {backend_name}") from exc
    # The target, when the name sent was an alias (ADR 0101). A search backend is
    # a model like any other, so an alias onto one resolves here too — and the
    # plugin that follows is the *target's* provider's, which is what makes the
    # call work.
    model = resolved.model
    provider = model.provider
    name = provider.plugin if provider is not None else None
    try:
        plugin = plugin_registry.resolve(name)
    except plugin_registry.UnknownPluginError as exc:
        raise BadRequestError(str(exc), code="unknown_search_backend") from exc

    if not isinstance(plugin, SearchPlugin):
        raise BadRequestError(
            f"The backend {backend_name!r} is served by the {plugin.name!r} plugin, "
            "which is not a search backend.",
            code="not_a_search_backend",
        )
    return resolved, plugin


@router.post("/search/{backend_name:path}", response_model=None)
async def search(
    backend_name: str,
    request: Request,
    principal: PrincipalDep,
    session: SessionDep,
    settings: SettingsDep,
    quota: QuotaDep,
    providers: ProvidersDep,
    estimator: EstimatorDep,
    secrets: SecretsDep,
) -> JSONResponse:
    resolved, plugin = await _backend(backend_name, principal, session)
    model = resolved.model
    if callable(getattr(plugin, "build_search_form", None)):
        # No verbatim JSON exists for a form/HTML backend: its answer is a
        # page, and the passthrough's promise is the vendor's answer as JSON.
        # Refused before metering — nothing ran, so nothing is counted — with
        # the route that does serve it named.
        raise BadRequestError(
            f"The {plugin.name!r} backend answers HTML to a form POST and has no "
            "JSON API to pass through. Use POST /v1/search and name the backend "
            'in "model".',
            code="form_backend_has_no_passthrough",
        )
    upstream = await _metered.resolve_upstream(providers, resolved)

    body = await request.body()
    if not body:
        raise BadRequestError(
            "Send the vendor's own JSON request body — the gateway forwards it verbatim.",
            code="empty_body",
        )

    # -- reservation --------------------------------------------------------
    # One call, one search. `worst_case` is empty because there are no tokens to
    # bound; the search's own price is reserved through `search_backend`.
    metered = await _metered.begin(
        fx=request.app.state.fx,
        session_factory=request.app.state.session_factory,
        session=session,
        principal=principal,
        settings=settings,
        quota=quota,
        estimator=estimator,
        resolved=resolved,
        surface=SURFACE,
        request_id=_metered.request_id_for(request, settings),
        worst_case=TokenCounts(),
        worst_case_own_searches=1,
        search_backend=plugin.name,
        search_tier=_price_tier(plugin, model),
        outcome=None,
        streamed=False,
    )
    if isinstance(metered, JSONResponse):
        return metered

    # Counted *before* the call, and never unwound — see the module docstring.
    metered.accounting.observe_own_search(1, backend=plugin.name, tier=_price_tier(plugin, model))

    # The backend's own credential, attached here and nowhere else: the caller
    # never sees a vendor key, and the gateway never reads the body it is
    # carrying.
    provider = model.provider
    credential = ""
    if provider is not None and provider.api_key_encrypted:
        try:
            credential = secrets.decrypt(provider.api_key_encrypted)
        except Exception as exc:
            raise BadRequestError(
                f"backend {provider.name!r}: {exc}", code="backend_key_unreadable"
            ) from exc

    import orjson

    try:
        payload = orjson.loads(body)
        if not isinstance(payload, dict):
            raise ValueError("not a JSON object")
    except ValueError as exc:
        raise BadRequestError(
            "The body must be a JSON object in the vendor's own shape.",
            code="invalid_body",
        ) from exc

    # A backend whose models are engines (Eden AI) must run the engine this
    # caller was granted: the vendor's body names it, and a verbatim forward
    # would let a grant on one engine spend on another.
    pin = getattr(plugin, "pin_passthrough", None)
    if callable(pin) and (refusal := pin(payload, model.upstream_model)) is not None:
        raise BadRequestError(refusal, code="search_engine_not_granted")

    try:
        response = await upstream.post_json(
            plugin.search_path,
            payload,
            request_id=_metered.request_id_for(request, settings),
            extra_headers=plugin.auth_headers(credential) if credential else None,
        )
    except Exception as exc:
        raise await metered.upstream_unreachable(exc) from exc

    if response.status_code >= 400:
        # The vendor's own error, verbatim rather than summarised, for the
        # reason every other route does it: "insufficient credits" is more
        # useful to whoever has to fix it than anything invented here.
        return await metered.upstream_refused(
            status_code=response.status_code,
            message=_metered.error_text(response.payload),
            content=response.payload,
        )

    # The vendor's answer, verbatim. Reading it — normalising result shapes,
    # pulling out a vendor-reported cost — was the layer this design removed.
    return JSONResponse(
        status_code=200,
        content=response.payload,
        background=metered.completed_after_response(upstream_status=response.status_code),
    )
