"""Showing an API key again (`GATEWAY_SHOW_API_KEYS`).

What is pinned here is mostly what must *not* happen: no copy while the flag is
off, no showing without a sign-in that the identity provider says happened just
now, nothing for anyone but the owner, and no copy left once the key or the
owner's password changed hands.

The console session is the real cookie, and the sign-in goes through the real
`/auth/login` and `/auth/callback`; only the token and userinfo endpoints are
stood in for.
"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from conftest import Seeded, make_token, seed_identity_provider
from fastapi import FastAPI
from gateway.config import Settings
from gateway.deploy.admin import break_glass
from gateway.deps import resolve_api_key
from gateway.merge import merge_users
from gateway.models import (
    ApiKey,
    DirectoryEntry,
    IdentityEvent,
    IdentityEventAction,
    Membership,
    User,
    UserIdentity,
)
from gateway.oidc import bind_bundled_login, issue_session_token, link_by_email
from gateway.routers import me as me_router
from gateway.secrets import SecretBox
from gateway.security import generate_api_key
from gateway.stored_keys import issue_show_proof, sweep_stored_keys
from gateway.types import utcnow
from joserfc import jwt
from joserfc.jwk import OctKey, RSAKey
from pydantic import ValidationError
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_break_glass import NO_ENV_OIDC
from test_bundled_users_admin import _bundled_provider

SECRET_KEY = "test-encryption-key-not-for-production"
BOX = SecretBox([SECRET_KEY])

Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
def settings(settings: Settings) -> Settings:
    """The suite's settings with the flag on; the off cases turn it back off."""
    settings.show_api_keys = True
    return settings


def session_token(app: FastAPI, user_id: uuid.UUID) -> str:
    return issue_session_token(
        user_id,
        secret=app.state.settings.session_secret.get_secret_value(),
        ttl_seconds=3600,
    )


def cookies(app: FastAPI, user_id: uuid.UUID, proof: str | None = None) -> dict[str, str]:
    value = f"gw_session={session_token(app, user_id)}"
    if proof is not None:
        value += f"; gw_show_key={proof}"
    return {"cookie": value}


def proof_for(app: FastAPI, user_id: uuid.UUID, key_id: uuid.UUID | str) -> str:
    return issue_show_proof(
        user_id,
        uuid.UUID(str(key_id)),
        secret=app.state.settings.session_secret.get_secret_value(),
    )


def signed(app: FastAPI, claims: dict[str, Any]) -> str:
    secret = app.state.settings.session_secret.get_secret_value()
    return jwt.encode({"alg": "HS256"}, claims, OctKey.import_key(secret))


async def create(client: httpx.AsyncClient, app: FastAPI, user: User, **body: Any) -> Any:
    client.cookies.clear()
    response = await client.post("/api/me/keys", json=body, headers=cookies(app, user.id))
    assert response.status_code == 201, response.text
    return response.json()


async def show(
    client: httpx.AsyncClient,
    app: FastAPI,
    user_id: uuid.UUID,
    key_id: str,
    *,
    proof: str | bool | None = True,
) -> httpx.Response:
    client.cookies.clear()
    if proof is True:
        proof = proof_for(app, user_id, key_id)
    return await client.post(
        f"/api/me/keys/{key_id}/show", headers=cookies(app, user_id, proof or None)
    )


async def copy_of(session_factory: Sessions, key_id: str | uuid.UUID) -> str | None:
    async with session_factory() as db:
        return await db.scalar(
            select(ApiKey.secret_encrypted).where(ApiKey.id == uuid.UUID(str(key_id)))
        )


async def another_user(session_factory: Sessions, seeded: Seeded, *, admin: bool = False) -> User:
    """Another member of the same group, so that it has the console too."""
    async with session_factory() as db:
        user = User(
            issuer="https://idp.test",
            subject=f"subject-{uuid.uuid4().hex[:8]}",
            email=f"{uuid.uuid4().hex[:8]}@example.org",
            is_admin=admin,
        )
        db.add(user)
        await db.flush()
        db.add(Membership(user_id=user.id, group_id=seeded.group.id))
        await db.commit()
    return user


