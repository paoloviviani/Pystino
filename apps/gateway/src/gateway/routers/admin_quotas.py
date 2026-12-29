"""Admin: limit rules, quota health and usage."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from fastapi import APIRouter, status
from sqlalchemy import (
    delete,
    select,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased, selectinload

from gateway.admin_audit import (
    limit_view,
    record_audit,
)
from gateway.deps import (
    AdminUserDep,
    QuotaDep,
    SessionDep,
)
from gateway.errors import (
    BadRequestError,
    ServiceUnavailableError,
)
from gateway.identity_events import record_event
from gateway.models import (
    ApiKey,
    Group,
    IdentityEventAction,
    IdentityEventActor,
    LimitAppliesTo,
    LimitMetric,
    LimitRule,
    LimitScope,
    Membership,
    ModelDef,
    ModelKind,
    Provider,
    ProviderKind,
    QuotaReset,
    User,
)
from gateway.oidc import PENDING_USER_ISSUER
from gateway.pagination import Page, PageDep, count_of
from gateway.periods import PeriodKind
from gateway.quota import QuotaUnavailable
from gateway.quota.engine import Measurement, is_per_user
from gateway.quota_usage import override_replacing, user_quota_entries
from gateway.routers.admin_common import (
    ConflictError,
    NotFoundError,
    UnprocessableError,
    _matches,
)
from gateway.schemas import (
    LimitRuleCreateRequest,
    LimitRuleResetRequest,
    LimitRuleResponse,
    LimitRuleUpdateRequest,
    QuotaHealthResponse,
    QuotaReconcileEntry,
    QuotaReconcileResponse,
    QuotaResetResponse,
    QuotaWindowHealth,
    UserQuotaSummary,
    UserQuotaUsage,
)

router = APIRouter(prefix="/api/admin", tags=["administration"])

# -- limit rules ------------------------------------------------------------


def _limit_response(rule: LimitRule, measured: Measurement | None = None) -> LimitRuleResponse:
    return LimitRuleResponse(
        id=rule.id,
        name=rule.name,
        scope=rule.scope.value,
        scope_id=rule.scope_id,
        metric=rule.metric.value,
        window_seconds=rule.window_seconds,
        period=rule.period.value if rule.period else None,
        window_label=rule.window_label,
        limit_value=rule.limit_value,
        applies_to=rule.applies_to.value,
        overrides_each_user=rule.overrides_each_user,
        self_imposed=rule.self_imposed,
        provider_id=rule.shown_provider.id if rule.shown_provider else None,
        provider_name=rule.shown_provider.name if rule.shown_provider else None,
        model_id=rule.model_id,
        model_name=rule.model.api_name if rule.model else None,
        is_active=rule.is_active,
        current_value=measured.value if measured is not None else None,
        reserved=measured.reserved if measured is not None else None,
        # Requires `resets` to be loaded; every caller here does so explicitly,
        # because touching an unloaded relationship from async code raises
        # MissingGreenlet rather than quietly emitting a query.
        # Whole-rule resets only: a per-user reset moves one user's counter, so
        # it is not "when this rule was last reset" for anyone else reading it.
        last_reset_at=max(
            (reset.effective_at for reset in rule.resets if reset.user_id is None), default=None
        ),
    )


async def _load_rules(session: SessionDep) -> Sequence[LimitRule]:
    return (
        (
            await session.execute(
                select(LimitRule)
                .options(selectinload(LimitRule.resets))
                .order_by(LimitRule.scope, LimitRule.metric)
            )
        )
        .scalars()
        .all()
    )


@router.get("/limits", response_model=Page[LimitRuleResponse])
async def list_limits(
    admin: AdminUserDep, session: SessionDep, quota: QuotaDep, page: PageDep
) -> Page[LimitRuleResponse]:
    """Every rule, with how much of it is used right now.

    ``current_value`` comes from the live counters, so it already accounts for any
    reset. It is absent — not zero — when the counter store cannot be reached.

    Paginated after the counters are read, not before: the same rules are
    already loaded whole to evaluate a request, so reading a page of them from
    the database would save nothing the request path does not pay anyway.
    """
    rules = await _load_rules(session)
    measured = await quota.measure(rules)
    return page.slice([_limit_response(rule, measured.get(rule.id)) for rule in rules])


@router.get("/quota/health", response_model=QuotaHealthResponse)
async def quota_health(
    admin: AdminUserDep, session: SessionDep, quota: QuotaDep
) -> QuotaHealthResponse:
    """Each rule's current window, as the counter and as the ledger see it.

    Read-only. The difference is the thing to look at: the ledger is the
    truth and the counter a cache of it, so a non-zero difference is drift,
    and ``POST /quota/reconcile`` is the repair. Carries no secrets: no key
    names, no connection details, only figures and the ids the limits page
    already lists.
    """
    try:
        health = await quota.health(session)
    except QuotaUnavailable as exc:
        raise ServiceUnavailableError(str(exc)) from exc
    return QuotaHealthResponse(
        windows=[
            QuotaWindowHealth(
                rule_id=w.rule.id,
                rule_name=w.rule.name,
                scope=w.rule.scope.value,
                scope_id=w.rule.scope_id,
                metric=w.rule.metric.value,
                window_label=w.rule.window_label,
                is_active=w.rule.is_active,
                member_id=w.member_id,
                window_id=w.window_id,
                counter_value=w.counter,
                ledger_total=w.ledger,
                reserved=w.reserved,
                difference=w.difference,
                counter_ttl_seconds=w.counter_ttl_seconds,
                stale_in_progress=w.stale_in_progress,
            )
            for w in health.windows
        ],
        rebuild_lock_present=health.lock_present,
        rebuild_lock_ttl_seconds=health.lock_ttl_seconds,
    )


@router.post("/quota/reconcile", response_model=QuotaReconcileResponse)
async def quota_reconcile(
    admin: AdminUserDep, session: SessionDep, quota: QuotaDep
) -> QuotaReconcileResponse:
    """Recompute every active rule's current window from the ledger.

    Replaces the counters, never adds to them, so it is idempotent and safe on
    a live system. What it can lose, and why that is acceptable, is written on
    ``QuotaEngine.reconcile``. Audited as ``quota.reconcile``.
    """
    try:
        done = await quota.reconcile(session)
    except QuotaUnavailable as exc:
        raise ServiceUnavailableError(str(exc)) from exc
    corrected = sum(1 for entry in done if entry.before != entry.after)
    await record_event(
        session,
        actor_type=IdentityEventActor.USER,
        actor_user_id=admin.id,
        actor_label=admin.email or "",
        action=IdentityEventAction.QUOTA_RECONCILE,
        detail={"windows": len(done), "corrected": corrected},
    )
    await session.commit()
    return QuotaReconcileResponse(
        reconciled=[
            QuotaReconcileEntry(
                rule_id=entry.rule.id,
                rule_name=entry.rule.name,
                window_id=entry.window_id,
                before=entry.before,
                after=entry.after,
                member_id=entry.member_id,
            )
            for entry in done
        ],
        corrected=corrected,
    )


async def _check_limit_filter(
    session: SessionDep,
    provider_id: uuid.UUID | None,
    model_id: uuid.UUID | None,
    metric: LimitMetric,
    *,
    owner_id: uuid.UUID | None = None,
) -> uuid.UUID | None:
    """Validate a rule's filter; return the provider id to store.

    A rule naming a model stores the model alone (``None`` here): the model
    decides, so a model repointed to another provider keeps its rule.

    The filter must name something a quota can count.

    Deployment providers and models are always allowed (for non-search targets).
    Private (BYOK) providers and models are allowed only for self-imposed rules
    created by their own owner (``owner_id`` set to that owner); an
    administrator's rule (``owner_id is None``) refuses them because deployment
    quotas never count usage on a member's own key. An alias is no model that
    serves (billing follows its target), so a rule on one is refused with the
    advice to name the target.

    Search is refused: a built-in web search's count and its cost are recorded on
    the *language model's* row and reserved against that model's target, so a
    filter on a search backend would see only standalone ``/v1/search`` calls
    while a filter on the model's provider includes the search surcharge. A
    ``own_search_requests`` limit has no per-provider meaning for the same reason.
    """
    if (provider_id is not None or model_id is not None) and (
        metric is LimitMetric.OWN_SEARCH_REQUESTS
    ):
        raise UnprocessableError(
            "A search-count limit cannot be limited to a provider or model: a built-in "
            "search is counted on the language model's request, not on the search "
            "backend. Use a limit without a provider or model."
        )
    if provider_id is not None:
        provider = (
            await session.execute(select(Provider).where(Provider.id == provider_id))
        ).scalar_one_or_none()
        if provider is None:
            raise NotFoundError(f"No provider with id {provider_id}.")
        if provider.owner_id is not None:
            if owner_id is None:
                raise BadRequestError(
                    "A quota cannot name a member's own provider: usage on a member's own "
                    "key is in no quota."
                )
            if provider.owner_id != owner_id:
                raise NotFoundError(f"No provider with id {provider_id}.")
        if provider.kind == ProviderKind.SEARCH:
            raise UnprocessableError(
                "A quota cannot name a search backend: a built-in search's cost is "
                "recorded on the language model's request. Limit the model's provider "
                "(its searches are included) or use a search-count limit with no filter."
            )
    if model_id is not None:
        model = (
            await session.execute(select(ModelDef).where(ModelDef.id == model_id))
        ).scalar_one_or_none()
        if model is None:
            raise NotFoundError(f"No model with id {model_id}.")
        if model.is_alias:
            raise BadRequestError(
                "A quota cannot name a model alias: usage is counted against the model "
                "that serves the request. Name the target model instead."
            )
        if model.is_private:
            if owner_id is None:
                raise BadRequestError(
                    "A quota cannot name a member's own model: usage on a member's own key "
                    "is in no quota."
                )
            if model.owner_id != owner_id:
                raise NotFoundError(f"No model with id {model_id}.")
        if model.kind == ModelKind.SEARCH:
            raise UnprocessableError(
                "A quota cannot name a search tier: a built-in search's cost is recorded "
                "on the language model's request. Limit the model's provider instead."
            )
        if provider_id is not None and model.provider_id != provider_id:
            raise BadRequestError("That model does not belong to that provider.")
        # The model alone decides (see LimitRule.provider_id).
        return None
    return provider_id


@router.post("/limits", response_model=LimitRuleResponse, status_code=status.HTTP_201_CREATED)
async def create_limit(
    payload: LimitRuleCreateRequest, admin: AdminUserDep, session: SessionDep, quota: QuotaDep
) -> LimitRuleResponse:
    """Add a quota rule.

    All matching rules must pass, so adding one can only ever tighten the budget —
    there is no priority, because "most specific wins" surprises people when a user
    rule silently raises a group ceiling. The one explicit exception is a user rule
    created with ``overrides_each_user``: for that person it replaces the global
    each-user rule of the same metric and window (see ``QuotaEngine.drop_overridden``).
    """
    scope = LimitScope(payload.scope)
    if scope is LimitScope.GLOBAL and payload.scope_id is not None:
        raise BadRequestError("A global rule must not carry a scope_id.")
    if scope is not LimitScope.GLOBAL and payload.scope_id is None:
        raise BadRequestError(f"A {scope.value} rule needs a scope_id.")
    if payload.applies_to == "each_member" and scope is not LimitScope.GROUP:
        raise BadRequestError("Only a group rule can apply per member.")
    if payload.applies_to == "each_user" and scope is not LimitScope.GLOBAL:
        raise BadRequestError(
            "Only a global rule can apply to each user. For one person, use a user rule."
        )
    if payload.overrides_each_user and scope is not LimitScope.USER:
        raise BadRequestError(
            "Only a user rule can override the each-user ceiling, for that one person."
        )

    # Fail now with a readable message rather than later with a rule that silently
    # matches nothing.
    if scope is LimitScope.GROUP:
        exists = (
            await session.execute(select(Group.id).where(Group.id == payload.scope_id))
        ).scalar_one_or_none()
        if exists is None:
            raise NotFoundError(f"No group with id {payload.scope_id}.")
    elif scope is LimitScope.USER:
        exists = (
            await session.execute(select(User.id).where(User.id == payload.scope_id))
        ).scalar_one_or_none()
        if exists is None:
            raise NotFoundError(f"No user with id {payload.scope_id}.")
    elif scope is LimitScope.API_KEY:
        exists = (
            await session.execute(select(ApiKey.id).where(ApiKey.id == payload.scope_id))
        ).scalar_one_or_none()
        if exists is None:
            raise NotFoundError(f"No API key with id {payload.scope_id}.")

    stored_provider_id = await _check_limit_filter(
        session, payload.provider_id, payload.model_id, LimitMetric(payload.metric)
    )

    rule = LimitRule(
        id=uuid.uuid4(),
        name=payload.name,
        provider_id=stored_provider_id,
        model_id=payload.model_id,
        scope=scope,
        scope_id=payload.scope_id,
        metric=LimitMetric(payload.metric),
        window_seconds=payload.window_seconds,
        period=PeriodKind(payload.period) if payload.period else None,
        limit_value=payload.limit_value,
        is_active=payload.is_active,
        applies_to=LimitAppliesTo(payload.applies_to),
        overrides_each_user=payload.overrides_each_user,
    )
    session.add(rule)
    record_audit(
        session, admin, "limit.create", "limit", rule.id, rule.name, after=limit_view(rule)
    )
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError(
            "A rule already exists for that scope, provider, model, metric, window and "
            "applies-to. "
            "Update it instead of adding a second one."
        ) from exc
    # Reloaded, not refreshed: the provider and model the response names are joined
    # in by the query, and a new row has never been read through it.
    rule = await _load_rule(session, rule.id)
    # Start the counter from the spend already in the ledger for this window. A
    # monthly rule created on the 20th otherwise begins at zero and the cap is
    # wrong for the rest of the month.
    await quota.seed_rule(session, rule)
    measured = await quota.measure([rule])
    return _limit_response(rule, measured.get(rule.id))


async def _load_rule(session: SessionDep, rule_id: uuid.UUID) -> LimitRule:
    rule = (
        await session.execute(
            select(LimitRule).where(LimitRule.id == rule_id).options(selectinload(LimitRule.resets))
        )
    ).scalar_one_or_none()
    if rule is None:
        raise NotFoundError(f"No limit rule with id {rule_id}.")
    return rule


@router.patch("/limits/{rule_id}", response_model=LimitRuleResponse)
async def update_limit(
    rule_id: uuid.UUID,
    payload: LimitRuleUpdateRequest,
    admin: AdminUserDep,
    session: SessionDep,
    quota: QuotaDep,
) -> LimitRuleResponse:
    """Change a rule's name, limit or active flag.

    Not its window or scope: those decide the counter key, so changing one would
    abandon the consumption recorded so far and read as a quota that reset itself.
    """
    rule = await _load_rule(session, rule_id)
    was_active = rule.is_active
    audit_before = limit_view(rule)
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(rule, field, value)
    record_audit(
        session,
        admin,
        "limit.update",
        "limit",
        rule.id,
        rule.name,
        before=audit_before,
        after=limit_view(rule),
    )
    await session.commit()
    await session.refresh(rule, attribute_names=["resets"])
    if rule.is_active and not was_active:
        # An inactive rule's counter is not maintained (only metrics an active
        # rule watches get written), so re-activating one would read whatever
        # was left. Replace it from the ledger; seeding is a replace, so this
        # cannot double anything.
        await quota.seed_rule(session, rule)
    measured = await quota.measure([rule])
    return _limit_response(rule, measured.get(rule.id))


@router.post("/limits/{rule_id}/reset", response_model=QuotaResetResponse)
async def reset_limit(
    rule_id: uuid.UUID,
    payload: LimitRuleResetRequest,
    admin: AdminUserDep,
    session: SessionDep,
) -> QuotaResetResponse:
    """Set a rule's consumption back to zero, effective immediately.

    The feature Cortecs budgets do not have, and the one an administrator actually
    needs mid-project: a group hits its monthly cap on the 20th, the spend is
    legitimate, and the alternative is either raising the limit permanently or
    telling them to wait eleven days.

    Two things this deliberately is not:

    * **Not a change to the bill.** Only what the quota counts moves; the usage
      records behind every report are untouched, so the monthly total is exactly
      what it was a second ago. Enforcement and accounting stay separate.
    * **Not schedulable.** Resets take effect now. A future-dated reset is a
      scheduler, with a scheduler's failure modes, and can be driven from outside
      by calling this endpoint if it is ever wanted.

    The reason is optional; when given it is kept, since the audit trail is the point.
    """
    rule = await _load_rule(session, rule_id)
    subject: User | None = None
    if payload.user_id is not None:
        # A per-user reset zeroes one person's counter of a rule that keeps one
        # per person. On a shared rule there is no such counter, and answering
        # "done" would reset nothing (or, worse, everyone).
        if not is_per_user(rule):
            raise UnprocessableError(
                "A reset for one user applies only to a per-user rule: a group rule "
                "applied to each member, or a global rule applied to each user. "
                "Reset the whole rule instead."
            )
        subject = await session.get(User, payload.user_id)
        if subject is None:
            raise NotFoundError(f"No user with id {payload.user_id}.")
        if rule.scope is LimitScope.GROUP:
            member = await session.scalar(
                select(Membership.user_id).where(
                    Membership.group_id == rule.scope_id, Membership.user_id == subject.id
                )
            )
            if member is None:
                raise NotFoundError(f"User {payload.user_id} is not a member of this rule's group.")
        replacing = await override_replacing(session, rule, subject.id)
        if replacing is not None:
            raise UnprocessableError(
                f"This user is held to their own rule {replacing.name!r} instead of this one, "
                "so resetting this rule for them would change nothing."
            )
    reset = QuotaReset(
        rule_id=rule.id,
        created_by=admin.id,
        reason=payload.reason.strip(),
        user_id=subject.id if subject else None,
    )
    session.add(reset)
    # The audit row records the reset itself; the quota_resets row alone says who,
    # but an erased user takes their per-user resets with them (ON DELETE CASCADE),
    # and the trail must outlive that.
    record_audit(
        session,
        admin,
        "limit.reset",
        "limit",
        rule.id,
        rule.name,
        after={
            "reset": "user" if subject else "rule",
            "user": subject.email or str(subject.id) if subject else None,
            "reason": reset.reason,
        },
    )
    await session.commit()
    await session.refresh(reset)
    return QuotaResetResponse(
        id=reset.id,
        rule_id=reset.rule_id,
        effective_at=reset.effective_at,
        reason=reset.reason,
        created_by=reset.created_by,
        created_by_email=admin.email,
        user_id=reset.user_id,
        user_email=subject.email if subject else None,
    )


@router.get("/limits/{rule_id}/resets", response_model=Page[QuotaResetResponse])
async def list_resets(
    rule_id: uuid.UUID, admin: AdminUserDep, session: SessionDep, page: PageDep
) -> Page[QuotaResetResponse]:
    """Who zeroed this rule, when, and why. Newest first.

    This one grows with time rather than with the organisation — nothing prunes
    it, by design, since it is the audit trail for overriding a budget.
    """
    await _load_rule(session, rule_id)
    subject = aliased(User)
    stmt = (
        select(QuotaReset, User.email, subject.email)
        .outerjoin(User, User.id == QuotaReset.created_by)
        .outerjoin(subject, subject.id == QuotaReset.user_id)
        .where(QuotaReset.rule_id == rule_id)
        .order_by(QuotaReset.effective_at.desc())
    )
    total = await count_of(session, stmt)
    rows = (await session.execute(page.apply(stmt))).all()
    return page.page(
        [
            QuotaResetResponse(
                id=reset.id,
                rule_id=reset.rule_id,
                effective_at=reset.effective_at,
                reason=reset.reason,
                created_by=reset.created_by,
                # Null once the account is erased. The reset row itself survives,
                # which is why created_by is ON DELETE SET NULL, not CASCADE.
                created_by_email=email,
                user_id=reset.user_id,
                user_email=user_email,
            )
            for reset, email, user_email in rows
        ],
        total,
    )


@router.get("/quota-usage", response_model=Page[UserQuotaSummary])
async def list_quota_usage(
    admin: AdminUserDep,
    session: SessionDep,
    quota: QuotaDep,
    page: PageDep,
    q: str = "",
) -> Page[UserQuotaSummary]:
    """Each user's binding quota: the enforced rule they have used most of.

    Paged and searched like the Users list (same ``q``). Invitations that were
    never accepted are left out: they can spend nothing. The figure for each
    user goes through the engine with that user as the subject, so resets
    apply; the full list for one user is ``/quota-usage/{user_id}``.
    """
    stmt = select(User).where(User.issuer != PENDING_USER_ISSUER).order_by(User.email)
    if needle := q.strip():
        stmt = stmt.where(
            _matches(needle, User.email, User.display_name, User.username, User.subject)
        )
    total = await count_of(session, stmt)
    users = list((await session.execute(page.apply(stmt))).scalars().all())
    entries = await user_quota_entries(session, quota, users)
    rows = []
    for user in users:
        mine = entries.get(user.id, [])
        enforced = [e for e in mine if e.replaced_by_rule_id is None]
        rows.append(
            UserQuotaSummary(
                user_id=user.id,
                email=user.email,
                display_name=user.display_name,
                is_active=user.is_active,
                rules=len(enforced),
                most_constrained=next((e for e in enforced if e.percent is not None), None),
            )
        )
    return page.page(rows, total)


@router.get("/quota-usage/{user_id}", response_model=UserQuotaUsage)
async def get_quota_usage(
    user_id: uuid.UUID, admin: AdminUserDep, session: SessionDep, quota: QuotaDep
) -> UserQuotaUsage:
    """Every rule that applies to one user, with their own figure for each.

    Shared rules (a group's total, the deployment's total) carry the shared
    figure and no per-user reset; per-user ones carry the user's own.
    """
    user = await session.get(User, user_id)
    if user is None:
        raise NotFoundError(f"No user with id {user_id}.")
    entries = (await user_quota_entries(session, quota, [user]))[user.id]
    return UserQuotaUsage(
        user_id=user.id, email=user.email, display_name=user.display_name, entries=entries
    )


@router.delete("/limits/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_limit(rule_id: uuid.UUID, admin: AdminUserDep, session: SessionDep) -> None:
    """Remove a rule outright.

    Safe to delete, unlike a model or a key: nothing in the ledger references a
    rule. Counters for it simply stop being read.
    """
    rule = (
        await session.execute(select(LimitRule).where(LimitRule.id == rule_id))
    ).scalar_one_or_none()
    if rule is not None:
        record_audit(
            session,
            admin,
            "limit.delete",
            "limit",
            rule.id,
            rule.name,
            before=limit_view(rule),
        )
    await session.execute(delete(LimitRule).where(LimitRule.id == rule_id))
    await session.commit()
