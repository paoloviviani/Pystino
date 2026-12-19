"""Quotas a user sets on themselves or on their own keys (ADR 0148)."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import httpx
from conftest import FakeUpstream, Seeded
from gateway.models import ApiKey, LimitMetric, LimitRule, LimitScope, User
from gateway.oidc import issue_session_token
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_chat_completions import basic_request

COMPLETION = {
    "id": "c1",
    "object": "chat.completion",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
    "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
}


def cookie(user_id: uuid.UUID, app: Any) -> dict[str, str]:
    token = issue_session_token(
        user_id,
        secret=app.state.settings.session_secret.get_secret_value(),
        ttl_seconds=3600,
    )
    return {"cookie": f"gw_session={token}"}


def body(**extra: Any) -> dict[str, Any]:
    return {"metric": "requests", "window_seconds": 3600, "limit_value": "2", **extra}


async def admin_rule(
    factory: async_sessionmaker[AsyncSession], scope: LimitScope, scope_id: uuid.UUID | None
) -> uuid.UUID:
    async with factory() as db:
        rule = LimitRule(
            name="admin",
            scope=scope,
            scope_id=scope_id,
            metric=LimitMetric.REQUESTS,
            window_seconds=3600,
            limit_value=Decimal("5"),
        )
        db.add(rule)
        await db.commit()
        return rule.id


class TestCreate:
    async def test_a_user_limits_themselves(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded
    ) -> None:
        r = await client.post(
            "/api/me/limits", json=body(name="mine"), headers=cookie(seeded.user.id, app)
        )
        assert r.status_code == 201, r.text
        data = r.json()
        assert data["scope"] == "user"
        assert data["scope_id"] == str(seeded.user.id)
        assert data["self_imposed"] is True
        listing = await client.get("/api/me/limits", headers=cookie(seeded.user.id, app))
        mine = [x for x in listing.json()["items"] if x["name"] == "mine"]
        assert mine and mine[0]["self_imposed"] is True

    async def test_it_refuses_requests_over_the_users_own_limit(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: FakeUpstream,
    ) -> None:
        r = await client.post(
            "/api/me/limits", json=body(limit_value="1"), headers=cookie(seeded.user.id, app)
        )
        assert r.status_code == 201, r.text
        codes = []
        for _ in range(2):
            fake_upstream.set_json(COMPLETION)
            resp = await client.post(
                "/v1/chat/completions", json=basic_request(), headers=seeded.auth
            )
            codes.append(resp.status_code)
        assert codes == [200, 429]

    async def test_a_key_limit_binds_that_key_only(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: FakeUpstream,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        r = await client.post(
            "/api/me/limits",
            json=body(limit_value="1", api_key_id=str(seeded.api_key.id)),
            headers=cookie(seeded.user.id, app),
        )
        assert r.status_code == 201, r.text
        assert r.json()["scope"] == "api_key"
        codes = []
        for _ in range(2):
            fake_upstream.set_json(COMPLETION)
            resp = await client.post(
                "/v1/chat/completions", json=basic_request(), headers=seeded.auth
            )
            codes.append(resp.status_code)
        assert codes == [200, 429]
        keys = await client.get(
            f"/api/me/keys/{seeded.api_key.id}/limits", headers=cookie(seeded.user.id, app)
        )
        assert [x["self_imposed"] for x in keys.json()["items"]] == [True]

    async def test_someone_elses_key_is_refused(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as db:
            other = User(issuer="https://idp.test", subject="other")
            db.add(other)
            await db.commit()
            key = ApiKey(user_id=other.id, prefix="x", key_hash="h" * 64, name="k")
            db.add(key)
            await db.commit()
            key_id = key.id
        r = await client.post(
            "/api/me/limits",
            json=body(api_key_id=str(key_id)),
            headers=cookie(seeded.user.id, app),
        )
        assert r.status_code in (403, 404)
        listing = await client.get(
            f"/api/me/keys/{key_id}/limits", headers=cookie(seeded.user.id, app)
        )
        assert listing.status_code in (403, 404)

    async def test_the_body_cannot_widen_the_scope(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded
    ) -> None:
        r = await client.post(
            "/api/me/limits",
            json=body(scope="global", applies_to="each_user", overrides_each_user=True),
            headers=cookie(seeded.user.id, app),
        )
        assert r.status_code == 201, r.text
        data = r.json()
        assert data["scope"] == "user"
        assert data["applies_to"] == "aggregate"
        assert data["overrides_each_user"] is False

    async def test_a_model_can_be_named(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded
    ) -> None:
        r = await client.post(
            "/api/me/limits",
            json=body(model_name=seeded.model.name),
            headers=cookie(seeded.user.id, app),
        )
        assert r.status_code == 201, r.text
        assert r.json()["model_name"] == seeded.model.name
        missing = await client.post(
            "/api/me/limits",
            json=body(model_name="no-such-model"),
            headers=cookie(seeded.user.id, app),
        )
        assert missing.status_code == 404

    async def test_a_duplicate_is_a_conflict(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded
    ) -> None:
        headers = cookie(seeded.user.id, app)
        assert (
            await client.post("/api/me/limits", json=body(), headers=headers)
        ).status_code == 201
        assert (
            await client.post("/api/me/limits", json=body(), headers=headers)
        ).status_code == 409

    async def test_the_number_of_own_rules_is_bounded(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded
    ) -> None:
        headers = cookie(seeded.user.id, app)
        for n in range(20):
            r = await client.post(
                "/api/me/limits", json=body(window_seconds=60 + n), headers=headers
            )
            assert r.status_code == 201, r.text
        r = await client.post("/api/me/limits", json=body(window_seconds=9999), headers=headers)
        assert r.status_code == 422

    async def test_a_window_is_needed(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded
    ) -> None:
        r = await client.post(
            "/api/me/limits",
            json={"metric": "requests", "limit_value": "1"},
            headers=cookie(seeded.user.id, app),
        )
        assert r.status_code == 400

    async def test_needs_a_session(self, client: httpx.AsyncClient, seeded: Seeded) -> None:
        r = await client.post("/api/me/limits", json=body())
        assert r.status_code == 401


class TestTightenOnly:
    async def test_a_self_rule_above_the_admin_ceiling_never_loosens_it(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: FakeUpstream,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        await admin_rule(session_factory, LimitScope.USER, seeded.user.id)
        # The same metric and window as the admin's rule, but a higher value.
        r = await client.post(
            "/api/me/limits", json=body(limit_value="1000"), headers=cookie(seeded.user.id, app)
        )
        assert r.status_code == 201, r.text
        codes = []
        for _ in range(6):
            fake_upstream.set_json(COMPLETION)
            resp = await client.post(
                "/v1/chat/completions", json=basic_request(), headers=seeded.auth
            )
            codes.append(resp.status_code)
        assert codes == [200] * 5 + [429]

    async def test_a_user_cannot_touch_an_admin_rule(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        rule_id = await admin_rule(session_factory, LimitScope.USER, seeded.user.id)
        headers = cookie(seeded.user.id, app)
        assert (
            await client.patch(
                f"/api/me/limits/{rule_id}", json={"limit_value": "999"}, headers=headers
            )
        ).status_code == 404
        assert (
            await client.delete(f"/api/me/limits/{rule_id}", headers=headers)
        ).status_code == 404
        async with session_factory() as db:
            kept = (await db.execute(select(LimitRule).where(LimitRule.id == rule_id))).scalar_one()
            assert kept.limit_value == Decimal("5")


class TestChange:
    async def test_patch_and_delete_own_rule(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded
    ) -> None:
        headers = cookie(seeded.user.id, app)
        created = (await client.post("/api/me/limits", json=body(), headers=headers)).json()
        patched = await client.patch(
            f"/api/me/limits/{created['id']}", json={"limit_value": "7"}, headers=headers
        )
        assert patched.status_code == 200, patched.text
        assert Decimal(patched.json()["limit_value"]) == Decimal("7")
        # A user cannot switch their own rule off (it would vanish from their list).
        again = await client.patch(
            f"/api/me/limits/{created['id']}", json={"is_active": False}, headers=headers
        )
        assert again.json()["is_active"] is True
        deleted = await client.delete(f"/api/me/limits/{created['id']}", headers=headers)
        assert deleted.status_code == 204
        again = await client.delete(f"/api/me/limits/{created['id']}", headers=headers)
        assert again.status_code == 404

    async def test_another_users_rule_is_a_404(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as db:
            other = User(issuer="https://idp.test", subject="other2")
            db.add(other)
            await db.commit()
            rule = LimitRule(
                scope=LimitScope.USER,
                scope_id=other.id,
                metric=LimitMetric.REQUESTS,
                window_seconds=60,
                limit_value=Decimal("1"),
                self_imposed=True,
            )
            db.add(rule)
            await db.commit()
        created = {"id": str(rule.id)}
        r = await client.delete(
            f"/api/me/limits/{created['id']}", headers=cookie(seeded.user.id, app)
        )
        assert r.status_code == 404


class TestCleanup:
    async def test_deleting_a_key_removes_its_self_rules_only(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        headers = cookie(seeded.user.id, app)
        await client.post(
            "/api/me/limits", json=body(api_key_id=str(seeded.api_key.id)), headers=headers
        )
        await client.post("/api/me/limits", json=body(), headers=headers)
        r = await client.delete(f"/api/me/keys/{seeded.api_key.id}/permanent", headers=headers)
        assert r.status_code == 204
        async with session_factory() as db:
            scopes = (await db.execute(select(LimitRule.scope))).scalars().all()
        assert list(scopes) == [LimitScope.USER]
