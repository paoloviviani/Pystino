"""`POST /api/me/password`: a user changes their own bundled-Authelia password.

Everything goes through the real session cookie, never a dependency override,
because the interesting part of `sign_out_others` is which cookies still work
afterwards.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from argon2 import PasswordHasher
from conftest import Seeded
from fastapi import FastAPI
from gateway.directory.authelia_users import UsersFile, UsersFileLockedError
from gateway.models import (
    ApiKey,
    DirectoryEntry,
    IdentityEvent,
    IdentityEventAction,
    IdentityProvider,
    User,
)
from gateway.oidc import issue_session_token
from gateway.routers import me as me_router
from gateway.routers.me import is_lock_not_available, own_row_lock
from gateway.types import utcnow
from sqlalchemy import select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_bundled_users_admin import _bundled_provider

OLD = "old password 123"
NEW = "new password 456"
SHA512_CRYPT_OF_HORSE = (
    "$6$saltstring$dBHc6z5hpSlx63LLGnlt2xpSGH7T2QL7PJTCjPwajfWh/K10OPeGyl0Oe5VoIANbBgC0gNnRFVE."
    "3uO/lesxj/"
)


def cookie_for(app: FastAPI, user_id: uuid.UUID) -> dict[str, str]:
    token = issue_session_token(
        user_id,
        secret=app.state.settings.session_secret.get_secret_value(),
        ttl_seconds=3600,
    )
    return {"cookie": f"gw_session={token}"}


async def setup(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    seeded: Seeded,
    *,
    digest: str | None = None,
    disabled: bool = False,
    login: str = "mem",
    user_id: uuid.UUID | None = None,
    bind: bool = True,
) -> tuple[IdentityProvider, Path]:
    """A bundled provider whose file holds `login`, bound to the seeded user."""
    provider, path = await _bundled_provider(session_factory, tmp_path)
    data = yaml.safe_load(path.read_text())
    data["users"][login] = {
        "disabled": disabled,
        "displayname": "Member",
        "password": digest or PasswordHasher().hash(OLD),
        "email": "member@example.org",
        "groups": ["users"],
    }
    path.write_text(yaml.safe_dump(data))
    if bind:
        async with session_factory() as db:
            db.add(
                DirectoryEntry(
                    provider_id=provider.id, external_id=login, user_id=user_id or seeded.user.id
                )
            )
            await db.commit()
    return provider, path


def stored(path: Path, login: str = "mem") -> str:
    return str(yaml.safe_load(path.read_text())["users"][login]["password"])


async def change(
    client: httpx.AsyncClient,
    app: FastAPI,
    seeded: Seeded,
    *,
    current: str = OLD,
    new: str = NEW,
    **extra: Any,
) -> httpx.Response:
    return await client.post(
        "/api/me/password",
        json={"current_password": current, "new_password": new, **extra},
        headers=cookie_for(app, seeded.user.id),
    )


async def events(
    session_factory: async_sessionmaker[AsyncSession], user_id: uuid.UUID
) -> list[IdentityEvent]:
    async with session_factory() as db:
        return list(
            (await db.execute(select(IdentityEvent).where(IdentityEvent.target_user_id == user_id)))
            .scalars()
            .all()
        )


class TestChange:
    async def test_an_argon2_entry_gets_the_new_password(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        _, path = await setup(session_factory, tmp_path, seeded)
        response = await change(client, app, seeded)
        assert response.status_code == 204, response.text
        assert PasswordHasher().verify(stored(path), NEW)
        assert "set-cookie" not in response.headers

        [event] = await events(session_factory, seeded.user.id)
        assert event.action == IdentityEventAction.PASSWORD_CHANGE
        assert event.actor_user_id == seeded.user.id
        assert event.actor_label == event.target_label == "member@example.org"
        assert event.detail == {"sign_out_others": False}

    async def test_a_sha512_crypt_entry_the_kit_wrote_is_checked_and_replaced(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        _, path = await setup(session_factory, tmp_path, seeded, digest=SHA512_CRYPT_OF_HORSE)
        response = await change(client, app, seeded, current="correct horse battery")
        assert response.status_code == 204, response.text
        assert stored(path).startswith("$argon2id$")

    async def test_a_wrong_current_password_is_400_and_writes_nothing(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        _, path = await setup(session_factory, tmp_path, seeded)
        before = path.read_text()
        response = await change(client, app, seeded, current="not it at all")
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "wrong_password"
        assert path.read_text() == before

        [event] = await events(session_factory, seeded.user.id)
        assert event.action == IdentityEventAction.PASSWORD_CHANGE_FAILED
        assert event.detail == {}

    async def test_no_password_reaches_an_audit_row_or_a_response(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        _, path = await setup(session_factory, tmp_path, seeded)
        wrong = await change(client, app, seeded, current="guessed-secret-1")

        def read_only(*_: object) -> None:
            raise OSError("read-only")

        with monkeypatch.context() as patch:
            patch.setattr(UsersFile, "_save", read_only)
            unwritable = await change(client, app, seeded)
        assert unwritable.status_code == 503, unwritable.text

        async def broken(*_: object, **__: object) -> None:
            raise RuntimeError("revocation broke")

        monkeypatch.setattr(me_router, "revoke_sessions_and_credentials", broken)
        right = await change(client, app, seeded, sign_out_others=True)
        assert right.status_code == 503, right.text
        assert PasswordHasher().verify(stored(path), NEW)
        rows = await events(session_factory, seeded.user.id)
        dump = " ".join(
            f"{r.actor_label} {r.target_label} {r.detail} {r.reason} {r.subject}" for r in rows
        )
        for secret in ("guessed-secret-1", OLD, NEW):
            assert secret not in dump
            assert secret not in wrong.text + unwritable.text + right.text
            assert secret not in caplog.text


class TestAttemptLimit:
    async def test_after_five_wrong_ones_even_the_right_one_is_refused(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        _, path = await setup(session_factory, tmp_path, seeded)
        before = path.read_text()
        for _ in range(5):
            response = await change(client, app, seeded, current="not it at all")
            assert response.status_code == 400, response.text
        for current in ("not it at all", OLD):
            response = await change(client, app, seeded, current=current)
            assert response.status_code == 429, response.text
            assert "later" in response.json()["error"]["message"]
        assert path.read_text() == before
        assert len(await events(session_factory, seeded.user.id)) == 5

    async def test_wrong_ones_older_than_the_window_no_longer_count(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        await setup(session_factory, tmp_path, seeded)
        # Written with their age: the table is append-only, so they cannot be aged later.
        async with session_factory() as db:
            for _ in range(5):
                db.add(
                    IdentityEvent(
                        actor_type="user",
                        action=IdentityEventAction.PASSWORD_CHANGE_FAILED,
                        target_user_id=seeded.user.id,
                        at=utcnow() - timedelta(minutes=16),
                    )
                )
            await db.commit()
        response = await change(client, app, seeded)
        assert response.status_code == 204, response.text

    def test_the_row_lock_does_not_wait_and_leaves_usage_inserts_alone(self) -> None:
        sql = str(own_row_lock(uuid.uuid4()).compile(dialect=postgresql.dialect()))
        assert sql.endswith("FOR NO KEY UPDATE OF users NOWAIT")

    def test_only_lock_not_available_reads_as_a_busy_row(self) -> None:
        class Driver(Exception):
            def __init__(self, sqlstate: str) -> None:
                self.sqlstate = sqlstate

        assert is_lock_not_available(DBAPIError("", {}, Driver("55P03")))
        assert not is_lock_not_available(DBAPIError("", {}, Driver("57014")))
        assert not is_lock_not_available(DBAPIError("", {}, Exception()))

    @pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="row locks need PostgreSQL")
    async def test_an_attempt_while_another_holds_the_row_is_429(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        await setup(session_factory, tmp_path, seeded)
        async with session_factory() as holder:
            await holder.execute(own_row_lock(seeded.user.id))
            response = await change(client, app, seeded)
            assert response.status_code == 429, response.text
        response = await change(client, app, seeded)
        assert response.status_code == 204, response.text

    async def test_a_busy_row_says_that_something_else_is_changing_the_account(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """SQLite has no row locks, so the database's refusal is stood in for.
        Any transaction may hold the row, not only another password change."""
        await setup(session_factory, tmp_path, seeded)
        monkeypatch.setattr(me_router, "own_row_lock", lambda _: text("SELECT * FROM nowhere"))
        monkeypatch.setattr(me_router, "is_lock_not_available", lambda _: True)
        response = await change(client, app, seeded)
        assert response.status_code == 429, response.text
        assert response.json()["error"]["message"] == (
            "Another change to this account is in progress. Try again in a moment."
        )

    @pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="row locks need PostgreSQL")
    async def test_parallel_guesses_cannot_all_pass_the_count(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        await setup(session_factory, tmp_path, seeded)
        responses = await asyncio.gather(
            *(change(client, app, seeded, current="not it at all") for _ in range(12))
        )
        assert {r.status_code for r in responses} <= {400, 429}
        verified = sum(r.status_code == 400 for r in responses)
        assert verified <= 5
        assert len(await events(session_factory, seeded.user.id)) == verified


class TestWhoseLogin:
    async def test_no_bundled_login_is_404(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        await setup(session_factory, tmp_path, seeded, bind=False)
        response = await change(client, app, seeded)
        assert response.status_code == 404, response.text

    async def test_an_external_provider_is_404(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        provider, path = await setup(session_factory, tmp_path, seeded)
        async with session_factory() as db:
            row = await db.get(IdentityProvider, provider.id)
            assert row is not None
            row.kind = "generic"
            await db.commit()
        before = path.read_text()
        response = await change(client, app, seeded)
        assert response.status_code == 404, response.text
        assert path.read_text() == before

    async def test_a_username_matching_someone_elses_login_gives_nothing(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        """`users.username` is editable by an administrator; only the bound
        directory entry says which login is whose."""
        async with session_factory() as db:
            other = User(issuer="https://idp.test", subject="other", email="o@example.org")
            db.add(other)
            row = await db.get(User, seeded.user.id)
            assert row is not None
            row.username = "mem"
            await db.commit()
        _, path = await setup(session_factory, tmp_path, seeded, user_id=other.id)
        before = path.read_text()
        response = await change(client, app, seeded)
        assert response.status_code == 404, response.text
        assert path.read_text() == before

    async def test_me_reports_the_bound_login_or_null(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        headers = cookie_for(app, seeded.user.id)
        response = await client.get("/api/me", headers=headers)
        assert response.json()["bundled_login"] is None
        await setup(session_factory, tmp_path, seeded)
        response = await client.get("/api/me", headers=headers)
        assert response.json()["bundled_login"] == "mem"


class TestRefusals:
    @pytest.mark.parametrize(
        ("current", "new"),
        [
            (OLD, "nine char"),
            (OLD, "x" * 257),
            ("x" * 1025, NEW),
            (OLD, OLD),
            (OLD, "lone \ud800 surrogate"),
        ],
        ids=["short", "long", "current-too-long", "same", "not-utf8"],
    )
    async def test_a_new_password_that_will_not_do_is_400_before_any_attempt(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
        current: str,
        new: str,
    ) -> None:
        _, path = await setup(session_factory, tmp_path, seeded)
        before = path.read_text()
        # `content=`, not `json=`: httpx cannot encode a lone surrogate itself.
        response = await client.post(
            "/api/me/password",
            content=json.dumps({"current_password": current, "new_password": new}),
            headers={**cookie_for(app, seeded.user.id), "content-type": "application/json"},
        )
        assert response.status_code == 400, response.text
        assert new not in response.text if new.isascii() else True
        assert path.read_text() == before
        assert await events(session_factory, seeded.user.id) == []

    async def test_a_body_of_the_wrong_shape_is_not_echoed(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
    ) -> None:
        response = await client.post(
            "/api/me/password",
            json={"current_password": ["hunter2-secret"], "new_password": {"a": "hunter3-secret"}},
            headers=cookie_for(app, seeded.user.id),
        )
        assert response.status_code == 400, response.text
        assert "hunter" not in response.text

    async def test_a_disabled_login_is_refused(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        _, path = await setup(session_factory, tmp_path, seeded, disabled=True)
        before = path.read_text()
        response = await change(client, app, seeded)
        assert response.status_code == 400, response.text
        assert path.read_text() == before

    async def test_a_digest_that_cannot_be_checked_points_to_reset_password(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        await setup(session_factory, tmp_path, seeded, digest="$plaintext$abc")
        response = await change(client, app, seeded)
        assert response.status_code == 400, response.text
        assert "Reset password" in response.json()["error"]["message"]

    @pytest.mark.parametrize("failure", [UsersFileLockedError("busy"), OSError("read-only")])
    async def test_a_file_that_cannot_be_written_is_503(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        failure: Exception,
    ) -> None:
        await setup(session_factory, tmp_path, seeded)

        def fail(*_: object) -> None:
            raise failure

        monkeypatch.setattr(UsersFile, "change_password", fail)
        response = await change(client, app, seeded)
        assert response.status_code == 503, response.text
        assert await events(session_factory, seeded.user.id) == []


class TestSignOutOthers:
    async def test_the_old_cookie_stops_working_and_the_new_one_works(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        await setup(session_factory, tmp_path, seeded)
        async with session_factory() as db:
            db.add(
                ApiKey(
                    user_id=seeded.user.id,
                    prefix="gwk_minted",
                    key_hash="h",
                    name="minted",
                    minted_by="chat",
                )
            )
            await db.commit()
        # Same whole second as the change, most of the time: the case a stamp
        # truncated to the second would let through.
        old = cookie_for(app, seeded.user.id)

        response = await client.post(
            "/api/me/password",
            json={"current_password": OLD, "new_password": NEW, "sign_out_others": True},
            headers=old,
        )
        assert response.status_code == 204, response.text
        fresh = response.cookies["gw_session"]
        client.cookies.clear()

        assert (await client.get("/api/me/limits", headers=old)).status_code == 401
        new = {"cookie": f"gw_session={fresh}"}
        assert (await client.get("/api/me/limits", headers=new)).status_code == 200

        async with session_factory() as db:
            keys = (await db.execute(select(ApiKey.name))).scalars().all()
        assert "minted" not in keys and len(keys) == 1
        rows = {e.action: e for e in await events(session_factory, seeded.user.id)}
        assert set(rows) == {
            IdentityEventAction.PASSWORD_CHANGE,
            IdentityEventAction.SESSIONS_REVOKE,
        }
        assert rows[IdentityEventAction.SESSIONS_REVOKE].actor_user_id == seeded.user.id
        assert rows[IdentityEventAction.PASSWORD_CHANGE].detail == {"sign_out_others": True}

    async def test_without_the_flag_other_sessions_keep_working(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        await setup(session_factory, tmp_path, seeded)
        old = cookie_for(app, seeded.user.id)
        response = await change(client, app, seeded)
        assert response.status_code == 204, response.text
        assert "set-cookie" not in response.headers
        assert (await client.get("/api/me/limits", headers=old)).status_code == 200


class TestAfterTheFileIsWritten:
    """The password has changed by now: the answer must not say otherwise, and
    the audit row must not depend on what follows."""

    @staticmethod
    def break_(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
        real = getattr(me_router, name)

        async def broken(*args: Any, **kwargs: Any) -> None:
            # The audit's own recorder also writes the failed attempts.
            if kwargs.get("action", IdentityEventAction.PASSWORD_CHANGE) != (
                IdentityEventAction.PASSWORD_CHANGE
            ):
                return await real(*args, **kwargs)
            raise RuntimeError("the database went away")

        monkeypatch.setattr(me_router, name, broken)

    @pytest.mark.parametrize("name", ["_next_second", "revoke_sessions_and_credentials"])
    async def test_a_failed_sign_out_is_audited_and_says_what_happened(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        name: str,
    ) -> None:
        _, path = await setup(session_factory, tmp_path, seeded)
        self.break_(monkeypatch, name)

        response = await change(client, app, seeded, sign_out_others=True)

        assert response.status_code == 503, response.text
        assert response.json()["error"]["code"] == "sessions_not_ended"
        assert response.json()["error"]["message"] == (
            "Your password was changed, but your other sessions could not be ended. "
            "To try again, change it once more."
        )
        assert "set-cookie" not in response.headers
        assert PasswordHasher().verify(stored(path), NEW)
        [event] = await events(session_factory, seeded.user.id)
        assert event.action == IdentityEventAction.PASSWORD_CHANGE
        assert "the database went away" in caplog.text

    @pytest.mark.parametrize(("sign_out", "status"), [(True, 503), (False, 204)])
    async def test_a_lost_audit_row_does_not_say_the_change_failed(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        sign_out: bool,
        status: int,
    ) -> None:
        _, path = await setup(session_factory, tmp_path, seeded)
        self.break_(monkeypatch, "record_event")

        response = await change(client, app, seeded, sign_out_others=sign_out)

        assert response.status_code == status, response.text
        if sign_out:
            assert response.json()["error"]["code"] == "sessions_not_ended"
        assert PasswordHasher().verify(stored(path), NEW)
        assert "the database went away" in caplog.text
