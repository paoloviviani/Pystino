"""Encrypted copies of users' API keys: who may see one, and when they go.

With ``GATEWAY_SHOW_API_KEYS`` on, `POST /api/me/keys` stores the new key
encrypted in ``api_keys.secret_encrypted``, and its owner can be shown it again
(routers/me.py) on the strength of a short-lived proof that they signed in
just now (issued by routers/auth.py, defined here).

A copy is deleted, and the key itself carries on as before, when:

* the key is revoked (in `revoke_key`'s own transaction);
* the key expires (the sweep below);
* the flag is off (the sweep, whose first pass runs at startup);
* an administrator merges users, or is handed a password for an existing user
  (`forget_copies`): whoever can then sign in as that user would pass the fresh
  sign-in and read keys that were theirs alone;
* another sign-in is attached to an existing user's account (oidc.py:
  `bind_bundled_login`, `link_by_email`), for the same reason.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import OctKey
from joserfc.jwt import JWTClaimsRegistry
from sqlalchemy import ColumnElement, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.config import Settings
from gateway.loops import PeriodicService
from gateway.models import ApiKey
from gateway.secrets import SecretBox, SecretDecryptionError
from gateway.types import utcnow

logger = logging.getLogger(__name__)

PROOF_COOKIE = "gw_show_key"
#: The only requests the browser needs to send the proof with.
PROOF_PATH = "/api/me/keys"
#: Long enough for the console to load after the sign-in and ask.
PROOF_TTL_SECONDS = 120
#: Its own type: the proof is signed with the session secret, like the session
#: and the login-flow cookies, and none of them may stand in for another.
_PROOF_TYPE = "gw-show-key"

_SWEEP_SECONDS = 3600.0
#: Rows per statement, for short transactions.
_BATCH = 500


@dataclass(frozen=True)
class ShowProof:
    user_id: uuid.UUID
    key_id: uuid.UUID
    issued_at: datetime


def issue_show_proof(user_id: uuid.UUID, key_id: uuid.UUID, *, secret: str) -> str:
    """A signed statement that this user signed in just now, to see this key."""
    now = int(utcnow().timestamp())
    claims = {
        "sub": str(user_id),
        "key": str(key_id),
        "iat": now,
        "exp": now + PROOF_TTL_SECONDS,
        "typ": _PROOF_TYPE,
    }
    return jwt.encode({"alg": "HS256"}, claims, OctKey.import_key(secret))


def read_show_proof(token: str, *, secret: str) -> ShowProof | None:
    """The proof, or None for anything that is not one that is still good."""
    try:
        decoded = jwt.decode(token, OctKey.import_key(secret), algorithms=["HS256"])
        JWTClaimsRegistry(
            exp={"essential": True},
            iat={"essential": True},
            sub={"essential": True},
            typ={"essential": True, "value": _PROOF_TYPE},
        ).validate(decoded.claims)
        return ShowProof(
            user_id=uuid.UUID(str(decoded.claims["sub"])),
            key_id=uuid.UUID(str(decoded.claims["key"])),
            issued_at=datetime.fromtimestamp(int(decoded.claims["iat"]), tz=UTC),
        )
    except (JoseError, KeyError, TypeError, ValueError):
        return None


async def forget_copies(session: AsyncSession, user_ids: Sequence[uuid.UUID]) -> None:
    """Delete the stored copies of these users' keys. The caller commits."""
    await session.execute(
        update(ApiKey)
        .where(ApiKey.user_id.in_(user_ids), ApiKey.secret_encrypted.is_not(None))
        .values(secret_encrypted=None)
    )


async def _clear(
    session_factory: async_sessionmaker[AsyncSession], *conditions: ColumnElement[bool]
) -> int:
    cleared = 0
    while True:
        async with session_factory() as session:
            ids = (
                (
                    await session.execute(
                        select(ApiKey.id)
                        .where(ApiKey.secret_encrypted.is_not(None), *conditions)
                        .limit(_BATCH)
                    )
                )
                .scalars()
                .all()
            )
            if not ids:
                return cleared
            await session.execute(
                update(ApiKey).where(ApiKey.id.in_(ids)).values(secret_encrypted=None)
            )
            await session.commit()
        cleared += len(ids)


async def _re_encrypt(
    session_factory: async_sessionmaker[AsyncSession], secrets: SecretBox
) -> tuple[int, int]:
    """Move copies to the first key. Returns how many moved and how many no
    configured key can read; those are left, since the old key may come back."""
    moved = unreadable = 0
    after: uuid.UUID | None = None
    while True:
        async with session_factory() as session:
            stmt = (
                select(ApiKey.id, ApiKey.secret_encrypted)
                .where(ApiKey.secret_encrypted.is_not(None))
                .order_by(ApiKey.id)
                .limit(_BATCH)
            )
            if after is not None:
                stmt = stmt.where(ApiKey.id > after)
            rows = (await session.execute(stmt)).all()
            if not rows:
                return moved, unreadable
            for key_id, old in rows:
                if old is None or secrets.readable_with_primary(old):
                    continue
                try:
                    new = secrets.rotate(old)
                except SecretDecryptionError:
                    unreadable += 1
                    continue
                # Only over the value that was read: a revoke that cleared the
                # copy meanwhile must not have it written back.
                await session.execute(
                    update(ApiKey)
                    .where(ApiKey.id == key_id, ApiKey.secret_encrypted == old)
                    .values(secret_encrypted=new)
                )
                moved += 1
            await session.commit()
        after = rows[-1][0]


async def sweep_stored_keys(
    session_factory: async_sessionmaker[AsyncSession], secrets: SecretBox, *, enabled: bool
) -> None:
    """Delete the copies that should be gone, then finish a key rotation."""
    if not enabled:
        if cleared := await _clear(session_factory):
            logger.info("showing API keys is off: deleted %d stored copies", cleared)
        return
    dead = or_(ApiKey.revoked_at.is_not(None), ApiKey.expires_at <= utcnow())
    if cleared := await _clear(session_factory, dead):
        logger.info("deleted the stored copies of %d expired or revoked API keys", cleared)
    if secrets.key_count > 1:
        moved, unreadable = await _re_encrypt(session_factory, secrets)
        if moved:
            logger.info("re-encrypted %d stored API key copies under the first key", moved)
        if unreadable:
            logger.warning(
                "%d stored API key copies cannot be read with any key in GATEWAY_SECRET_KEY",
                unreadable,
            )


class StoredKeyLoop(PeriodicService):
    """Runs the sweep at startup and hourly. It runs with the flag off too:
    that is what deletes the copies after it is turned off."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        secrets: SecretBox,
    ) -> None:
        super().__init__(
            "stored-api-keys",
            _SWEEP_SECONDS,
            first_pass_first=True,
            exclusive=session_factory,
            failure_message="sweep of stored API key copies failed",
        )
        self._session_factory = session_factory
        self._enabled = settings.show_api_keys
        self._secrets = secrets

    async def run_pass(self) -> None:
        await sweep_stored_keys(self._session_factory, self._secrets, enabled=self._enabled)