async def works_on_v1(client: httpx.AsyncClient, secret: str) -> bool:
    client.cookies.clear()
    response = await client.get("/v1/models", headers={"authorization": f"Bearer {secret}"})
    return response.status_code == 200


# -- settings -----------------------------------------------------------------


@pytest.mark.parametrize("environment", ["dev", "production"])
def test_the_flag_without_an_encryption_key_refuses_to_start(environment: str) -> None:
    with pytest.raises(ValidationError) as refused:
        Settings(
            environment=environment,
            show_api_keys=True,
            secret_key="",
            session_secret="s" * 32,
        )
    assert "GATEWAY_SHOW_API_KEYS" in str(refused.value)
    assert "GATEWAY_SECRET_KEY" in str(refused.value)


def test_the_flag_is_off_by_default() -> None:
    assert Settings().show_api_keys is False


# -- storing ------------------------------------------------------------------


async def test_a_new_key_is_stored_encrypted(
    app: FastAPI, client: httpx.AsyncClient, seeded: Seeded, session_factory: Sessions
) -> None:
    made = await create(client, app, seeded.user, name="laptop")

    stored = await copy_of(session_factory, made["id"])
    assert stored is not None
    assert made["secret"] not in stored
    assert BOX.decrypt(stored) == made["secret"]
    assert made["can_be_shown"] is True

    listing = (await client.get("/api/me/keys", headers=cookies(app, seeded.user.id))).json()
    by_id = {key["id"]: key for key in listing["items"]}
    assert by_id[made["id"]]["can_be_shown"] is True
    # The seeded key was not created through the route, so it has no copy.
    assert by_id[str(seeded.api_key.id)]["can_be_shown"] is False
    assert stored not in str(listing)
    assert made["secret"] not in str(listing)
    me = (await client.get("/api/me", headers=cookies(app, seeded.user.id))).json()
    assert me["api_keys_can_be_shown"] is True


async def test_with_the_flag_off_nothing_is_stored_and_the_route_is_404(
    app: FastAPI, client: httpx.AsyncClient, seeded: Seeded, session_factory: Sessions
) -> None:
    app.state.settings.show_api_keys = False
    made = await create(client, app, seeded.user)

    assert await copy_of(session_factory, made["id"]) is None
    assert made["can_be_shown"] is False
    assert (await show(client, app, seeded.user.id, made["id"])).status_code == 404
    me = (await client.get("/api/me", headers=cookies(app, seeded.user.id))).json()
    assert me["api_keys_can_be_shown"] is False
    assert await works_on_v1(client, made["secret"])


async def test_authenticating_on_v1_does_not_load_the_copy(
    app: FastAPI, client: httpx.AsyncClient, seeded: Seeded, session_factory: Sessions
) -> None:
    made = await create(client, app, seeded.user)
    async with session_factory() as db:
        key = await resolve_api_key(db, made["secret"])
        assert "secret_encrypted" not in key.__dict__

    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        statements.append(statement)

    engine = app.state.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        assert await works_on_v1(client, made["secret"])
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert any("FROM api_keys" in statement for statement in statements)
    assert not any("secret_encrypted" in statement for statement in statements)


# -- showing ------------------------------------------------------------------


async def test_the_owner_with_a_proof_is_shown_the_key_and_it_is_audited(
    app: FastAPI, client: httpx.AsyncClient, seeded: Seeded, session_factory: Sessions
) -> None:
    made = await create(client, app, seeded.user)

    response = await show(client, app, seeded.user.id, made["id"])

    assert response.status_code == 200, response.text
    assert response.json() == {"secret": made["secret"]}
    assert response.headers["cache-control"] == "no-store"
    deleted = response.headers["set-cookie"]
    assert deleted.startswith('gw_show_key=""')
    assert "Path=/api/me/keys" in deleted
    async with session_factory() as db:
        row = (
            await db.execute(
                select(IdentityEvent).where(
                    IdentityEvent.action == IdentityEventAction.API_KEY_SHOW
                )
            )
        ).scalar_one()
    assert row.actor_user_id == row.target_user_id == seeded.user.id
    assert row.detail == {"prefix": made["prefix"]}
    assert made["secret"] not in f"{row.detail}{row.actor_label}{row.target_label}{row.reason}"


