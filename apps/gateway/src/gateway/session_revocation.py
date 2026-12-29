"""Ending what a person is already signed in with.

Shared by the administrator's disable and a user's own "sign out everywhere
else", so the two cannot drift apart on what a session is.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.identity_events import record_event
from gateway.models import (
    ApiKey,
    IdentityEventAction,
    IdentityEventActor,
    IdpAuthorizationCode,
    RefreshCredential,
    User,
)
from gateway.types import utcnow


async def revoke_sessions_and_credentials(
    session: AsyncSession, actor: User, user: User, *, at: datetime | None = None
) -> None:
    """ADR 0093 §9.1's gateway-side half of a disable: ends every session and
    credential this person already holds, not just requests from here on.

    Personal API keys (`minted_by IS NULL`) are the one thing kept: they are
    refused while the user is inactive (the existing check in `deps.py`),
    and re-enabling brings them back, which nothing minted here ever does —
    a session, an authorization code and a minted key are all short-lived by
    design, so there is no "bring it back" for any of them to mean.

    `actor` is whoever asked: an administrator disabling someone, or a user
    ending their own other sessions. `at` is the cut-off for console sessions,
    now unless the caller has to issue one of its own right after.
    """
    user.sessions_valid_after = at or utcnow()
    await session.execute(delete(RefreshCredential).where(RefreshCredential.user_id == user.id))
    await session.execute(
        delete(IdpAuthorizationCode).where(IdpAuthorizationCode.user_id == user.id)
    )
    await session.execute(
        delete(ApiKey).where(ApiKey.user_id == user.id, ApiKey.minted_by.is_not(None))
    )
    await record_event(
        session,
        actor_type=IdentityEventActor.USER,
        actor_user_id=actor.id,
        actor_label=actor.email or "",
        action=IdentityEventAction.SESSIONS_REVOKE,
        target_user_id=user.id,
        target_label=user.email or "",
    )
