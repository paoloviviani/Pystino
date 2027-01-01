"""The metering every ``/v1`` route shares.

Five surfaces now bill through the same ledger: chat completions, embeddings,
responses, Anthropic messages and image generation. What differs between them
is the request shape, the usage shape and the streaming protocol. What must
*not* differ is the ordering — resolve, check access, reserve, record, call,
settle — because that ordering is the only thing standing between a caller and
an unmetered request.

So it lives here once. A route supplies the protocol-specific parts and calls
these in order; it does not get to reinvent when the reservation happens or
whether a refused upstream releases or settles.

**Every exit path settles; none of them releases.** The two routes that existed
before this module disagreed on that — the chat route settled a failed request
and the embeddings route released it — and the disagreement was invisible
because for a failure with no output the two are the same thing. They are not
the same thing in general: ``settle`` charges whatever was actually used and
``release`` charges zero, so releasing after a provider failed *mid-generation*
would hand back tokens the provider had already billed us for. Settling is
correct in both cases, so it is the only one used here, and the recorder
decides what "actually used" means — it already returns zero for a request that
failed before producing anything.
"""

from __future__ import annotations

import logging
import random
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, NoReturn, TypeVar, cast

import anyio
from fastapi import Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.background import BackgroundTask

from gateway import circuit_breaker, failover_notice, metrics, provider_credit, route_policy
from gateway.access import accessible_model_by_name, alias_targets, alias_unavailable_reason
from gateway.accounting import RequestAccounting, RequestContext, TokenCounts
from gateway.accounting.cost import CostBreakdown, compute_cost, select_price
from gateway.accounting.search_price import quote_search
from gateway.accounting.tokens import TokenEstimator
from gateway.capabilities import holds_byok
from gateway.catalogue import Catalogue, CatalogueFacts, takes_thinking_field
from gateway.config import EffectivePolicy, Settings
from gateway.db import release_connection
from gateway.deps import Principal
from gateway.errors import (
    AliasUnavailableError,
    BadRequestError,
    ByokNotAllowedError,
    ContentBlockedError,
    ModelNotFoundError,
    RoutingRefusedError,
    ServiceUnavailableError,
    UpstreamUnavailableError,
    error_response,
)
from gateway.fx import FXService
from gateway.models import (
    MY_PREFIX,
    ApiSurface,
    LimitMetric,
    LimitRule,
    ModelDef,
    ModelKind,
    Provider,
    UsageRecord,
    UsageSource,
    UsageStatus,
)
from gateway.plugins.base import ROUTER_ROUTING_FIELDS
from gateway.plugins.base import ProviderKind as PluginKind
from gateway.privacy import attribution
from gateway.privacy.combine import Combined, plan
from gateway.privacy.evaluate import Facts
from gateway.privacy.finds import ContentJudge
from gateway.privacy.state import state_of
from gateway.protocols import move_thinking
from gateway.providers import ProviderConfigurationError, ProviderRegistry
from gateway.quota import (
    QuotaAmounts,
    QuotaEngine,
    QuotaExceeded,
    QuotaSubject,
    QuotaTarget,
    QuotaUnavailable,
    Reservation,
)
from gateway.quota.engine import rule_matches_target
from gateway.redaction import RedactionOutcome, Redactor
from gateway.redaction.http import RedactionUnavailableError, screened_texts
from gateway.redaction.report import build_detail, build_summary
from gateway.redaction.resolver import RedactionResolver
from gateway.request_id import STATE_KEY as LEDGER_ID_STATE_KEY
from gateway.routing import (
    Candidate,
    SelectionContext,
    StickyHit,
    needs_write,
    recall,
    remember,
    rule_named,
    session_key_hash,
    status_falls_back,
)
from gateway.types import utcnow
from gateway.upstream import OpenAICompatibleUpstream, UpstreamError

logger = logging.getLogger(__name__)

#: Which model kinds each surface will serve, and the route to send someone to
#: when they get it wrong. Held as data rather than as an ``if`` per route so
#: that adding a surface cannot quietly skip the check.
_SURFACE_KINDS: dict[ApiSurface, tuple[ModelKind, ...]] = {
    ApiSurface.CHAT_COMPLETIONS: (ModelKind.CHAT,),
    # The Responses and Messages surfaces are alternative shapes for the same
    # conversational models, not a different kind of model.
    ApiSurface.RESPONSES: (ModelKind.CHAT,),
    ApiSurface.MESSAGES: (ModelKind.CHAT,),
    ApiSurface.EMBEDDINGS: (ModelKind.EMBEDDING,),
    ApiSurface.IMAGES: (ModelKind.IMAGE,),
    ApiSurface.OCR: (ModelKind.OCR,),
    ApiSurface.TRANSCRIPTION: (ModelKind.TRANSCRIPTION,),
    ApiSurface.TRANSCRIPTION_REALTIME: (ModelKind.TRANSCRIPTION,),
    ApiSurface.SPEECH: (ModelKind.SPEECH,),
    ApiSurface.SEARCH: (ModelKind.SEARCH,),
    ApiSurface.DECISIONS: (ModelKind.DECISION,),
    ApiSurface.RERANK: (ModelKind.RERANK,),
}

_KIND_ROUTES: dict[ModelKind, str] = {
    ModelKind.CHAT: "/v1/chat/completions, /v1/responses or /v1/messages",
    ModelKind.EMBEDDING: "/v1/embeddings",
    ModelKind.IMAGE: "/v1/images/generations",
    ModelKind.OCR: "/v1/ocr",
    ModelKind.TRANSCRIPTION: "/v1/audio/transcriptions",
    ModelKind.SPEECH: "/v1/audio/speech",
    ModelKind.SEARCH: "/v1/search",
    ModelKind.DECISION: "/v1/decisions or /v1/systemone",
    ModelKind.RERANK: "/v1/rerank",
}


@dataclass(frozen=True, slots=True)
class ResolvedModel:
    """What a request will actually be served by, and what the caller asked for.

    Two fields because an alias makes them different (ADR 0101): ``model`` is
    always the **target**, because everything downstream — the upstream call,
    the price, the quota, the ledger's ``model_id`` — follows what serves the
    request, while ``requested_name`` is the name the caller sent, which the
    ledger keeps beside it so a retarget cannot rewrite history.

    A frozen dataclass rather than an attribute hung on the ORM row, which was
    the tempting spelling: the row is in the identity map and the attribute
    would outlive the request that set it, so a second resolution of the same
    alias in one session would read the first one's value.
    """

    model: ModelDef
    requested_name: str
    #: Which try this is (1-based) in the plan the request was given, and
    #: whether it is the last one. A failure on a non-last attempt moves on to
    #: the next target (see `AttemptFailed`); on the last it is the caller's
    #: answer, exactly as it is for a direct call. A direct call is attempt 1 of
    #: 1, so nothing here changes for it.
    attempt: int = 1
    last: bool = True
    #: Whether this came through an alias with several targets, i.e. whether the
    #: ledger should number the attempt.
    routed: bool = False
    #: Whether a provider or model quota that refuses this attempt ends the
    #: request. True on the first attempt, unless a session's pin put that
    #: target in front of the rule's own choice; a later attempt moves on.
    quota_final: bool = True
    #: The message field this target's provider reads earlier thinking from, as
    #: its catalogue entry says. Per attempt: a fallback may read another name.
    thinking_field: str | None = None
    #: A session's pin put this target in front of the rule's own choice. A
    #: quota refusal then hands the request to `RoutePlan.as_new_session`, even
    #: with one attempt allowed: the refused pin is not one of them.
    displaced_pin: bool = False
    #: The error-handling, attempt and breaker settings this attempt runs under
    #: (`route_policy`): the alias's, over the target's, over the deployment's.
    #: Only read when ``routed``; a direct call relays every error.
    policy: route_policy.RoutePolicy = route_policy.DEFAULT

    @property
    def via_alias(self) -> bool:
        """Whether the caller reached this model through an alias.

        Cheap enough to ask per request and the only honest way to phrase the
        two things that differ: which name goes in ``requested_model``, and
        which name a "wrong kind" error quotes back at the caller.
        """
        return self.requested_name != self.model.api_name

    @property
    def provider(self) -> Provider:
        """The provider that will serve this request.

        **Non-optional by construction**, which is the point of carrying the
        resolution rather than the raw row: ``ck_models_alias_or_served`` makes
        an alias's provider null and a served model's not, and resolution never
        returns an alias. Every reader that used to take a ``ModelDef`` and hope
        now has to go through here, so the null case is one check in one place
        instead of an ``AttributeError`` on a request that worked.
        """
        provider = self.model.provider
        if provider is None:  # pragma: no cover - the constraint forbids this
            raise AliasUnavailableError(
                f"The model alias {self.requested_name!r} has no available target."
            )
        return provider

    @property
    def upstream_model(self) -> str:
        """The name to send the provider — the target's, never the alias's.

        Same construction as :attr:`provider`, and the same reasoning: an alias
        has no upstream name of its own, so sending one would send ``None`` and
        let the provider reject the request with its own error, which is the
        failure mode this whole module exists to avoid.
        """
        upstream = self.model.upstream_model
        if upstream is None:  # pragma: no cover - the constraint forbids this
            raise AliasUnavailableError(
                f"The model alias {self.requested_name!r} has no available target."
            )
        return upstream