async def test_nothing_secret_reaches_the_log(
    app: FastAPI,
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Sessions,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="gateway")
    made = await create(client, app, seeded.user)
    stored = await copy_of(session_factory, made["id"])
    assert stored
    await show(client, app, seeded.user.id, made["id"])
    async with session_factory() as db:
        await db.execute(update(ApiKey).values(secret_encrypted="v1:garbage"))
        await db.commit()
    await show(client, app, seeded.user.id, made["id"])
    assert made["secret"] not in caplog.text
    assert stored not in caplog.text


@pytest.mark.parametrize("admin", [False, True], ids=["user", "administrator"])
async def test_nobody_else_is_shown_a_key(
    app: FastAPI,
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Sessions,
    admin: bool,
) -> None:
    made = await create(client, app, seeded.user)
    other = await another_user(session_factory, seeded, admin=admin)

    response = await show(client, app, other.id, made["id"])

    assert response.status_code == 403, response.text
    assert response.json()["error"]["message"] == "No such key."
    assert made["secret"] not in response.text


async def test_a_minted_key_is_never_shown(
    app: FastAPI, client: httpx.AsyncClient, seeded: Seeded, session_factory: Sessions
) -> None:
    generated = generate_api_key()
    async with session_factory() as db:
        key = ApiKey(
            user_id=seeded.user.id,
            prefix=generated.prefix,
            key_hash=generated.key_hash,
            minted_by="opencode",
            secret_encrypted=BOX.encrypt(generated.secret),
        )
        db.add(key)
        await db.commit()

    response = await show(client, app, seeded.user.id, str(key.id))

    assert response.status_code == 403
    assert response.json()["error"]["message"] == "No such key."


def _now() -> int:
    return int(utcnow().timestamp())


@pytest.mark.parametrize(
    "case",
    [
        "none",
        "another-key",
        "another-user",
        "expired",
        "session-token",
        "flow-token",
        "garbage",
    ],
)
async def test_without_a_matching_proof_the_user_is_asked_to_sign_in(
    app: FastAPI,
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Sessions,
    case: str,
) -> None:
    made = await create(client, app, seeded.user)
    user, key = seeded.user.id, made["id"]
    now = _now()
    good = {"sub": str(user), "key": key, "iat": now, "exp": now + 120, "typ": "gw-show-key"}
    proof = {
        "none": None,
        "another-key": proof_for(app, user, uuid.uuid4()),
        "another-user": proof_for(app, uuid.uuid4(), key),
        "expired": signed(app, good | {"iat": now - 300, "exp": now - 180}),
        # Signed with the same secret, carrying the same claims: the type is
        # what tells them apart.
        "session-token": signed(app, good | {"typ": "gw-session"}),
        "flow-token": signed(app, good | {"typ": "gw-login"}),
        "garbage": "not-a-token",
    }[case]

    response = await show(client, app, user, key, proof=proof)

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "sign_in_again"
    assert made["secret"] not in response.text


async def test_a_proof_from_before_the_sessions_were_ended_is_refused(
    app: FastAPI, client: httpx.AsyncClient, seeded: Seeded, session_factory: Sessions
) -> None:
    made = await create(client, app, seeded.user)
    now = _now()
    async with session_factory() as db:
        await db.execute(
            update(User)
            .where(User.id == seeded.user.id)
            .values(sessions_valid_after=utcnow() - timedelta(seconds=30))
        )
        await db.commit()
    old = signed(
        app,
        {
            "sub": str(seeded.user.id),
            "key": made["id"],
            "iat": now - 60,
            "exp": now + 60,
            "typ": "gw-show-key",
        },
    )

    response = await show(client, app, seeded.user.id, made["id"], proof=old)

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "sign_in_again"


