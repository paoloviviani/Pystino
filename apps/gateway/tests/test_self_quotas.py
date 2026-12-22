"""Quotas a user sets on themselves or on their own keys (ADR 0148)."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import httpx
from conftest import FakeUpstream, Seeded
from gateway.models import (
    ApiKey,
    Group,
    GroupModelAccess,
    LimitMetric,
    LimitRule,
    LimitScope,
    Membership,
    MembershipSource,
    ModelDef,
    ModelRouteTarget,
    User,
)
from gateway.oidc import issue_session_token
from gateway.plugins.base import ProviderKind
from helpers import completion_body
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_chat_completions import basic_request
from test_quota_provider import make_model, make_provider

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


async def granted_provider(
    db: AsyncSession, group_id: uuid.UUID, name: str, kind: ProviderKind | None = None
) -> uuid.UUID:
    """A provider with one model, ``<name>-model``, granted to the group."""
    provider = await make_provider(db, name)
    if kind is not None:
        provider.kind = kind
    model = await make_model(db, provider, f"{name}-model")
    db.add(GroupModelAccess(group_id=group_id, model_id=model.id))
    return provider.id


class TestProviders:
    async def test_lists_only_providers_the_user_may_limit(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as db:
            # Granted through a group that is not the default one.
            other_group = Group(name="second")
            db.add(other_group)
            await db.flush()
            db.add(
                Membership(
                    user_id=seeded.user.id,
                    group_id=other_group.id,
                    source=MembershipSource.OIDC,
                )
            )
            second = await granted_provider(db, other_group.id, "Alpha")
            disabled = Group(name="disabled", is_active=False)
            db.add(disabled)
            await db.flush()
            db.add(
                Membership(
                    user_id=seeded.user.id, group_id=disabled.id, source=MembershipSource.OIDC
                )
            )
            await granted_provider(db, disabled.id, "through-disabled-group")
            await granted_provider(db, seeded.group.id, "searcher", ProviderKind.SEARCH)
            await granted_provider(db, seeded.group.id, "extractor", ProviderKind.INTERNAL)
            ungranted = await make_provider(db, "ungranted")
            await make_model(db, ungranted, "ungranted-model")
            own = await make_provider(db, "mine")
            own.owner_kind, own.owner_id = "user", seeded.user.id
            private = await make_model(db, own, "private-model")
            private.owner_kind, private.owner_id = "user", seeded.user.id
            behind = await make_provider(db, "behind-alias")
            target = await make_model(db, behind, "target-model")
            alias = ModelDef(
                name="fast",
                provider_id=None,
                upstream_model=None,
                is_alias=True,
                is_active=True,
                route_rule="first_available",
            )
            db.add(alias)
            await db.flush()
            db.add(
                ModelRouteTarget(alias_id=alias.id, target_model_id=target.id, position=0, weight=1)
            )
            db.add(GroupModelAccess(group_id=seeded.group.id, model_id=alias.id))
            await db.commit()
        r = await client.get("/api/me/limits/providers", headers=cookie(seeded.user.id, app))
        assert r.status_code == 200, r.text
        assert r.json() == {
            "items": [
                {"id": str(second), "name": "Alpha"},
                {"id": str(seeded.provider.id), "name": "fake"},
            ]
        }

    async def test_the_list_needs_a_session(
        self, client: httpx.AsyncClient, seeded: Seeded
    ) -> None:
        r = await client.get("/api/me/limits/providers")
        assert r.status_code == 401

    async def test_a_listed_provider_can_be_limited(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded
    ) -> None:
        headers = cookie(seeded.user.id, app)
        r = await client.post(
            "/api/me/limits", json=body(provider_id=str(seeded.provider.id)), headers=headers
        )
        assert r.status_code == 201, r.text
        assert r.json()["provider_name"] == "fake"
        listing = await client.get("/api/me/limits", headers=headers)
        assert [x["provider_name"] for x in listing.json()["items"]] == ["fake"]

    async def test_an_unlisted_provider_answers_as_an_unknown_one(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as db:
            ungranted = await make_provider(db, "ungranted")
            await make_model(db, ungranted, "ungranted-model")
            await db.commit()
        for provider_id in (ungranted.id, uuid.uuid4()):
            r = await client.post(
                "/api/me/limits",
                json=body(provider_id=str(provider_id)),
                headers=cookie(seeded.user.id, app),
            )
            assert r.status_code == 404, r.text
            assert r.json()["error"]["message"] == f"No provider with id {provider_id}."

    async def test_a_provider_limit_covers_every_model_of_the_provider(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: FakeUpstream,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as db:
            sibling = await make_model(db, seeded.provider, "sibling-model")
            db.add(GroupModelAccess(group_id=seeded.group.id, model_id=sibling.id))
            await granted_provider(db, seeded.group.id, "elsewhere")
            await db.commit()
        r = await client.post(
            "/api/me/limits",
            json=body(limit_value="1", provider_id=str(seeded.provider.id)),
            headers=cookie(seeded.user.id, app),
        )
        assert r.status_code == 201, r.text

        async def send(**extra: Any) -> httpx.Response:
            fake_upstream.set_json(completion_body())
            return await client.post(
                "/v1/chat/completions", json=basic_request(**extra), headers=seeded.auth
            )

        assert (await send()).status_code == 200
        for extra in ({"model": "sibling-model"}, {"model": "sibling-model", "stream": True}):
            refused = await send(**extra)
            assert refused.status_code == 429, refused.text
            assert "on fake exceeded" in refused.json()["error"]["message"]
        assert (await send(model="elsewhere-model")).status_code == 200
