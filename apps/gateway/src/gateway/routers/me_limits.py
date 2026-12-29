"""Quotas a user sets on themselves or on one of their own keys (ADR 0148).

The scope comes from the route, never from the body: the caller, or a key the
caller owns. Rules only add up (ADR 0009), so nothing here can loosen what an
administrator set; the only checks are that a user touches only their own
self-imposed rules.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from gateway.access import accessible_models
from gateway.capabilities import holds_byok
from gateway.db import release_connection
from gateway.deps import ManagementUserDep, QuotaDep, SessionDep
from gateway.errors import PermissionError_
from gateway.models import (
    MY_PREFIX,
    ApiKey,
    LimitAppliesTo,
    LimitMetric,
    LimitRule,
    LimitScope,
    ModelDef,
    Provider,
    ProviderKind,
    User,
)
from gateway.pagination import Page, PageDep, count_of
from gateway.periods import PeriodKind
from gateway.response_model import ResponseModel
from gateway.routers.admin_common import ConflictError, NotFoundError, UnprocessableError
from gateway.routers.admin_quotas import _check_limit_filter, _limit_response, _load_rule
from gateway.schemas import (
    LimitRuleResponse,
    MyLimitCreateRequest,
    MyLimitUpdateRequest,
)
from gateway.self_quotas import MAX_SELF_RULES_PER_USER

router = APIRouter(prefix="/api", tags=["self-service"])


async def _own_self_rule(session: SessionDep, user_id: uuid.UUID, rule_id: uuid.UUID) -> LimitRule:
    """A rule this user set on themselves or on a key of theirs, else 404.

    404 for any other rule, an administrator's or someone else's, so the route
    does not say which ids exist.
    """
    rule = await _load_rule_or_none(session, rule_id)
    if rule is None or not rule.self_imposed:
        raise NotFoundError(f"No limit rule with id {rule_id}.")
    if rule.scope is LimitScope.USER and rule.scope_id == user_id:
        return rule
    if rule.scope is LimitScope.API_KEY:
        owner = (
            await session.execute(select(ApiKey.user_id).where(ApiKey.id == rule.scope_id))
        ).scalar_one_or_none()
        if owner == user_id:
            return rule
    raise NotFoundError(f"No limit rule with id {rule_id}.")


async def _load_rule_or_none(session: SessionDep, rule_id: uuid.UUID) -> LimitRule | None:
    try:
        return await _load_rule(session, rule_id)
    except NotFoundError:
        return None


async def _own_key(session: SessionDep, user_id: uuid.UUID, key_id: uuid.UUID) -> ApiKey:
    """One of the keys the user made, as their key list shows them.

    Not a session's own token, which is a key row too (``minted_by``): it is
    deleted without looking for quotas, which would leave the rule behind with
    nobody able to remove it.
    """
    key = (
        await session.execute(
            select(ApiKey).where(
                ApiKey.id == key_id, ApiKey.user_id == user_id, ApiKey.minted_by.is_(None)
            )
        )
    ).scalar_one_or_none()
    if key is None:
        raise PermissionError_("No such key.")
    return key


class MyLimitProvider(ResponseModel):
    id: uuid.UUID
    name: str
    byok: bool = False


class MyLimitProvidersResponse(ResponseModel):
    items: list[MyLimitProvider]


async def _limitable_providers(session: SessionDep, user: User) -> list[MyLimitProvider]:
    """The providers this user may limit, by name.

    Those of the deployment models they are granted through any of their active
    groups, not only the default one: a quota of their own covers usage billed to
    any of them, and a disabled group cannot be billed. Search backends are left
    out because a quota cannot name them, and internal services because
    ``/v1/models`` hides them. A provider reachable only through an alias is left
    out too: ``/v1/models`` does not say which provider is behind an alias, and
    this list must not either.

    When the user holds the ``byok`` capability, their own active, non-held
    private providers are included too (marked ``byok=True``) so they can cap
    their own imported providers and models.
    """
    groups = [m.group_id for m in user.memberships if m.group.is_active]
    statement = accessible_models(user_id=user.id, group_ids=groups, deployment=bool(groups))
    # Deduplicated here: a DISTINCT over the joined provider's JSON columns is
    # an error on PostgreSQL (see access.py).
    models = (await session.execute(statement)).unique().scalars().all()
    providers: dict[uuid.UUID, tuple[str, bool]] = {
        m.provider.id: (m.provider.name, False)
        for m in models
        if not m.is_alias
        and m.provider is not None
        and m.provider.kind not in (ProviderKind.SEARCH, ProviderKind.INTERNAL)
    }
    if holds_byok(user):
        own_providers = (
            (
                await session.execute(
                    select(Provider).where(
                        Provider.owner_kind == "user",
                        Provider.owner_id == user.id,
                        Provider.is_active.is_(True),
                        Provider.admin_disabled.is_(False),
                        Provider.kind.not_in((ProviderKind.SEARCH, ProviderKind.INTERNAL)),
                    )
                )
            )
            .scalars()
            .all()
        )
        for own_provider in own_providers:
            providers[own_provider.id] = (own_provider.name, True)
    return [
        MyLimitProvider(id=provider_id, name=name, byok=is_byok)
        for provider_id, (name, is_byok) in sorted(
            providers.items(), key=lambda item: (item[1][0].casefold(), item[1][1])
        )
    ]


@router.get("/me/limits/providers", response_model=MyLimitProvidersResponse)
async def list_my_limit_providers(
    user: ManagementUserDep, session: SessionDep
) -> MyLimitProvidersResponse:
    """The providers you can name in a quota of your own."""
    return MyLimitProvidersResponse(items=await _limitable_providers(session, user))


@router.post("/me/limits", response_model=LimitRuleResponse, status_code=status.HTTP_201_CREATED)
async def create_my_limit(
    payload: MyLimitCreateRequest, user: ManagementUserDep, session: SessionDep, quota: QuotaDep
) -> LimitRuleResponse:
    """Limit yourself, or one of your keys when ``api_key_id`` is given.

    Same metrics, windows and provider or model filters as an administrator's
    rule. It is added to the administrators' rules, never in place of one: a
    value above an administrator's ceiling never binds.
    """
    if payload.api_key_id is not None:
        await _own_key(session, user.id, payload.api_key_id)
        scope, scope_id = LimitScope.API_KEY, payload.api_key_id
    else:
        scope, scope_id = LimitScope.USER, user.id

    count = (
        await session.execute(
            select(func.count())
            .select_from(LimitRule)
            .where(
                LimitRule.self_imposed.is_(True),
                LimitRule.scope == LimitScope.USER,
                LimitRule.scope_id == user.id,
            )
        )
    ).scalar_one()
    keys = select(ApiKey.id).where(ApiKey.user_id == user.id)
    count += (
        await session.execute(
            select(func.count())
            .select_from(LimitRule)
            .where(
                LimitRule.self_imposed.is_(True),
                LimitRule.scope == LimitScope.API_KEY,
                LimitRule.scope_id.in_(keys),
            )
        )
    ).scalar_one()
    if count >= MAX_SELF_RULES_PER_USER:
        raise UnprocessableError(
            f"At most {MAX_SELF_RULES_PER_USER} quotas of your own. Delete one first."
        )

    metric = LimitMetric(payload.metric)
    byok_allowed = holds_byok(user)
    limitable_providers = await _limitable_providers(session, user)
    limitable_by_id = {p.id: p for p in limitable_providers}
    if payload.provider_id is not None and payload.provider_id not in limitable_by_id:
        # The same answer as for an id that does not exist.
        raise NotFoundError(f"No provider with id {payload.provider_id}.")

    model_id = payload.model_id
    if payload.model_name is not None:
        raw_name = payload.model_name
        chosen_provider = limitable_by_id.get(payload.provider_id) if payload.provider_id else None
        if raw_name.startswith(MY_PREFIX):
            if byok_allowed:
                model_id = (
                    await session.execute(
                        select(ModelDef.id).where(
                            ModelDef.name == raw_name[len(MY_PREFIX) :],
                            ModelDef.owner_kind == "user",
                            ModelDef.owner_id == user.id,
                        )
                    )
                ).scalar_one_or_none()
            else:
                model_id = None
        elif chosen_provider is not None and chosen_provider.byok:
            model_id = (
                await session.execute(
                    select(ModelDef.id).where(
                        ModelDef.name == raw_name,
                        ModelDef.owner_kind == "user",
                        ModelDef.owner_id == user.id,
                        ModelDef.provider_id == chosen_provider.id,
                    )
                )
            ).scalar_one_or_none()
        else:
            model_id = (
                await session.execute(
                    select(ModelDef.id).where(
                        ModelDef.name == raw_name, ModelDef.owner_id.is_(None)
                    )
                )
            ).scalar_one_or_none()
            if model_id is None and byok_allowed:
                model_id = (
                    await session.execute(
                        select(ModelDef.id).where(
                            ModelDef.name == raw_name,
                            ModelDef.owner_kind == "user",
                            ModelDef.owner_id == user.id,
                        )
                    )
                ).scalar_one_or_none()
        if model_id is None:
            raise NotFoundError(f"No model named {payload.model_name}.")

    if payload.model_id is not None and not byok_allowed:
        # Without the capability nobody's private model can be named, their own
        # included: the same answer as for an id that does not exist.
        private = await session.scalar(
            select(ModelDef.id).where(
                ModelDef.id == payload.model_id, ModelDef.owner_id.is_not(None)
            )
        )
        if private is not None:
            raise NotFoundError(f"No model with id {payload.model_id}.")

    stored_provider_id = await _check_limit_filter(
        session, payload.provider_id, model_id, metric, owner_id=user.id
    )
    rule = LimitRule(
        id=uuid.uuid4(),
        name=payload.name,
        provider_id=stored_provider_id,
        model_id=model_id,
        scope=scope,
        scope_id=scope_id,
        metric=metric,
        window_seconds=payload.window_seconds,
        period=PeriodKind(payload.period) if payload.period else None,
        limit_value=payload.limit_value,
        is_active=True,
        applies_to=LimitAppliesTo.AGGREGATE,
        overrides_each_user=False,
        self_imposed=True,
    )
    session.add(rule)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError(
            "You already have a quota for that metric, window and provider or model. "
            "Change it instead of adding a second one."
        ) from exc
    rule = await _load_rule(session, rule.id)
    await quota.seed_rule(session, rule)
    measured = await quota.measure([rule])
    return _limit_response(rule, measured.get(rule.id))


@router.patch("/me/limits/{rule_id}", response_model=LimitRuleResponse)
async def update_my_limit(
    rule_id: uuid.UUID,
    payload: MyLimitUpdateRequest,
    user: ManagementUserDep,
    session: SessionDep,
    quota: QuotaDep,
) -> LimitRuleResponse:
    """Change the name or the limit of a quota of your own.

    Not its window, filter or scope (they decide the counter): delete it and add
    the one you want.
    """
    rule = await _own_self_rule(session, user.id, rule_id)
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(rule, field, value)
    await session.commit()
    await session.refresh(rule, attribute_names=["resets"])
    measured = await quota.measure([rule])
    return _limit_response(rule, measured.get(rule.id))


@router.delete("/me/limits/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_my_limit(rule_id: uuid.UUID, user: ManagementUserDep, session: SessionDep) -> None:
    rule = await _own_self_rule(session, user.id, rule_id)
    await session.delete(rule)
    await session.commit()


@router.get("/me/keys/{key_id}/limits", response_model=Page[LimitRuleResponse])
async def list_key_limits(
    key_id: uuid.UUID,
    user: ManagementUserDep,
    session: SessionDep,
    quota: QuotaDep,
    page: PageDep,
) -> Page[LimitRuleResponse]:
    """The quotas on one of your keys. An administrator may have set some too."""
    await _own_key(session, user.id, key_id)
    stmt = (
        select(LimitRule)
        .where(LimitRule.scope == LimitScope.API_KEY, LimitRule.scope_id == key_id)
        .order_by(LimitRule.created_at)
    )
    total = await count_of(session, stmt)
    rules = list((await session.execute(page.apply(stmt))).scalars().all())
    for rule in rules:
        await session.refresh(rule, attribute_names=["resets"])
    await release_connection(session)  # as in `caller_usage.caller_limits`
    measured = await quota.measure(rules)
    return page.page([_limit_response(r, measured.get(r.id)) for r in rules], total)
