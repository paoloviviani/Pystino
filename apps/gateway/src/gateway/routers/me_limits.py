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

from gateway.deps import ManagementUserDep, QuotaDep, SessionDep
from gateway.errors import PermissionError_
from gateway.models import ApiKey, LimitAppliesTo, LimitMetric, LimitRule, LimitScope, ModelDef
from gateway.pagination import Page, PageDep, count_of
from gateway.periods import PeriodKind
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
    key = (
        await session.execute(select(ApiKey).where(ApiKey.id == key_id, ApiKey.user_id == user_id))
    ).scalar_one_or_none()
    if key is None:
        raise PermissionError_("No such key.")
    return key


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
    model_id = payload.model_id
    if payload.model_name is not None:
        model_id = (
            await session.execute(
                select(ModelDef.id).where(
                    ModelDef.name == payload.model_name, ModelDef.owner_id.is_(None)
                )
            )
        ).scalar_one_or_none()
        if model_id is None:
            raise NotFoundError(f"No model named {payload.model_name}.")
    stored_provider_id = await _check_limit_filter(session, payload.provider_id, model_id, metric)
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
    measured = await quota.measure(rules)
    return page.page([_limit_response(r, measured.get(r.id)) for r in rules], total)