async def test_a_proof_is_not_a_session(
    app: FastAPI, client: httpx.AsyncClient, seeded: Seeded
) -> None:
    client.cookies.clear()
    response = await client.get(
        "/api/me",
        headers={"cookie": f"gw_session={proof_for(app, seeded.user.id, uuid.uuid4())}"},
    )
    assert response.status_code == 401


async def test_an_api_key_is_not_a_credential_here(
    app: FastAPI, client: httpx.AsyncClient, seeded: Seeded
) -> None:
    made = await create(client, app, seeded.user)
    client.cookies.clear()
    response = await client.post(
        f"/api/me/keys/{made['id']}/show",
        headers={
            "authorization": f"Bearer {made['secret']}",
            "cookie": f"gw_show_key={proof_for(app, seeded.user.id, made['id'])}",
        },
    )
    assert response.status_code == 401


async def test_without_the_api_keys_capability_nothing_is_shown(
    app: FastAPI, client: httpx.AsyncClient, seeded: Seeded, session_factory: Sessions
) -> None:
    made = await create(client, app, seeded.user)
    async with session_factory() as db:
        group = await db.get(type(seeded.group), seeded.group.id)
        assert group
        group.api_keys_allowed = False
        await db.commit()

    response = await show(client, app, seeded.user.id, made["id"])

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "api_keys_not_allowed"


@pytest.mark.parametrize(
    ("values", "status", "code"),
    [
        ({"revoked_at": utcnow()}, 400, "key_revoked"),
        ({"expires_at": utcnow() - timedelta(minutes=1)}, 400, "key_expired"),
        ({"secret_encrypted": None}, 404, "no_stored_copy"),
        ({"secret_encrypted": "v1:garbage"}, 400, "stored_copy_unreadable"),
        (
            {"secret_encrypted": SecretBox(["some other key"]).encrypt("x")},
            400,
            "stored_copy_unreadable",
        ),
    ],
    ids=["revoked", "expired", "no-copy", "garbage", "unknown-key"],
)
async def test_a_key_that_cannot_be_shown_says_why(
    app: FastAPI,
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Sessions,
    values: dict[str, Any],
    status: int,
    code: str,
) -> None:
    made = await create(client, app, seeded.user)
    async with session_factory() as db:
        await db.execute(update(ApiKey).where(ApiKey.id == uuid.UUID(made["id"])).values(**values))
        await db.commit()

    response = await show(client, app, seeded.user.id, made["id"])

    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


async def test_a_copy_pasted_from_another_key_is_refused_by_the_hash(
    app: FastAPI, client: httpx.AsyncClient, seeded: Seeded, session_factory: Sessions
) -> None:
    theirs = await create(client, app, seeded.user)
    mine = await create(client, app, seeded.user)
    async with session_factory() as db:
        await db.execute(
            update(ApiKey)
            .where(ApiKey.id == uuid.UUID(mine["id"]))
            .values(secret_encrypted=await copy_of(session_factory, theirs["id"]))
        )
        await db.commit()

    response = await show(client, app, seeded.user.id, mine["id"])

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "stored_copy_unreadable"
    assert theirs["secret"] not in response.text


