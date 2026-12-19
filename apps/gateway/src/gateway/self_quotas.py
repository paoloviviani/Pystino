"""Quotas a user sets on themselves or on their own API keys (ADR 0148).

The rule table and the engine are the administrators' own; the only things that
are specific to a self-imposed rule are who may change it and the clean-up when
its owner goes away. Both live here so the routes and the deletions share them.
"""

from __future__ import annotations

import uuid

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.models import ApiKey, LimitRule, LimitScope

#: Built in, not a setting: enough for any real use, small enough that an
#: account cannot fill the rules table.
MAX_SELF_RULES_PER_USER = 20


async def delete_self_imposed_rules(
    session: AsyncSession,
    *,
    user_id: uuid.UUID | None = None,
    api_key_id: uuid.UUID | None = None,
) -> None:
    """Remove self-imposed rules of a user (and their keys), or of one key.

    ``scope_id`` points at a user or a key depending on ``scope``, so it is not a
    foreign key and nothing cascades; callers delete the owner in the same
    transaction as this.
    """
    if api_key_id is not None:
        condition = and_(LimitRule.scope == LimitScope.API_KEY, LimitRule.scope_id == api_key_id)
    elif user_id is not None:
        key_ids = select(ApiKey.id).where(ApiKey.user_id == user_id)
        condition = or_(
            and_(LimitRule.scope == LimitScope.USER, LimitRule.scope_id == user_id),
            and_(LimitRule.scope == LimitScope.API_KEY, LimitRule.scope_id.in_(key_ids)),
        )
    else:
        raise ValueError("a user or a key is required")
    await session.execute(delete(LimitRule).where(LimitRule.self_imposed.is_(True), condition))