class AttemptFailed(Exception):
    """One target of a routed alias could not serve this request; try the next.

    Raised only for a **non-last** attempt, and only after that attempt's ledger
    row has been finalised and its reservation settled, so catching it leaves
    nothing open. It carries what the caller would have been given had this been
    the only target (``response`` for a pass-through or a 429, ``error`` for a
    503), which is what the planner hands on if it turns out nothing else is
    left. Never escapes `serve_with_failover`.
    """

    def __init__(
        self,
        reason: str,
        *,
        response: Response | None = None,
        error: Exception | None = None,
        billing: bool = False,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        #: The upstream said our account there has no credit; the credit
        #: notifier announces that, so the hidden-error mail skips it.
        self.billing = billing
        self.response = response
        self.error = error


ResponseT = TypeVar("ResponseT", bound=Response)


@dataclass(frozen=True, slots=True)
class _Sticky:
    """What the planner learned about this session, for the write after serving."""

    alias_id: uuid.UUID
    key_hash: str
    ttl_seconds: int
    hit: StickyHit | None


@dataclass(frozen=True, slots=True)
class RoutePlan:
    """The targets to try for one request, in order (issue P1).

    One element for a direct call or an alias with a single target; up to
    `MAX_ATTEMPTS` for a routed alias. ``attempts[i].last`` is true only on the
    final one.

    ``as_new_session`` is filled only when a pin displaced the rule's choice:
    the rule's order without that target, numbered from 2. It replaces the rest
    of ``attempts`` if the pin is refused by quota.
    """

    attempts: tuple[ResolvedModel, ...]
    sticky: _Sticky | None = None
    as_new_session: tuple[ResolvedModel, ...] = ()

    @property
    def first(self) -> ResolvedModel:
        return self.attempts[0]


def _wrong_kind(name: str, model: ModelDef) -> BadRequestError:
    # The name quoted back is the one the caller sent. "…is an embedding model"
    # naming a model they never asked for sends them off to fix a request that
    # was already correct.
    return BadRequestError(
        f"{name!r} is a{'n' if model.kind.value[0] in 'aeiou' else ''} "
        f"{model.kind.value} model. Use {_KIND_ROUTES[model.kind]} for it.",
        code="wrong_model_kind",
    )


def _facts_of(target: ModelDef, catalogue: Catalogue | None) -> CatalogueFacts | None:
    """The catalogue's facts about the provider behind *target*, if it is linked."""
    provider = target.provider
    if catalogue is None or provider is None:
        return None
    return catalogue.facts_for(provider.catalogue_id)


def _thinking_field_of(target: ModelDef, catalogue: Catalogue | None) -> str | None:
    """The catalogue's ``thinking_field`` for the provider behind *target*.

    The row's type is asked too: it can differ from the entry's.
    """
    provider = target.provider
    if catalogue is None or provider is None:
        return None
    entry = catalogue.get(provider.catalogue_id)
    if entry is None or entry.thinking_field is None:
        return None
    if not takes_thinking_field(provider.plugin):
        return None
    return entry.thinking_field


async def resolve_plan(
    session: AsyncSession,
    name: str,
    *,
    principal: Principal,
    surface: ApiSurface,
    affinity: str | None = None,
    fx: FXService | None = None,
    currency: str = "EUR",
    rng: random.Random | None = None,
    catalogue: Catalogue | None = None,
) -> RoutePlan:
    """The models to try for this caller and surface, or a 404/400/503 saying why not.

    "Not available to you" and "does not exist" deliberately answer the same
    404: which models another group can reach is not this caller's business.
    A model that exists and is the wrong *kind* is a 400 instead — that is a
    mistake the caller can fix, so the answer names the route that would have
    worked rather than forwarding the request to fail upstream with a
    provider-specific error nobody can act on.

    **Access is decided on the name the caller sent, and only that name**
    (ADR 0101). If that name is an alias, the alias row is the grant and the
    targets are loaded with no access filter at all; a caller who may use `fast`
    and not the models behind it is exactly the case the alias exists for. Each
    target is returned as a served model, so provider, upstream name, prices,
    input limits and kind all follow it.

    For an alias with several targets the order is: unavailable targets dropped
    (inactive, inactive provider, wrong kind), the alias's rule applied, then —
    when the caller sent a session key and the alias has stickiness on — the
    target that session last used moved to the front if it is still in the list.
    """
    byok = holds_byok(principal.user)
    if name.startswith(MY_PREFIX) and not byok:
        # The caller's own capability, so saying so leaks nothing: a clearer
        # answer than a 404 for someone whose private models are held back.
        raise ByokNotAllowedError(
            "Your own providers and models (my/...) are not available to this account: "
            "bring-your-own-key is not enabled for any of your groups."
        )
    # A deployment model is granted to a group, so it needs the caller's billing
    # group (and refuses a caller with none, as authentication once did for all
    # of them). `my/<name>` is the caller's own and bills nothing: it needs no
    # group, which is what lets a BYOK user with no group use their models.
    if name.startswith(MY_PREFIX):
        group_ids = [principal.billing_group.id] if principal.billing_group else []
    else:
        group_ids = [principal.require_billing_group().id]
    stmt = accessible_model_by_name(name, user_id=principal.user.id, group_ids=group_ids, byok=byok)
    model = (await session.execute(stmt)).scalars().first()
    if model is None:
        raise ModelNotFoundError(
            f"The model {name!r} does not exist or you do not have access to it."
        )

    allowed = _SURFACE_KINDS[surface]
    if not model.is_alias:
        if model.kind not in allowed:
            raise _wrong_kind(name, model)
        # What follows can wait on another service (a classifier, a document
        # reader) without needing the database.
        await release_connection(session)
        direct = ResolvedModel(
            model=model,
            requested_name=name,
            thinking_field=_thinking_field_of(model, catalogue),
        )
        return RoutePlan(attempts=(direct,))

    rows = (await session.execute(alias_targets(model))).unique().all()
    candidates: list[Candidate] = []
    wrong_kind: ModelDef | None = None
    reasons = []
    for target, position, weight in rows:
        reason = alias_unavailable_reason(model, target)
        if reason is not None:
            reasons.append(reason)
        elif target.kind not in allowed:
            wrong_kind = wrong_kind or target
        else:
            candidates.append(
                Candidate(
                    target=target,
                    position=position,
                    weight=weight,
                    facts=_facts_of(target, catalogue),
                )
            )
    if not candidates and wrong_kind is not None:
        raise _wrong_kind(name, wrong_kind)

    rule = rule_named(model.route_rule)
    context = SelectionContext(
        alias=model,
        surface=surface,
        session_key=affinity,
        currency=currency,
        fx=fx,
        rng=rng or random.Random(),  # noqa: S311 - ordering targets, not secrets
    )
    # An out-of-credit provider is skipped (one probe per few minutes), before
    # the rule orders what is left, so no rule can put it first.
    candidates = await provider_credit.filter_marked(session, candidates)
    # A price-based rule may read an exchange rate, on a session of its own.
    await release_connection(session)
    ordered = await rule.order(candidates, context) if candidates else []
    if not ordered:
        logger.info(
            "alias %r is unavailable: %s",
            model.name,
            reasons[0] if reasons else "no target",
        )
        raise AliasUnavailableError(f"The model alias {model.name!r} has no available target.")

    # A target that keeps failing is skipped for a cool-down (P36), and only on a
    # routed alias: with one target there is nothing to fall back to. Before
    # stickiness, so a pin on a down target does not put it first. If every
    # target is down they are all kept, in the rule's order.
    if len(rows) > 1:
        admitted = [c for c in ordered if circuit_breaker.BREAKER.admit(c.target.id)]
        if admitted:
            ordered = admitted

    # Stickiness is decided by how many targets the alias *has*, not how many
    # are up: a session pinned to B while A was down must still be on B when A
    # comes back, which is the whole point of pinning it.
    sticky: _Sticky | None = None
    displaced = False
    if len(rows) > 1 and affinity and model.route_sticky_ttl_seconds > 0:
        key_hash = session_key_hash(principal.user.id, affinity)
        hit = await recall(session, model.id, key_hash)
        sticky = _Sticky(
            alias_id=model.id,
            key_hash=key_hash,
            ttl_seconds=model.route_sticky_ttl_seconds,
            hit=hit,
        )
        if hit is not None:
            pinned = [c for c in ordered if c.target.id == hit.target_model_id]
            if pinned:
                displaced = pinned[0] is not ordered[0]
                ordered = pinned + [c for c in ordered if c is not pinned[0]]

    await release_connection(session)  # as for a direct call, above
    routed = len(rows) > 1
    policy = route_policy.policy_for(model)

    def numbered(targets: list[Candidate], first: int) -> tuple[ResolvedModel, ...]:
        chosen = targets[: policy.max_attempts]
        return tuple(
            ResolvedModel(
                model=candidate.target,
                requested_name=name,
                attempt=first + index,
                last=index == len(chosen) - 1,
                routed=routed,
                quota_final=index == 0,
                thinking_field=_thinking_field_of(candidate.target, catalogue),
                policy=policy,
            )
            for index, candidate in enumerate(chosen)
        )

    attempts = numbered(ordered, 1)
    as_new_session: tuple[ResolvedModel, ...] = ()
    if displaced:
        # The pin is in front and everything behind it is in the rule's order.
        attempts = (replace(attempts[0], quota_final=False, displaced_pin=True), *attempts[1:])
        as_new_session = numbered(ordered[1:], 2)
    return RoutePlan(attempts=attempts, sticky=sticky, as_new_session=as_new_session)


async def resolve_model(
    session: AsyncSession,
    name: str,
    *,
    principal: Principal,
    surface: ApiSurface,
    affinity: str | None = None,
) -> ResolvedModel:
    """The one model this request will be served by, with no fallback.

    For the surfaces that do not retry (OCR and search): the plan's first choice,
    with stickiness honoured on the way in but never written, since nothing here
    knows the call succeeded. A routed alias on those surfaces is therefore
    served by its rule's first pick and fails if that target fails.
    """
    plan = await resolve_plan(
        session, name, principal=principal, surface=surface, affinity=affinity
    )
    first = plan.first
    return ResolvedModel(model=first.model, requested_name=first.requested_name)


async def dereference(session: AsyncSession, resolved: ResolvedModel) -> ResolvedModel:
    """Replace an alias with its first target; a served model passes straight through.

    Separate from :func:`resolve_model` because the search surface has a second
    way in — a group policy naming a backend by id rather than by the caller's
    own name — and that path needs the same dereference without re-running the
    access check it has already done by a different route. One target, no
    fallback, as for `resolve_model`.
    """
    alias = resolved.model
    if not alias.is_alias:
        return resolved
    rows = (await session.execute(alias_targets(alias))).unique().all()
    candidates = [
        Candidate(target=target, position=position, weight=weight)
        for target, position, weight in rows
        if alias_unavailable_reason(alias, target) is None
    ]
    ordered = (
        await rule_named(alias.route_rule).order(
            candidates, SelectionContext(alias=alias, surface=ApiSurface.SEARCH)
        )
        if candidates
        else []
    )
    if not ordered:
        logger.info("alias %r is unavailable", alias.name)
        raise AliasUnavailableError(f"The model alias {alias.name!r} has no available target.")
    return ResolvedModel(model=ordered[0].target, requested_name=resolved.requested_name)


def _alias_label(resolved: ResolvedModel) -> str:
    """The alias a caller named, for the failover counter; a member's own is ``byok``."""
    return "byok" if resolved.model.is_private else resolved.requested_name


def _counts_against_target(reason: str) -> bool:
    """Whether a failed attempt says the *target* is unwell (see `circuit_breaker`).

    A connection error, a timeout or a 5xx. Not a 401, 402, 403 or 429: those are
    our credential, balance or rate limit at that provider, which
    ``provider_credit`` already handles, and a 4xx is the request's.
    """
    return reason == "upstream_unreachable" or (
        reason.startswith("upstream_5") and reason[len("upstream_") :].isdigit()
    )


def _breaker_failure(resolved: ResolvedModel) -> None:
    if not resolved.routed or resolved.model.is_private:
        return
    changed = circuit_breaker.BREAKER.failure(
        resolved.model.id,
        threshold=resolved.policy.breaker_failures,
        cooldown=resolved.policy.breaker_cooldown_seconds,
    )
    if changed is not None:
        logger.warning(
            "target %r of alias %r is marked down for %.0fs after repeated failures",
            resolved.model.name,
            resolved.requested_name,
            resolved.policy.breaker_cooldown_seconds,
        )
        metrics.route_breaker(resolved.model.name, changed.value)


def _breaker_success(resolved: ResolvedModel) -> None:
    if not resolved.routed or resolved.model.is_private:
        return
    changed = circuit_breaker.BREAKER.success(resolved.model.id)
    if changed is not None:
        logger.info(
            "target %r of alias %r is serving again", resolved.model.name, resolved.requested_name
        )
        metrics.route_breaker(resolved.model.name, changed.value)


async def open_stream(
    stack: AsyncExitStack,
    opener: AbstractAsyncContextManager[Any],
    metered: Metered,
) -> tuple[Any, AsyncIterator[bytes]]:
    """Open an upstream stream and wait for its first byte, on a routed alias.

    Returns the response and the byte iterator to read it with (the first chunk
    is put back in front). If nothing arrives within
    ``metered.first_byte_limit`` the wait raises `UpstreamError` with a timeout
    as its cause, which the route already turns into a failed attempt: the next
    target is tried and the breaker counts it. This is the only place a hung
    upstream is cut, and only before the first byte has reached the client; a
    stream that has started is never interrupted. With no limit (a direct call,
    an alias with one target) it is a plain open.
    """
    limit = metered.first_byte_limit
    if limit is None:
        response = await stack.enter_async_context(opener)
        return response, response.aiter_bytes()
    try:
        with anyio.fail_after(limit):
            response = await stack.enter_async_context(opener)
            if response.status_code >= 400:
                return response, response.aiter_bytes()
            source = response.aiter_bytes()
            first = await anext(source, None)
    except TimeoutError as exc:
        raise UpstreamError(f"no first byte within {limit:g}s", cause=exc) from exc

    async def chained() -> AsyncIterator[bytes]:
        if first is not None:
            yield first
            async for chunk in source:
                yield chunk

    return response, chained()


async def serve_with_failover[ResponseT: Response](
    session: AsyncSession,
    plan: RoutePlan,
    serve: Callable[[ResolvedModel], Awaitable[ResponseT]],
) -> ResponseT:
    """Run ``serve`` against each target of the plan until one answers.

    ``serve`` is a route's whole post-resolution pipeline (redact, count,
    admit, record, call, shape the answer), so everything per-target — the
    redaction policy, the input limit, the price, the quota rules that name the
    target — is evaluated per attempt for free. A non-last attempt that cannot
    serve raises `AttemptFailed` *after* settling its own row and reservation;
    this moves on. The last attempt's outcome is the caller's, as it is for a
    direct call.

    A response with a status below 400 pins the session (when the plan has a
    sticky memory) to the target that produced it. A failure to write that
    memory is logged and never fails the request: stickiness is an optimisation
    on top of an answer the caller already has.
    """
    failure: AttemptFailed | None = None
    queue = list(plan.attempts)
    while queue:
        resolved = queue.pop(0)
        try:
            response = await serve(resolved)
        except AttemptFailed as failed:
            logger.info(
                "attempt %d on %s failed (%s); trying the next target",
                resolved.attempt,
                resolved.model.name,
                failed.reason,
            )
            failure = failed
            refused = failed.reason == "quota_exceeded"
            # Nothing upstream has failed, so the request goes on exactly as a
            # new session's would.
            if refused and resolved.displaced_pin:
                queue = list(plan.as_new_session)
            # A refusal by our own quota is not an upstream error to report.
            if not refused and resolved.routed and not resolved.model.is_private:
                failover_notice.TALLY.record(
                    resolved.model.id,
                    resolved.model.name,
                    resolved.requested_name,
                    failed.reason,
                    billing=failed.billing,
                )
            if _counts_against_target(failed.reason):
                _breaker_failure(resolved)
            metrics.route_failover(_alias_label(resolved), "failover")
            continue
        except Exception as exc:
            # The last attempt raised (not an AttemptFailed): the caller gets the
            # error, and the alias still ran out of targets.
            if isinstance(exc, UpstreamUnavailableError):
                _breaker_failure(resolved)
            if resolved.attempt > 1:
                metrics.route_failover(_alias_label(resolved), "exhausted")
            raise
        if resolved.attempt > 1:
            metrics.route_failover(
                _alias_label(resolved), "recovered" if response.status_code < 400 else "exhausted"
            )
        if response.status_code >= 500:
            # The last attempt's own 5xx, returned as the caller's answer.
            _breaker_failure(resolved)
        elif response.status_code < 400:
            _breaker_success(resolved)
        if response.status_code < 400:
            await _stick(session, plan, resolved)
            # Only when the provider was marked when this request was resolved:
            # one attribute read, no query, on every request that matters.
            if resolved.model.provider is not None and (
                resolved.model.provider.out_of_credit_at is not None
            ):
                await provider_credit.clear(session, resolved.provider.id)
        return response
    # Unreachable by construction (the last attempt never raises AttemptFailed);
    # kept so that a future change cannot turn it into a silent `None`.
    assert failure is not None
    if failure.error is not None:
        raise failure.error
    assert failure.response is not None
    return cast(ResponseT, failure.response)


async def _stick(session: AsyncSession, plan: RoutePlan, resolved: ResolvedModel) -> None:
    sticky = plan.sticky
    if sticky is None:
        return
    now = utcnow()
    if not needs_write(sticky.hit, resolved.model.id, sticky.ttl_seconds, now):
        return
    try:
        await remember(
            session,
            sticky.alias_id,
            sticky.key_hash,
            resolved.model.id,
            sticky.ttl_seconds,
            now=now,
        )
    except Exception:
        logger.exception("could not remember the session's target; continuing unpinned")


def enforce_input_limit(model: ModelDef, prompt_tokens: int) -> None:
    """Refuse a prompt over the operator-set input cap, before any accounting.

    ``max_input_tokens`` is set by hand (no catalogue reports it), so a request
    that exceeds it is rejected here with a 400 naming the limit — an error the
    caller can act on — rather than forwarded to fail upstream with whatever the
    vendor's message happens to be. Null means unknown, never zero: the check
    must be silent exactly when the operator has not recorded a limit.
    """
    if model.max_input_tokens is not None and prompt_tokens > model.max_input_tokens:
        raise BadRequestError(
            f"This prompt is about {prompt_tokens} tokens; model "
            f"{model.name!r} accepts at most {model.max_input_tokens} input tokens.",
            code="prompt_too_long",
        )


async def resolve_upstream(
    providers: ProviderRegistry, resolved: ResolvedModel
) -> OpenAICompatibleUpstream:
    """That model's provider, with that provider's credentials and pool.

    Surfaces here, before any accounting row exists, so a misconfigured
    provider never leaves an orphaned in-progress row behind.

    Takes the resolution rather than the row so that the provider is
    ``resolved.provider`` — the **target's**, for an alias — and a caller
    cannot pass an alias row here and get an ``AttributeError`` on the hot path.
    """
    try:
        return await providers.upstream_for(resolved.provider)
    except ProviderConfigurationError as exc:
        logger.error("provider misconfigured for model %s: %s", resolved.model.name, exc)
        error = UpstreamUnavailableError(str(exc))
        if not resolved.last:
            # A target we cannot even call is the operator's fault, not the
            # request's: the next one may be fine. No row exists yet, so there
            # is nothing to settle.
            raise AttemptFailed("provider_misconfigured", error=error) from exc
        raise error from exc


async def estimate_cost(
    model: ModelDef,
    counts: TokenCounts,
    *,
    currency: str,
    fx: FXService | None = None,
) -> CostBreakdown:
    """The worst-case cost of the request, in the **billing currency**.

    The quota engine compares this against limits set in the billing currency,
    so a price in a foreign currency converts here — the one decision point
    ADR 0054 allows conversion at besides settle. No rate (API down, nothing
    stored yet) refuses the request rather than serving it unmetered: a cost
    ceiling that silently stops applying because the rate service had a bad
    day is worse than an explicit outage.
    """
    price = select_price(list(model.prices))
    if price is None:
        return CostBreakdown.zero(currency)
    breakdown = compute_cost(counts, price, fallback_currency=currency)
    if breakdown.currency.upper() != currency.upper():
        rate = await fx.rate(breakdown.currency, currency) if fx is not None else None
        if rate is None:
            raise BadRequestError(
                f"model {model.name!r} is priced in {breakdown.currency} and no "
                f"{breakdown.currency}->{currency} exchange rate is available; try "
                "again shortly or price it in the billing currency",
                code="fx_rate_unavailable",
            )
        return breakdown.scaled(rate.rate, currency)
    return breakdown


#: A counterparty's own cost figures, removed from a response before this
#: gateway puts its charge on it (see `Metered.report_charge`).
_PROVIDER_COST_KEYS = ("cost", "cost_details", "cost_currency", "credits")


def scrub_provider_cost(body: dict[str, Any], *, usage_key: str = "usage") -> None:
    """Remove what the counterparty says it charged from a response body."""
    body.pop("billing_cost", None)
    usage = body.get(usage_key)
    if isinstance(usage, dict):
        for key in _PROVIDER_COST_KEYS:
            usage.pop(key, None)


@dataclass(slots=True)
class Metered:
    """One request's reservation and its usage row, held together.

    They are one object because they have to be released or settled together:
    a reservation that outlives its row silently blocks a budget, and a row
    finalised without settling leaves the counter high until the window rolls.
    """

    accounting: RequestAccounting
    reservation: Reservation
    quota: QuotaEngine
    #: True on a non-last attempt of a routed alias: a failure that is the
    #: target's, not the request's, ends *this attempt* (row finalised, quota
    #: settled, as ever) and raises `AttemptFailed` instead of answering.
    may_fall_back: bool = False
    #: The error mode of this attempt (`route_policy`): which upstream error
    #: statuses move a non-last attempt on to the next target.
    error_mode: str = route_policy.STANDARD
    #: For the warning a credential or balance failure logs.
    provider_name: str = ""
    #: Seconds a *streamed* request on a routed alias may wait for the first
    #: byte before the target counts as hung (circuit breaker, P36). None for a
    #: direct call or an alias with one target, which have nowhere to go.
    first_byte_limit: float | None = None
    #: `ResolvedModel.thinking_field` of this attempt.
    thinking_field: str | None = None

    def shape_payload(self, payload: dict[str, Any], *, surface: ApiSurface) -> dict[str, Any]:
        """Let the counterparty's plugin adjust the body before it is sent.

        Called by every ``/v1`` route rather than by the one that happened to
        need it, so the seam is not a trap: this replaced
        ``providers.forward_stream_options``, which lived in the chat route
        alone, and the next thing a counterparty needs adding to a body will
        have somewhere to go without another column.

        Reuses the plugin the recorder already resolved, so a request cannot
        shape its body with one plugin and read its usage with another.
        """
        plugin = self.accounting.plugin
        if plugin.kind is PluginKind.ROUTER:
            # A router lets the body choose its sub-providers, regions and
            # fallbacks: a caller could route around the deployment's policy
            # (an EU-only or zero-retention one) with `provider` or `models`.
            # `extra="allow"` carries them through, so drop them here unless
            # the plugin declares that callers may send them.
            allowed = getattr(plugin, "caller_routing_fields", ())
            for name in ROUTER_ROUTING_FIELDS:
                if name not in allowed:
                    payload.pop(name, None)
        # A counterparty that takes our correlation id in the body (Melious's
        # `request_id`) gets it, so its logs and bill carry the id this ledger
        # has. Only on the chat surface, the one its field was verified on; a
        # value the caller set is theirs and stays.
        field = getattr(plugin, "request_id_body_field", None)
        if field and surface is ApiSurface.CHAT_COMPLETIONS:
            payload.setdefault(field, self.accounting.request_id)
        payload = plugin.prepare_payload(payload, surface=surface)
        if self.thinking_field and surface is ApiSurface.CHAT_COMPLETIONS:
            # A new dict and new messages: the ones given are shared with the
            # next attempt of a routed alias.
            messages = move_thinking(payload.get("messages") or [], self.thinking_field)
            payload = {**payload, "messages": messages}
        return payload

    def scrub_cost_beside_usage(self, body: dict[str, Any]) -> None:
        """Remove a counterparty's bare ``cost`` that sits beside ``usage``.

        Only for a plugin that says it reports one (Eden AI's chat), and only on
        the chat surface: another surface's top-level ``cost`` can be part of the
        answer itself (an Eden AI decision carries one), and is not ours to drop.
        """
        if getattr(self.accounting.plugin, "cost_beside_usage", False):
            body.pop("cost", None)

    async def report_charge(self, body: dict[str, Any], *, usage_key: str = "usage") -> None:
        """Put this gateway's charge for the request on the response body.

        ``usage.cost`` (a number) and ``usage.cost_currency`` (ISO code): what
        this request costs the caller, in the billing currency, the figure the
        ledger row will hold. A downstream Pystino bills from it (ADR 0145
        amendment). Whatever cost the *counterparty* put in the body is removed
        first, always: it is the upstream's own cost and is never the caller's
        business. Nothing is added for a request that is not billed to the
        caller or has no price; never raises.
        """
        scrub_provider_cost(body, usage_key=usage_key)
        try:
            quoted = await self.accounting.quote()
        except Exception:
            logger.warning("could not quote the charge for the response", exc_info=True)
            return
        if quoted is None:
            return
        usage = body.get(usage_key)
        if not isinstance(usage, dict):
            usage = {}
            body[usage_key] = usage
        usage["cost"], usage["cost_currency"] = float(quoted[0]), quoted[1]

    async def upstream_unreachable(
        self, exc: Exception, *, message: str | None = None
    ) -> UpstreamUnavailableError:
        """Record the failure, settle at the true cost, and build the 503.

        Nothing was generated, so the actuals are zero and the reservation is
        handed back in full — but by the same path as every other outcome.
        """
        metrics.upstream_error(
            self.provider_name, metrics.upstream_error_kind(exc=exc), byok=self.accounting.byok
        )
        actuals = await self.accounting.finalise(
            status=UsageStatus.UPSTREAM_ERROR,
            error_code="upstream_unreachable",
            error_message=str(exc),
        )
        await self.quota.settle(self.reservation, actuals)
        error = UpstreamUnavailableError(message or "The upstream provider could not be reached.")
        if self.may_fall_back:
            raise AttemptFailed("upstream_unreachable", error=error)
        return error

    async def upstream_refused(
        self,
        *,
        status_code: int,
        message: str | None,
        content: Any,
        upstream_status: int | None = None,
    ) -> JSONResponse:
        """Record a non-2xx, settle, and pass the provider's error through.

        Passed through rather than rewritten because clients act on these: a
        provider's own "context length exceeded" is more useful than any
        summary of it this gateway could invent.

        ``upstream_status`` separates the two numbers for the one case where
        they differ: the counterparty answered **2xx** with a body this
        deployment cannot read, so the caller gets a 502 and the ledger must
        still record what the counterparty actually did. Defaulting it to
        ``status_code`` keeps every other caller — where the two genuinely are
        the same number — unchanged. Writing 502 into ``upstream_status`` there
        would send whoever reconciles the bill looking for a failure on the
        vendor's side that never happened, which is the same class of mistake
        as the estimated-usage disclosure recorded in AGENTS.md.
        """
        metrics.upstream_error(
            self.provider_name,
            metrics.upstream_error_kind(status_code=status_code),
            byok=self.accounting.byok,
        )
        actuals = await self.accounting.finalise(
            status=UsageStatus.UPSTREAM_ERROR,
            upstream_status=status_code if upstream_status is None else upstream_status,
            error_code="upstream_error",
            error_message=message,
        )
        await self.quota.settle(self.reservation, actuals)
        await self.accounting.note_upstream_refusal(status_code, content, message)
        response = JSONResponse(
            status_code=status_code, content=content if content is not None else {}
        )
        if self.may_fall_back and status_falls_back(status_code, content, message, self.error_mode):
            if status_code in (401, 402, 403):
                logger.warning(
                    "provider %r answered %d (our credential, balance or quota, not the "
                    "request); falling back to the next target",
                    self.provider_name,
                    status_code,
                )
            raise AttemptFailed(
                f"upstream_{status_code}",
                response=response,
                billing=provider_credit.is_billing_refusal(
                    status_code, content, message, plugin=self.accounting.plugin.name
                ),
            )
        return response

    async def completed(self, *, upstream_status: int | None = None) -> QuotaAmounts:
        actuals = await self.accounting.finalise(
            status=UsageStatus.COMPLETED, upstream_status=upstream_status
        )
        await self.quota.settle(self.reservation, actuals)
        return actuals

    def completed_after_response(self, *, upstream_status: int | None = None) -> BackgroundTask:
        """The same work, run once the answer is already on its way out.

        Attach to the response instead of awaiting: a Starlette background task
        runs *after* the last byte is sent, so the caller no longer waits for a
        ``UPDATE usage_records`` and a counter settle it has no use for. On a
        ~26ms request that is the couple of milliseconds those two round trips
        cost, and rather more at p95, where they queue behind everything else.

        Three things make this safe rather than merely faster.

        **The row already exists.** It was inserted before the upstream call,
        so a request in this window is visible as ``in_progress`` — which
        reporting already counts separately and discloses as "still in flight
        and excluded" — rather than absent.

        **Nothing downstream reads the return value.** Every caller ignored the
        ``QuotaAmounts`` this returns; the reservation is settled against the
        counter store, not handed back to the route.

        **A failure is logged, not raised.** By the time this runs the caller
        has a 200 and the upstream has served them, so raising would report a
        failure for a request that succeeded and bill them for it anyway. What
        it costs is that a settle which fails leaves the row ``in_progress``
        instead of returning a 500 — visible in the ledger and in the log,
        which is the better of two bad answers.

        Streaming is deliberately **not** routed through here: its
        finalisation already runs in the body iterator's ``finally``, and the
        open cancellation bug there needs ``spawn_finalisation`` and its own
        tests (see AGENTS.md), not a different response class.
        """
        return BackgroundTask(self._settle_quietly, upstream_status)

    async def _settle_quietly(self, upstream_status: int | None) -> None:
        try:
            await self.completed(upstream_status=upstream_status)
        except Exception:
            logger.exception(
                "failed to finalise request %s after the response was sent; its row "
                "stays in_progress",
                self.accounting.request_id,
            )


@dataclass(frozen=True, slots=True)
class WebSearchBound:
    """How many provider-side web searches this request may be charged for.

    Server-side search is billed **per search, on top of tokens** — $10 per
    1,000 for Anthropic — so a request that asks for it has a cost component
    that no token count implies and no `max_tokens` bounds (ADR 0058).

    Two fields because there are two honest answers to "is this a ceiling".
    ``reserved`` is what the quota engine holds. ``enforced`` says whether the
    same number was written into the outgoing tool definition, so the
    counterparty will refuse the search after it. Where it can be, it is: a
    number we reserve against but do not enforce is a figure that looks like a
    ceiling and is not one, which is the shape the OCR surface is stuck with
    (a document's page count has no cap field to write into) and this surface
    is not.
    """

    reserved: int
    enforced: bool
    default: int

    def apply(self, payload: dict[str, Any]) -> None:
        """Write the cap into the tools of *payload*, where the tool takes one.

        Called on the payload rather than on the request body because the
        payload is a dump — mutating the body's copy would change nothing that
        gets sent. Both this and ``reserved`` come out of the same detection
        over the same tools list, which is what stops the number we reserve and
        the number we enforce from drifting apart.
        """
        for tool in _search_tools(payload.get("tools")):
            if _declared_cap(tool) is None and _takes_a_cap(tool):
                tool["max_uses"] = self.default


def _search_tools(tools: Any) -> list[dict[str, Any]]:
    """The server-side search tools in a request's ``tools`` array.

    Matches ``web_search`` and Anthropic's date-versioned
    ``web_search_20250305`` family. Deliberately not OpenRouter's
    ``openrouter:web_search``: that is their namespace for a tool *they*
    execute, and nothing here executes a search.
    """
    if not isinstance(tools, list):
        return []
    found: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        kind = tool.get("type")
        if isinstance(kind, str) and (kind == "web_search" or kind.startswith("web_search_")):
            found.append(tool)
    return found


def _declared_cap(tool: dict[str, Any]) -> int | None:
    cap = tool.get("max_uses")
    return cap if isinstance(cap, int) and cap > 0 else None


def _takes_a_cap(tool: dict[str, Any]) -> bool:
    """Whether ``max_uses`` is a field this tool definition actually has.

    Only the date-versioned Anthropic family. Writing it into OpenAI's
    ``web_search`` tool — whose options are ``search_context_size``,
    ``filters`` and friends — risks a 400 on a request that would otherwise
    have worked, and refusing somebody's request to protect a reservation is
    the wrong trade.
    """
    return str(tool.get("type", "")).startswith("web_search_")


def bound_web_search(tools: Any, *, default: int) -> WebSearchBound:
    """Read the search cap out of a request, filling in the deployment's.

    A request that does not ask for search reserves nothing: this must not
    put a cost on every ordinary completion.
    """
    found = _search_tools(tools)
    if not found:
        return WebSearchBound(reserved=0, enforced=True, default=default)

    reserved = 0
    enforced = True
    for tool in found:
        if (cap := _declared_cap(tool)) is not None:
            # The caller bounded it themselves, and the provider will hold them
            # to it. Nothing to write and nothing to guess.
            reserved += cap
        else:
            reserved += default
            enforced = enforced and _takes_a_cap(tool)
    return WebSearchBound(reserved=reserved, enforced=enforced, default=default)


async def _admit(
    *,
    fx: FXService,
    session: AsyncSession,
    principal: Principal,
    settings: Settings,
    quota: QuotaEngine,
    resolved: ResolvedModel,
    worst_case: TokenCounts,
    worst_case_own_searches: int,
    search_backend: str | None,
    search_tier: str | None = None,
    surface: ApiSurface,
    realistic_completion: bool = False,
    preloaded_rules: Sequence[LimitRule] | None = None,
) -> Reservation | JSONResponse:
    """Admission: evaluate the quota rules and reserve an estimate, or refuse.

    The estimate is the worst case, except that with *realistic_completion* the
    completion part is the shorter of ``max_tokens`` and what this model's
    requests usually need (:meth:`QuotaEngine.typical_completion`). The caller
    may then use more than was reserved, by at most the difference; the bound
    is written up in ``docs/quotas.md``.

    The 429 is returned, not raised, as :func:`begin` documents.
    """
    model = resolved.model
    is_byok = model.is_private
    subject = (
        QuotaSubject(
            user_id=principal.user.id,
            group_id=None,
            api_key_id=principal.api_key.id if principal.api_key is not None else None,
        )
        if is_byok
        else principal.quota_subject
    )
    # What the request costs before the model says a word. Only a chat-shaped
    # request has parts of its estimate that are predictions (the completion and
    # the searches the model may choose to run); every other kind reserves
    # exactly what it will be charged, so its minimum is its whole estimate
    # (left None).
    prompt_only: TokenCounts | None = None
    if realistic_completion and worst_case.completion > 0:
        prompt_only = replace(worst_case, completion=0, reasoning=0, searches=0)
        typical = await quota.typical_completion(
            session, model.id, default=settings.quota.default_max_output_tokens, byok=is_byok
        )
        worst_case = replace(worst_case, completion=min(worst_case.completion, typical))
    # Converting a foreign price reads the exchange rate on a session of its own.
    await release_connection(session)
    # For a BYOK request, only estimate cost when a matching self-imposed rule
    # limits cost: a requests/tokens cap on an unpriced or foreign-currency own
    # model must not fail on a missing exchange rate.
    needs_cost = not is_byok or (
        preloaded_rules is not None
        and any(rule.metric is LimitMetric.COST for rule in preloaded_rules)
    )
    worst_case_cost = (
        await estimate_cost(model, worst_case, currency=settings.billing_currency, fx=fx)
        if needs_cost
        else CostBreakdown.zero(settings.billing_currency)
    )

    search_cost = Decimal(0)
    if worst_case_own_searches and search_backend is not None:
        search_cost = (
            await quote_search(
                session,
                fx=fx,
                backend=search_backend,
                # The tier the call will be priced at, so the reservation holds
                # what the call will cost and not the backend-wide price: an
                # Eden engine dearer than the default would otherwise be
                # admitted on a figure it then exceeds.
                tier=search_tier,
                count=worst_case_own_searches,
                billing_currency=settings.billing_currency,
            )
        ).billed

    minimum: QuotaAmounts | None = None
    if prompt_only is not None:
        minimum_cost = (
            await estimate_cost(model, prompt_only, currency=settings.billing_currency, fx=fx)
            if needs_cost
            else CostBreakdown.zero(settings.billing_currency)
        )
        minimum = QuotaAmounts(
            tokens=Decimal(prompt_only.total),
            # No search cost: in a chat-shaped request a search is something the
            # model may do (a cap on how many), not something it must.
            cost=minimum_cost.total,
            own_search_requests=Decimal(worst_case_own_searches),
        )

    try:
        reservation = await quota.check_and_reserve(
            session,
            subject,
            QuotaAmounts(
                tokens=Decimal(worst_case.total),
                cost=worst_case_cost.total + search_cost,
                own_search_requests=Decimal(worst_case_own_searches),
            ),
            minimum=minimum,
            # What serves the request, so a rule limited to a provider or a model
            # is checked against the target's own, never the alias's.
            target=QuotaTarget(provider_id=model.provider_id, model_id=model.id),
            byok=is_byok,
            preloaded_rules=preloaded_rules,
        )
    except QuotaExceeded as exc:
        logger.info("quota refusal for user=%s: %s", principal.user.id, exc)
        for violation in exc.violations:
            rule = violation.rule
            metrics.quota_refusal(
                rule.metric.value,
                rule.scope.value,
                "model" if rule.model_id else "provider" if rule.provider_id else "none",
            )
        metrics.refused(
            str(surface),
            metrics.provider_label(resolved.provider.name, byok=model.is_private),
            metrics.model_label(model.api_name, byok=model.is_private),
            "quota_exceeded",
        )
        refusal = error_response(
            f"Quota exceeded. {exc}",
            status_code=429,
            type_="insufficient_quota",
            code="quota_exceeded",
            headers={"retry-after": str(exc.retry_after_seconds)},
        )
        if resolved.displaced_pin or (
            not resolved.last and not (exc.names_provider_or_model and resolved.quota_final)
        ):
            # Admission is per attempt: a rule that names this target (or this
            # target's provider) can refuse here while the next target is fine.
            # No ledger row exists for a refusal, so nothing else to undo.
            #
            # Not when a provider or model limit refuses the rule's own first
            # choice (`quota_final`): that is the owner's "refuse, do not move
            # the request to another provider", so the caller gets the 429
            # naming the provider instead of a quiet detour. A session pinned
            # to a later target may still go on to the rule's choice, and after
            # an earlier target already failed upstream the request has moved on
            # regardless, so the next target is tried rather than the whole
            # alias ending on this one's cap.
            raise AttemptFailed("quota_exceeded", response=refusal) from exc
        return refusal
    except QuotaUnavailable as exc:
        metrics.refused(
            str(surface),
            metrics.provider_label(resolved.provider.name, byok=model.is_private),
            metrics.model_label(model.api_name, byok=model.is_private),
            "quota_unavailable",
        )
        raise ServiceUnavailableError(
            "Quota state is temporarily unavailable, so the request was refused "
            "rather than served unmetered."
        ) from exc
    return reservation


async def begin(
    *,
    # `fx` and `session_factory` rather than the `Request` these used to be read
    # from. Nothing else in this function ever touched the request, and taking
    # them explicitly is what lets knowledge-base ingestion — which has no
    # request, because extraction and embedding belong in a background task
    # rather than a request path (ADR 0019) — reserve and record through *this*
    # pipeline instead of a second copy of it. A second copy of money code is
    # the one duplication this project cannot afford.
    fx: FXService,
    session_factory: async_sessionmaker[AsyncSession],
    session: AsyncSession,
    principal: Principal,
    settings: Settings,
    quota: QuotaEngine,
    estimator: TokenEstimator,
    resolved: ResolvedModel,
    surface: ApiSurface,
    request_id: str,
    worst_case: TokenCounts,
    # The most searches this request may run against a backend of our own
    # (docs/web-search-plan.md, phase 2). A separate argument rather than a
    # field on `worst_case`, because `TokenCounts` is what `compute_cost`
    # multiplies by the model's per-token rates; a search is priced per request
    # from the backend's `SearchPrice` (see `search_backend` below).
    worst_case_own_searches: int = 0,
    # The backend those searches go to, so the reservation can include what
    # they cost. Without it the searches are counted and not priced here, as
    # before; with it the cost metric sees the search price like any other cost.
    search_backend: str | None = None,
    #: The ledger tier the search is priced at (a backend that serves several
    #: engines under one key prices each as a tier: Eden AI). None is the
    #: backend's own price.
    search_tier: str | None = None,
    outcome: RedactionOutcome | None = None,
    streamed: bool = False,
    tag: str | None = None,
    #: Reserve a typical completion instead of ``max_tokens`` (chat-shaped
    #: surfaces, where ``max_tokens`` is a ceiling and not a prediction).
    realistic_completion: bool = False,
) -> Metered | JSONResponse:
    """Reserve the worst case, then open the usage row. In that order.

    Reserving first means a caller over budget is refused before any money is
    spent. Opening the row second — but still before the upstream call — means
    a client that vanishes mid-generation still leaves a record of what it
    used.

    Returns the 429 response body instead of raising it, because a quota
    refusal is a normal answer with a ``retry-after`` header on it, not an
    exception.
    """
    # The **target** (ADR 0101): admission and the reservation are priced by
    # what serves the request, and rules that name the target apply, exactly as
    # if the target had been called.
    model = resolved.model
    # BYOK: deployment, group and unfiltered quotas never apply (the caller's
    # own key pays, so a group cap of zero must not stop it). Only self-imposed
    # rules the caller explicitly attached to their own provider or model are
    # evaluated; when none match, return an empty reservation and skip the
    # pre-flight cost estimate and counter store entirely.
    reservation: Reservation | JSONResponse
    if model.is_private:
        byok_rules: list[LimitRule] = []
        if quota.enabled:
            byok_subject = QuotaSubject(
                user_id=principal.user.id,
                group_id=None,
                api_key_id=principal.api_key.id if principal.api_key is not None else None,
            )
            byok_target = QuotaTarget(provider_id=model.provider_id, model_id=model.id)
            byok_rules = [
                rule
                for rule in await quota.load_rules(session, byok_subject, byok=True)
                if rule.is_byok and rule_matches_target(rule, byok_target)
            ]
        if byok_rules:
            reservation = await _admit(
                fx=fx,
                session=session,
                principal=principal,
                settings=settings,
                quota=quota,
                resolved=resolved,
                worst_case=worst_case,
                worst_case_own_searches=worst_case_own_searches,
                search_backend=search_backend,
                search_tier=search_tier,
                surface=surface,
                realistic_completion=realistic_completion,
                preloaded_rules=byok_rules,
            )
            if isinstance(reservation, JSONResponse):
                return reservation
        else:
            reservation = Reservation(created_at=utcnow().timestamp())
    else:
        reservation = await _admit(
            fx=fx,
            session=session,
            principal=principal,
            settings=settings,
            quota=quota,
            resolved=resolved,
            worst_case=worst_case,
            worst_case_own_searches=worst_case_own_searches,
            search_backend=search_backend,
            search_tier=search_tier,
            surface=surface,
            realistic_completion=realistic_completion,
        )
        if isinstance(reservation, JSONResponse):
            return reservation

    accounting = RequestAccounting(
        context=RequestContext(
            request_id=request_id,
            model_name=model.api_name,
            # The alias, when the caller named one. Null for a direct call,
            # which is every request that existed before ADR 0101.
            requested_model=resolved.requested_name if resolved.via_alias else None,
            route_attempt=resolved.attempt if resolved.routed else None,
            currency=settings.billing_currency,
            streamed=streamed,
            user_id=principal.user.id,
            # No billing group on a BYOK row: the group is not paying,
            # `x-bill-to` has no meaning, and a row with no group cannot be
            # picked up by a per-group total even by a query that forgot the
            # `byok` filter.
            group_id=None if model.is_private else principal.require_billing_group().id,
            api_key_id=principal.api_key.id if principal.api_key else None,
            model_id=model.id,
            provider_id=model.provider_id,
            estimated_prompt_tokens=worst_case.prompt,
            characters=worst_case.characters,
            reserved=reservation.estimate if reservation.deltas else None,
            redaction_engine=outcome.engine if outcome else None,
            redacted_entity_count=outcome.entity_count if outcome else 0,
            redaction_scope=outcome.scope if outcome else None,
            redaction_rule_id=outcome.rule_id if outcome else None,
            redaction_detail=outcome.detail if outcome else None,
            surface=surface,
            plugin=resolved.provider.plugin,
            billing_mode=resolved.provider.billing_mode.value,
            byok=model.is_private,
            tag=tag,
            provider_name=resolved.provider.name,
        ),
        session_factory=session_factory,
        settings=settings,
        fx=fx,
        estimator=estimator,
        model=model,
    )
    # The recorder writes on a session of its own, and the upstream call comes
    # next: this request must hold no connection through either.
    await release_connection(session)
    await accounting.begin()
    return Metered(
        accounting=accounting,
        reservation=reservation,
        quota=quota,
        may_fall_back=not resolved.last,
        provider_name=resolved.provider.name,
        thinking_field=resolved.thinking_field,
        first_byte_limit=(resolved.policy.breaker_first_byte_seconds if resolved.routed else None),
        error_mode=resolved.policy.error_mode if resolved.routed else route_policy.STANDARD,
    )


async def plan_privacy(
    request: Request,
    *,
    kind: str,
    principal: Principal,
    model: ModelDef,
    surface: ApiSurface,
    texts: Sequence[str] = (),
    requested_name: str | None = None,
) -> tuple[Facts, Combined]:
    """Run every pipeline of *kind* that covers this request, and combine them.

    Judged on this request alone (ADR 0113): who is asking, where it goes, and,
    only if some pipeline asks, what the text is, each input separately and in
    full. Zero queries: the pipelines arrived on the poll. A worker that has
    never loaded them refuses (503) rather than run without them.
    """
    privacy = state_of(request)
    privacy.ensure_loaded()
    # Chat, embeddings and rerank are one kind, content; the model's own type is a fact.
    facts_kind = "extract" if kind == "extract" else "content"
    facts = attribution.base_facts(
        kind,
        principal,
        model,
        requested_name=requested_name,
        texts=tuple(texts) if privacy.uses_verdicts(facts_kind) else (),
        judge=judge_of(request, principal),
    )
    try:
        return facts, await plan(privacy.evaluator, privacy.pipelines_of(facts_kind), facts)
    except ServiceUnavailableError as exc:
        if exc.code == "privacy_undecidable":
            metrics.privacy_action(facts_kind, "undecidable")
            metrics.refused(
                str(surface),
                metrics.provider_of(model),
                metrics.model_label(model.api_name, byok=model.is_private),
                "privacy_undecidable",
            )
        raise


def judge_of(request: Request, principal: Principal) -> ContentJudge:
    """What counts a policy's items and asks classifiers for this request (no queries)."""
    settings: Settings = request.app.state.settings
    return state_of(request).judge(
        user_id=str(principal.user.id),
        redactor=getattr(request.app.state, "redactor", None),
        default_threshold=settings.redaction.score_threshold,
    )


def effective_policy_of(request: Request, combined: Combined) -> EffectivePolicy | None:
    """The folded redaction policy this request's pipelines chose.

    Zero queries, and that is the design rather than an optimisation: the
    policies and the pipelines arrive on the poll (ADR 0038, ADR 0113). None when
    no resolver is mounted, which is what a test harness that builds the app
    without one does; the redactor then uses its own deployment policy.
    """
    resolver: RedactionResolver | None = getattr(request.app.state, "redaction", None)
    if resolver is None:
        return None
    effective: EffectivePolicy = state_of(request).effective_policy(
        combined.hiding_hits(), resolver.policy, combined.scope_hiding_hits()
    )
    return effective


def policy_names_of(request: Request, combined: Combined) -> list[str]:
    """Names of the policies applied, for the attribution."""
    privacy = state_of(request)
    return [n for pid in combined.policy_ids() if (n := privacy.policy_name(pid))]


def _routing_for(
    request: Request,
    facts: Facts,
    combined: Combined,
    *,
    outcome: str = "default",
    reason: str | None = None,
) -> dict[str, Any]:
    return attribution.build(
        facts,
        combined=combined,
        outcome=outcome,
        policies=policy_names_of(request, combined),
        reason=reason,
    )


async def redact_or_block(
    request: Request,
    messages: list[dict[str, Any]],
    *,
    redactor: Redactor,
    session: AsyncSession,
    principal: Principal,
    model: ModelDef,
    settings: Settings,
    surface: ApiSurface,
    request_id: str,
    kind: str = "chat",
    requested_name: str | None = None,
    tools: Any = None,
) -> RedactionOutcome:
    """Run the privacy pipelines, then redact under what they chose; refuse and record on a block.

    One function rather than two lines in each of the routes, because the
    recording is the part that is easy to forget: a blocked request never
    reaches ``begin``, so without this it would leave **no trace at all** — and
    "this deployment refused 400 prompts last month" is a number a
    data-protection review asks for (ADR 0038).

    The pipelines come first (ADR 0113): every one in scope runs, the highest
    level on the ladder wins (a refusal is a 403 naming the rule that set it),
    and the policies they chose fold into the one policy the redactor applies.
    The row is written before the error propagates, on the request's own
    session, and it is not a billing row: zero tokens, zero cost,
    ``status=blocked``. What it carries is who, when, which model, and which
    rule decided.

    *tools* are the request's tool definitions. They are not screened: they say
    which fields of a tool call take a number (:mod:`gateway.redaction.numbers`).
    """
    # Classifiers and the redaction service are both a wait on somebody else.
    await release_connection(session)
    facts, combined = await plan_privacy(
        request,
        kind=kind,
        principal=principal,
        model=model,
        surface=surface,
        texts=screened_texts(messages),
        requested_name=requested_name,
    )
    if combined.refused:
        assert combined.winner is not None
        await refuse_by_rule(
            request,
            session,
            principal=principal,
            model=model,
            surface=surface,
            settings=settings,
            request_id=request_id,
            routing=_routing_for(request, facts, combined, outcome="refused"),
            rule_name=combined.winner.rule.name,
            pipeline_name=combined.winner.pipeline.name,
            why="this request is not allowed.",
        )
    policy = effective_policy_of(request, combined)
    routing = _routing_for(
        request,
        facts,
        combined,
        outcome="rule"
        if combined.winner is not None or policy_names_of(request, combined)
        else "default",
    )
    started = time.perf_counter()
    try:
        outcome = await redactor.redact_request(messages, policy=policy)
    except ContentBlockedError as exc:
        metrics.privacy_action("content", "blocked")
        _count_blocked(surface, model)
        detail = build_detail(exc.findings or {}, policy, blocked=True)
        detail = attribution.with_routing(detail, {**routing, "outcome": "blocked"})
        if wants_redaction_summary(request):
            # The 403 carries the summary too, so a caller that asked for one
            # learns what refused it. Types and counts and the deciding rule;
            # never a value, which `blocked` requests do not even collect.
            exc.extra_payload = {
                REDACTION_SUMMARY_FIELD: build_summary(
                    request_id=request_id, detail=detail, blocked=True
                )
            }
        await record_blocked(
            session,
            principal=principal,
            model=model,
            surface=surface,
            settings=settings,
            request_id=request_id,
            code=exc.code,
            message=str(exc),
            detail=detail,
            redaction_engine=getattr(redactor, "name", None),
            policy=policy,
        )
        raise
    except RedactionUnavailableError as exc:
        metrics.privacy_action("content", "undecidable")
        _count_blocked(surface, model)
        # Refused because screening could not run: leave a row whose code says why
        # (timeout vs unreachable), so the request list is not a bare status.
        await record_blocked(
            session,
            principal=principal,
            model=model,
            surface=surface,
            settings=settings,
            request_id=request_id,
            code=exc.code,
            message=exc.message,
            detail=attribution.with_routing(None, {**routing, "outcome": "refused"}),
            redaction_engine=getattr(redactor, "name", None),
            policy=policy,
        )
        raise
    metrics.redaction_seconds(time.perf_counter() - started)
    if outcome.entity_count:
        metrics.privacy_action("content", "redacted")
    outcome.routing = routing
    if outcome.placeholder_map:
        outcome.numbers.declare(tools)
    if outcome.detail is not None or privacy_configured(request):
        outcome.detail = attribution.with_routing(outcome.detail, routing)
    return outcome


def _count_blocked(surface: ApiSurface, model: ModelDef) -> None:
    """A request the ledger records as ``blocked`` never reaches ``finalise``."""
    metrics.refused(
        str(surface),
        metrics.provider_of(model),
        metrics.model_label(model.api_name, byok=model.is_private),
        "blocked",
    )


async def refuse_by_rule(
    request: Request,
    session: AsyncSession,
    *,
    principal: Principal,
    model: ModelDef,
    surface: ApiSurface,
    settings: Settings,
    request_id: str,
    routing: dict[str, Any],
    rule_name: str,
    why: str,
    pipeline_name: str | None = None,
) -> NoReturn:
    """Refuse the request under a rule: a 403 naming the rule, and a row.

    The message carries the rule's name (and its pipeline's) and a plain reason,
    never the content or the file's name. The row is the same ``blocked`` row a
    redaction block leaves.
    """
    where = f" (pipeline '{pipeline_name}')" if pipeline_name else ""
    message = f"Refused by the privacy rule '{rule_name}'{where}: {why}"
    detail = attribution.with_routing(None, {**routing, "outcome": "refused", "reason": why})
    detail["blocked"] = True
    kind = "extract" if surface is ApiSurface.OCR else "content"
    metrics.privacy_action(kind, "blocked")
    metrics.refused(
        str(surface),
        metrics.provider_of(model),
        metrics.model_label(model.api_name, byok=model.is_private),
        "privacy_refused",
    )
    error = RoutingRefusedError(message)
    if wants_redaction_summary(request):
        error.extra_payload = {
            REDACTION_SUMMARY_FIELD: build_summary(
                request_id=request_id, detail=detail, blocked=True
            )
        }
    await record_blocked(
        session,
        principal=principal,
        model=model,
        surface=surface,
        settings=settings,
        request_id=request_id,
        code=error.code,
        message=message,
        detail=detail,
    )
    raise error


def privacy_configured(request: Request) -> bool:
    """Whether any pipeline is on: the condition for logging every request."""
    return state_of(request).configured


async def record_blocked(
    session: AsyncSession,
    *,
    principal: Principal,
    model: ModelDef,
    surface: ApiSurface,
    settings: Settings,
    request_id: str,
    code: str | None,
    message: str,
    detail: dict[str, Any] | None,
    redaction_engine: str | None = None,
    policy: EffectivePolicy | None = None,
) -> None:
    """Write the ``blocked`` row for a request refused before any provider saw it.

    Zero tokens, zero cost: who, when, which model and which rule decided. Shared
    by the redaction block and the routing refusal, so both leave the same trace.
    """
    session.add(
        UsageRecord(
            request_id=request_id,
            status=UsageStatus.BLOCKED,
            user_id=principal.user.id,
            group_id=None if model.is_private else principal.require_billing_group().id,
            api_key_id=principal.api_key.id if principal.api_key else None,
            model_id=model.id,
            provider_id=model.provider_id,
            model_name=model.api_name,
            byok=model.is_private,
            streamed=False,
            api_surface=surface,
            currency=settings.billing_currency,
            usage_source=UsageSource.UNAVAILABLE,
            cost=Decimal(0),
            redaction_engine=redaction_engine,
            redaction_scope=policy.scope if policy else None,
            redaction_rule_id=policy.rule_id if policy else None,
            redaction_detail=detail,
            error_code=code,
            # Safe by construction: neither refusal ever quotes the content.
            error_message=message,
        )
    )
    await session.commit()


#: Opt-in headers for the per-response redaction summary (ADR 0112), and the
#: body field it arrives in. Without the first, a response is byte for byte what
#: it was before: an OpenAI client never sees a field it did not ask for.
REDACTION_SUMMARY_HEADER = "x-pystino-redaction-summary"
REDACTION_VALUES_HEADER = "x-pystino-redaction-values"
REDACTION_SUMMARY_FIELD = "pystino_redaction"


def _header_on(request: Request, name: str) -> bool:
    return request.headers.get(name, "").strip().lower() in ("1", "true")


def wants_redaction_summary(request: Request) -> bool:
    return _header_on(request, REDACTION_SUMMARY_HEADER)


def _is_interactive_sign_in(principal: Principal) -> bool:
    """Whether the caller is the user's own sign-in, not a key somebody holds.

    True for an external IdP access token (no key row) and for the house IdP's
    session token, which is a key row minted at login (``minted_by`` set, ADR
    0046). False for every standing key, which a person created
    (``minted_by`` null): it may sit in a script whose output is logged.
    """
    return principal.api_key is None or principal.api_key.minted_by is not None


def redaction_summary_for(
    request: Request, *, principal: Principal, outcome: RedactionOutcome, request_id: str
) -> dict[str, Any] | None:
    """The ``pystino_redaction`` object for this response, or None to send nothing.

    None unless the caller opted in **and** redaction was in force for the
    request: absence is how a caller learns "no redaction configured". The
    originals (``values``) need a second header and a user token: an API key may
    belong to a script whose output is logged, and the values are the one thing
    here that must not end up in a log. They are put in this response only.
    """
    if not wants_redaction_summary(request):
        return None
    if not outcome.in_force and not (outcome.routing is not None and privacy_configured(request)):
        return None
    values: list[dict[str, str]] | None = None
    if _header_on(request, REDACTION_VALUES_HEADER) and _is_interactive_sign_in(principal):
        values = list(outcome.values)
    return build_summary(
        request_id=request_id,
        detail=outcome.detail,
        blocked=False,
        values=values,
        routing=outcome.routing,
    )


#: The header a caller labels a request with, and the longest label kept.
TAG_HEADER = "x-pystino-tag"
MAX_TAG_LENGTH = 128


def clean_tag(raw: str | None) -> str | None:
    """A caller's label, or None when it is absent or not a plain label.

    Printable ASCII only, trimmed. A label that is too long or carries anything
    else is dropped rather than truncated or rejected: a label is bookkeeping
    for the caller, and a request must never fail because of one.
    """
    if raw is None:
        return None
    tag = raw.strip()
    if not tag or len(tag) > MAX_TAG_LENGTH or not all(" " <= c <= "~" for c in tag):
        return None
    return tag


def tag_for(request: Request) -> str | None:
    return clean_tag(request.headers.get(TAG_HEADER))


#: The usage row's ``request_id`` column is ``String(64)``.
MAX_REQUEST_ID_LENGTH = 64


def request_id_for(request: Request, settings: Settings) -> str:
    """The caller's id when it is usable, else a fresh one.

    An id the column cannot hold, or one with control characters, is replaced
    rather than refused: a caller's tracing header must never turn into a 500
    before the upstream call (audit 2026-11, L8), and the id is forwarded.

    Idempotent per request: the first call decides and leaves the id on
    ``request.state``; later calls return it. Without that, a route that asks
    twice (the vendor passthrough search asks for the ledger row and again for
    the upstream header) would get two different fresh ids whenever the caller
    sent none, and the header, the log and the upstream would name an id the
    ledger never stored.
    """
    decided = getattr(request.state, LEDGER_ID_STATE_KEY, None)
    if decided:
        return str(decided)
    supplied = request.headers.get(settings.request_id_header)
    if (
        supplied
        and len(supplied) <= MAX_REQUEST_ID_LENGTH
        and all(" " <= c <= "~" for c in supplied)
    ):
        request_id = supplied
    else:
        request_id = uuid.uuid4().hex
    # For `request_id.RequestIdMiddleware`, which returns it as a response header
    # and logs it beside the caller's own id.
    setattr(request.state, LEDGER_ID_STATE_KEY, request_id)
    return request_id


def error_text(payload: Any) -> str | None:
    """A provider's error message, if it put one where we can find it."""
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or "")[:500] or None
    return str(error or "")[:500] or None
