"""A session cut-off is not undone by the bundled provider's own SSO session.

After "Sign out everywhere else" (or a disable and re-enable) the signed-out
browser still holds Authelia's SSO cookie, so `/auth/login` would get a code
without anybody typing a password. The ID token's `auth_time` says when the
password was last given, and the callback asks again when that is too old.

The real `/auth/login` and `/auth/callback` routes and real ID token
validation; only the token endpoint is stood in for.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from conftest import make_token, seed_identity_provider
from fastapi import FastAPI
from gateway.models import User
from joserfc.jwk import RSAKey
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

#: The second the sessions were cut off, with a fraction of one on top: what
#: `auth_time` is compared with is the whole second.
CUT_SECOND = 1_700_000_000
CUT = datetime.fromtimestamp(CUT_SECOND + 0.75, tz=UTC)


class Browser:
    def __init__(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        key: RSAKey,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.app, self.client, self.key, self.monkeypatch = app, client, key, monkeypatch

    async def start(self, next_path: str = "/console/keys") -> httpx.Response:
        return await self.client.get("/auth/login", params={"next": next_path})

    async def finish(self, started: httpx.Response, **claims: Any) -> httpx.Response:
        """Come back from the provider as the login in `started` asked to."""
        query = parse_qs(urlsplit(started.headers["location"]).query)
        token = make_token(self.key, aud="llm-gateway", nonce=query["nonce"][0], **claims)

        async def exchange(code: str, code_verifier: str) -> dict[str, Any]:
            return {"id_token": token}

        for stub in self.app.state.oidc_providers._clients.values():
            self.monkeypatch.setattr(stub, "exchange_code", exchange)
        flow = started.cookies["gw_login"]
        self.client.cookies.clear()
        return await self.client.get(
            "/auth/callback/default",
            params={"code": "c", "state": query["state"][0]},
            headers={"cookie": f"gw_login={flow}"},
        )


async def bundled(
    app: FastAPI,
    client: httpx.AsyncClient,
    key: RSAKey,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    *,
    kind: str = "authelia",
    cut: datetime | None = CUT,
) -> Browser:
    """A provider of `kind` and a user who has signed in once, then had their
    sessions cut off at `cut`."""
    await seed_identity_provider(app, session_factory, key, kind=kind)
    app.state.console_mounted = True
    browser = Browser(app, client, key, monkeypatch)
    first = await browser.finish(await browser.start())
    assert first.status_code == 303, first.text
    async with session_factory() as db:
        user = (await db.execute(select(User).where(User.subject == "subject-1"))).scalar_one()
        user.sessions_valid_after = cut
        await db.commit()
    return browser


def params(response: httpx.Response) -> dict[str, list[str]]:
    return parse_qs(urlsplit(response.headers["location"]).query)


def has_session(response: httpx.Response) -> bool:
    return "gw_session" in response.cookies


async def test_an_old_auth_time_asks_for_the_password_again(
    app: FastAPI,
    client: httpx.AsyncClient,
    signing_key: RSAKey,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browser = await bundled(app, client, signing_key, session_factory, monkeypatch)
    started = await browser.start()
    assert "prompt" not in params(started)

    response = await browser.finish(started, auth_time=CUT_SECOND - 1)

    assert response.status_code == 302, response.text
    assert not has_session(response)
    again = params(response)
    assert again["prompt"] == ["login"]
    # Authelia loops on max_age=0.
    assert "max_age" not in again
    before = params(started)
    for fresh in ("state", "nonce", "code_challenge"):
        assert again[fresh] != before[fresh]
    assert response.cookies["gw_login"] != started.cookies["gw_login"]

    # Having typed it, they land where they were going.
    done = await browser.finish(response, auth_time=CUT_SECOND + 30)
    assert done.status_code == 303, done.text
    assert done.headers["location"] == "/console/keys"
    assert has_session(done)


async def test_a_forced_attempt_that_is_still_old_is_refused_not_repeated(
    app: FastAPI,
    client: httpx.AsyncClient,
    signing_key: RSAKey,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browser = await bundled(app, client, signing_key, session_factory, monkeypatch)
    forced = await browser.finish(await browser.start(), auth_time=CUT_SECOND - 1)

    response = await browser.finish(forced, auth_time=CUT_SECOND - 1)

    assert response.status_code == 400, response.text
    assert "password" in response.json()["error"]["message"]
    assert "location" not in response.headers
    assert not has_session(response)


@pytest.mark.parametrize(
    "claims",
    [{"auth_time": CUT_SECOND}, {"auth_time": CUT_SECOND + 5}, {}],
    ids=["same-second", "newer", "absent"],
)
async def test_a_login_new_enough_or_without_auth_time_is_let_in(
    app: FastAPI,
    client: httpx.AsyncClient,
    signing_key: RSAKey,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    claims: dict[str, int],
) -> None:
    browser = await bundled(app, client, signing_key, session_factory, monkeypatch)
    response = await browser.finish(await browser.start(), **claims)
    assert response.status_code == 303, response.text
    assert has_session(response)


@pytest.mark.parametrize(
    ("kind", "cut"), [("generic", CUT), ("authelia", None)], ids=["external", "never-cut-off"]
)
async def test_an_old_auth_time_is_accepted_elsewhere(
    app: FastAPI,
    client: httpx.AsyncClient,
    signing_key: RSAKey,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    cut: datetime | None,
) -> None:
    browser = await bundled(
        app, client, signing_key, session_factory, monkeypatch, kind=kind, cut=cut
    )
    response = await browser.finish(await browser.start(), auth_time=CUT_SECOND - 1)
    assert response.status_code == 303, response.text
    assert has_session(response)