async def test_a_lost_audit_row_withholds_the_key(
    app: FastAPI,
    client: httpx.AsyncClient,
    seeded: Seeded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = await create(client, app, seeded.user)

    async def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("audit store is down")

    monkeypatch.setattr(me_router, "record_event", fail)

    response = await show(client, app, seeded.user.id, made["id"])

    assert response.status_code == 503, response.text
    assert made["secret"] not in response.text


# -- the fresh sign-in --------------------------------------------------------


class SignIn:
    """The identity provider's side of the redirect."""

    def __init__(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        key: RSAKey,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.app, self.client, self.key, self.monkeypatch = app, client, key, monkeypatch

    async def start(self, **params: str) -> httpx.Response:
        self.client.cookies.clear()
        response = await self.client.get("/auth/login", params=params)
        assert response.status_code == 302, response.text
        return response

    async def finish(
        self,
        started: httpx.Response,
        userinfo: dict[str, Any] | None = None,
        **claims: Any,
    ) -> httpx.Response:
        query = parse_qs(urlsplit(started.headers["location"]).query)
        token = make_token(self.key, aud="llm-gateway", nonce=query["nonce"][0], **claims)

        async def exchange(code: str, code_verifier: str) -> dict[str, Any]:
            return {"id_token": token, "access_token": "at"}

        async def fetch_userinfo(access_token: str) -> dict[str, Any]:
            return userinfo or {}

        for stub in self.app.state.oidc_providers._clients.values():
            self.monkeypatch.setattr(stub, "exchange_code", exchange)
            self.monkeypatch.setattr(stub, "fetch_userinfo", fetch_userinfo)
        flow = started.cookies["gw_login"]
        self.client.cookies.clear()
        return await self.client.get(
            "/auth/callback/default",
            params={"code": "c", "state": query["state"][0]},
            headers={"cookie": f"gw_login={flow}"},
        )


async def provider_of(
    app: FastAPI,
    client: httpx.AsyncClient,
    signing_key: RSAKey,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    kind: str = "generic",
) -> SignIn:
    await seed_identity_provider(app, session_factory, signing_key, kind=kind)
    app.state.console_mounted = True
    return SignIn(app, client, signing_key, monkeypatch)


def params(response: httpx.Response) -> dict[str, list[str]]:
    return parse_qs(urlsplit(response.headers["location"]).query)


@pytest.mark.parametrize("kind", ["authelia", "generic", "keycloak"])
async def test_the_sign_in_asks_for_the_password(
    app: FastAPI,
    client: httpx.AsyncClient,
    signing_key: RSAKey,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    provider = await provider_of(app, client, signing_key, session_factory, monkeypatch, kind)

    asked = params(await provider.start(show_key=str(uuid.uuid4())))

    assert asked["prompt"] == ["login"]
    # Authelia loops on max_age; everywhere else it obliges `auth_time`.
    assert asked.get("max_age") == (None if kind == "authelia" else ["300"])


async def test_a_fresh_sign_in_gives_a_proof_that_shows_the_key(
    app: FastAPI,
    client: httpx.AsyncClient,
    seeded: Seeded,
    signing_key: RSAKey,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = await create(client, app, seeded.user)
    provider = await provider_of(app, client, signing_key, session_factory, monkeypatch)
    started = await provider.start(show_key=made["id"], next="/console/elsewhere")

    response = await provider.finish(started, auth_time=_now())

    assert response.status_code == 303, response.text
    assert response.headers["location"] == f"/console/keys?show={made['id']}"
    header = next(
        value
        for value in response.headers.get_list("set-cookie")
        if value.startswith("gw_show_key=")
    ).lower()
    assert "httponly" in header
    assert "samesite=strict" in header
    assert "path=/api/me/keys" in header
    assert "max-age=120" in header
    client.cookies.clear()
    shown = await client.post(
        f"/api/me/keys/{made['id']}/show",
        headers={
            "cookie": f"gw_session={response.cookies['gw_session']}; "
            f"gw_show_key={response.cookies['gw_show_key']}"
        },
    )
    assert shown.status_code == 200, shown.text
    assert shown.json()["secret"] == made["secret"]


@pytest.mark.parametrize(
    ("claims", "userinfo", "said"),
    [
        ({}, None, "no auth_time"),
        ({"auth_time": True}, None, "no auth_time"),
        ({"auth_time": "1700000000"}, None, "no auth_time"),
        ({}, {"auth_time": 4_000_000_000}, "no auth_time"),
        ({"auth_time": 1_700_000_000}, None, "older than"),
        ({"auth_time": 1_700_000_000}, {"auth_time": 4_000_000_000}, "older than"),
    ],
    ids=["absent", "boolean", "string", "userinfo-only", "stale", "stale-userinfo-fresh"],
)
async def test_a_sign_in_not_shown_to_be_fresh_gives_no_proof(
    app: FastAPI,
    client: httpx.AsyncClient,
    signing_key: RSAKey,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    claims: dict[str, Any],
    userinfo: dict[str, Any] | None,
    said: str,
) -> None:
    provider = await provider_of(app, client, signing_key, session_factory, monkeypatch)
    started = await provider.start(show_key=str(uuid.uuid4()))

    response = await provider.finish(started, userinfo, **claims)

    # The sign-in itself stands; only the key stays hidden.
    assert response.status_code == 303, response.text
    assert "gw_session" in response.cookies
    assert "gw_show_key" not in response.cookies
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(said in line and "default" in line for line in warnings), warnings


async def test_with_sessions_ended_an_old_auth_time_gets_no_session(
    app: FastAPI,
    client: httpx.AsyncClient,
    signing_key: RSAKey,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = await provider_of(app, client, signing_key, session_factory, monkeypatch, "authelia")
    await provider.finish(await provider.start())
    async with session_factory() as db:
        await db.execute(update(User).values(sessions_valid_after=utcnow()))
        await db.commit()
    started = await provider.start(show_key=str(uuid.uuid4()))

    response = await provider.finish(started, auth_time=_now() - 3600)

    assert response.status_code == 400, response.text
    assert "gw_session" not in response.cookies
    assert "gw_show_key" not in response.cookies


async def test_with_the_flag_off_show_key_is_an_ordinary_sign_in(
    app: FastAPI,
    client: httpx.AsyncClient,
    signing_key: RSAKey,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app.state.settings.show_api_keys = False
    provider = await provider_of(app, client, signing_key, session_factory, monkeypatch)
    started = await provider.start(show_key=str(uuid.uuid4()), next="/console/usage")
    assert not {"prompt", "max_age"} & set(params(started))

    response = await provider.finish(started, auth_time=_now())

    assert response.headers["location"] == "/console/usage"
    assert "gw_show_key" not in response.cookies


async def test_show_key_must_be_a_key_id(client: httpx.AsyncClient) -> None:
    response = await client.get("/auth/login", params={"show_key": "//evil.test"})
    assert response.status_code in (400, 422)


# -- forgetting ---------------------------------------------------------------


async def test_revoking_deletes_the_copy(
    app: FastAPI, client: httpx.AsyncClient, seeded: Seeded, session_factory: Sessions
) -> None:
    made = await create(client, app, seeded.user)

    response = await client.delete(
        f"/api/me/keys/{made['id']}", headers=cookies(app, seeded.user.id)
    )

    assert response.json()["can_be_shown"] is False
    assert await copy_of(session_factory, made["id"]) is None


async def test_the_sweep_deletes_the_copy_of_an_expired_key_only(
    app: FastAPI, client: httpx.AsyncClient, seeded: Seeded, session_factory: Sessions
) -> None:
    gone = await create(client, app, seeded.user, expires_in_days=1)
    kept = await create(client, app, seeded.user, expires_in_days=30)
    forever = await create(client, app, seeded.user)
    async with session_factory() as db:
        await db.execute(
            update(ApiKey)
            .where(ApiKey.id == uuid.UUID(gone["id"]))
            .values(expires_at=utcnow() - timedelta(minutes=1))
        )
        await db.commit()

    await sweep_stored_keys(session_factory, BOX, enabled=True)

    assert await copy_of(session_factory, gone["id"]) is None
    assert await copy_of(session_factory, kept["id"])
    assert await copy_of(session_factory, forever["id"])


async def test_the_sweep_with_the_flag_off_deletes_every_copy(
    app: FastAPI,
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("gateway.stored_keys._BATCH", 2)
    made = [await create(client, app, seeded.user) for _ in range(5)]

    await sweep_stored_keys(session_factory, BOX, enabled=False)

    for key in made:
        assert await copy_of(session_factory, key["id"]) is None
        assert await works_on_v1(client, key["secret"])


async def test_rotation_re_encrypts_under_the_first_key(
    app: FastAPI,
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr("gateway.stored_keys._BATCH", 2)
    made = [await create(client, app, seeded.user) for _ in range(5)]
    lost = await create(client, app, seeded.user)
    unreadable = SecretBox(["a key no longer configured"]).encrypt("x")
    async with session_factory() as db:
        await db.execute(
            update(ApiKey)
            .where(ApiKey.id == uuid.UUID(lost["id"]))
            .values(secret_encrypted=unreadable)
        )
        await db.commit()
    rotated = SecretBox(["the new key", SECRET_KEY])

    await sweep_stored_keys(session_factory, rotated, enabled=True)

    new_only = SecretBox(["the new key"])
    for key in made:
        stored = await copy_of(session_factory, key["id"])
        assert stored and new_only.decrypt(stored) == key["secret"]
    # Left alone: the key that reads it may come back.
    assert await copy_of(session_factory, lost["id"]) == unreadable
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len([line for line in warnings if "cannot be read" in line]) == 1, warnings


async def test_rotation_cannot_bring_back_a_copy_cleared_meanwhile(
    app: FastAPI,
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = await create(client, app, seeded.user)
    rotated = SecretBox(["the new key", SECRET_KEY])
    real = rotated.rotate

    async def revoke() -> None:
        async with session_factory() as db:
            await db.execute(update(ApiKey).values(secret_encrypted=None))
            await db.commit()

    # The revoke lands between the sweep's read and its write.
    pending: list[str] = []

    def rotate(ciphertext: str) -> str:
        pending.append(ciphertext)
        return real(ciphertext)

    monkeypatch.setattr(rotated, "rotate", rotate)
    original = AsyncSession.execute

    async def execute(self: AsyncSession, statement: Any, *args: Any, **kwargs: Any) -> Any:
        if pending and getattr(statement, "is_update", False):
            pending.clear()
            await revoke()
        return await original(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", execute)

    await sweep_stored_keys(session_factory, rotated, enabled=True)

    assert await copy_of(session_factory, made["id"]) is None


async def test_a_merge_deletes_the_copies_of_both_users(
    app: FastAPI, client: httpx.AsyncClient, seeded: Seeded, session_factory: Sessions
) -> None:
    source = await create(client, app, seeded.user)
    target = await another_user(session_factory, seeded)
    async with session_factory() as db:
        generated = generate_api_key()
        kept = ApiKey(
            user_id=target.id,
            prefix=generated.prefix,
            key_hash=generated.key_hash,
            secret_encrypted=BOX.encrypt(generated.secret),
        )
        db.add(kept)
        await db.commit()

    async with session_factory() as db:
        await merge_users(
            db,
            source_id=seeded.user.id,
            target_id=target.id,
            actor_id=uuid.uuid4(),
            actor_label="admin",
        )
        await db.commit()

    assert await copy_of(session_factory, source["id"]) is None
    assert await copy_of(session_factory, kept.id) is None
    assert await works_on_v1(client, source["secret"])


@pytest.mark.parametrize("action", ["reset-password", "sign-in"])
async def test_an_administrator_handing_out_a_password_deletes_the_copies(
    app: FastAPI,
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Sessions,
    tmp_path: Path,
    action: str,
) -> None:
    admin = await another_user(session_factory, seeded, admin=True)
    await _bundled_provider(session_factory, tmp_path)
    async with session_factory() as db:
        user = await db.get(User, seeded.user.id)
        assert user
        user.email = "member@example.com"
        await db.commit()
    base = f"/api/admin/users/{seeded.user.id}"
    client.cookies.clear()
    if action == "reset-password":
        first = await client.post(
            f"{base}/sign-in", json={"login": "mem"}, headers=cookies(app, admin.id)
        )
        assert first.status_code == 201, first.text
    made = await create(client, app, seeded.user)
    assert await copy_of(session_factory, made["id"])

    client.cookies.clear()
    response = await client.post(
        f"{base}/{action}", json={"login": "mem"}, headers=cookies(app, admin.id)
    )

    assert response.status_code in (200, 201), response.text
    assert await copy_of(session_factory, made["id"]) is None
    assert await works_on_v1(client, made["secret"])


@pytest.mark.parametrize("has_login", [False, True], ids=["new-login", "reset"])
async def test_break_glass_deletes_the_copies(
    app: FastAPI,
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Sessions,
    tmp_path: Path,
    has_login: bool,
) -> None:
    await _bundled_provider(session_factory, tmp_path)
    async with session_factory() as db:
        user = await db.get(User, seeded.user.id)
        assert user
        user.email = "member@example.com"
        user.email_normalized = "member@example.com"
        await db.commit()

    async def recover() -> None:
        async with session_factory() as db:
            await break_glass(
                db,
                NO_ENV_OIDC,
                BOX,
                email="member@example.com",
                login=None,
                user_id=None,
                reason="test",
            )

    if has_login:
        await recover()
    made = await create(client, app, seeded.user)

    await recover()

    assert await copy_of(session_factory, made["id"]) is None


# -- another sign-in attached to the account ----------------------------------

NEW_ISSUER = "https://new-idp.test"


async def keyed_user(
    client: httpx.AsyncClient, app: FastAPI, seeded: Seeded, session_factory: Sessions
) -> str:
    """The seeded user with a verified address and one stored copy."""
    made = await create(client, app, seeded.user)
    async with session_factory() as db:
        await db.execute(
            update(User)
            .where(User.id == seeded.user.id)
            .values(email_normalized="member@example.org", email_verified=True)
        )
        await db.commit()
    key_id: str = made["id"]
    return key_id


async def test_linking_by_email_deletes_the_copies(
    app: FastAPI, client: httpx.AsyncClient, seeded: Seeded, session_factory: Sessions
) -> None:
    key_id = await keyed_user(client, app, seeded, session_factory)

    async with session_factory() as db:
        linked = await link_by_email(
            db,
            issuer=NEW_ISSUER,
            subject="new-subject",
            email="member@example.org",
            email_verified=True,
        )
        assert linked is not None
        await db.commit()

    assert await copy_of(session_factory, key_id) is None


@pytest.mark.parametrize("had_identity", [False, True], ids=["added", "re-pointed"])
async def test_binding_a_bundled_login_deletes_the_copies_only_when_it_binds(
    app: FastAPI,
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Sessions,
    tmp_path: Path,
    had_identity: bool,
) -> None:
    provider, _ = await _bundled_provider(session_factory, tmp_path)
    async with session_factory() as db:
        db.add(
            DirectoryEntry(
                provider_id=provider.id,
                external_id="mem",
                username="mem",
                email="member@example.org",
                user_id=seeded.user.id,
            )
        )
        if had_identity:
            db.add(UserIdentity(user_id=seeded.user.id, issuer=NEW_ISSUER, subject="lost"))
        await db.commit()

    async def sign_in_as(subject: str) -> None:
        async with session_factory() as db:
            await bind_bundled_login(
                db,
                provider,
                issuer=NEW_ISSUER,
                subject=subject,
                preferred_username="mem",
                email="member@example.org",
                email_verified=True,
            )
            await db.commit()

    key_id = await keyed_user(client, app, seeded, session_factory)

    await sign_in_as("new-subject")

    assert await copy_of(session_factory, key_id) is None

    # The same identity again is an ordinary sign-in: nothing is attached.
    kept = (await create(client, app, seeded.user))["id"]
    await sign_in_as("new-subject")
    assert await copy_of(session_factory, kept)
