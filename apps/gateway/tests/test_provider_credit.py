"""A provider that answers "no credit" is marked, skipped by aliases, shown and announced.

The error the caller gets is the provider's own and never changes; everything
here observes it.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import FakeUpstream, Seeded
from gateway import provider_credit
from gateway.config import Settings
from gateway.models import (
    GroupModelAccess,
    ModelDef,
    ModelPrice,
    ModelRouteTarget,
    Provider,
    UsageRecord,
    UsageStatus,
    User,
)
from gateway.provider_credit import CreditNotifier, is_billing_refusal
from gateway.secrets import SecretBox
from gateway.types import utcnow
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_admin import as_user, make_admin
from test_routing_policies import Upstreams, chat, post


@pytest.fixture
def upstreams(fake_upstream: FakeUpstream) -> Upstreams:
    return Upstreams(fake_upstream)


BALANCE = {"error": {"message": "Insufficient Balance", "type": "unknown_error"}}


class TestDetection:
    @pytest.mark.parametrize(
        ("status", "content", "plugin"),
        [
            (402, {}, None),
            (402, {"error": {"message": "anything at all"}}, None),
            (401, {"error": {"message": "Insufficient Balance."}}, None),
            (402, BALANCE, None),
            (429, {"error": {"code": "insufficient_quota", "message": "You exceeded"}}, None),
            (429, {"error": {"message": "You exceeded your current quota"}}, None),
            (
                400,
                {
                    "error": {
                        "type": "invalid_request_error",
                        "message": "Your credit balance is too low to access the API.",
                    }
                },
                "anthropic",
            ),
            (403, {"error": "Insufficient credits"}, None),
            (200 + 229, {"message": "insufficient funds"}, None),
        ],
    )
    def test_billing_refusals(self, status: int, content: Any, plugin: str | None) -> None:
        assert is_billing_refusal(status, content, None, plugin=plugin)

    @pytest.mark.parametrize(
        ("status", "content"),
        [
            (429, {"error": {"message": "Rate limit reached for requests"}}),
            (429, {"error": {"message": "Too many requests, slow down"}}),
            (401, {"error": {"message": "Incorrect API key provided"}}),
            (403, {"error": {"message": "Content policy violation"}}),
            (400, {"error": {"message": "context length exceeded"}}),
            (500, {"error": {"message": "Insufficient Balance"}}),
            (404, {"error": {"message": "insufficient_quota"}}),
            (429, {"error": {"message": "please check your plan"}}),
        ],
    )
    def test_everything_else_is_left_alone(self, status: int, content: Any) -> None:
        assert not is_billing_refusal(status, content, None)


async def two_providers_route(
    session_factory: async_sessionmaker[AsyncSession], seeded: Seeded, *, targets: int = 2
) -> uuid_t:  # type: ignore[name-defined]  # noqa: F821
    """Alias ``routed`` onto ``t-a`` (provider A) then ``t-b`` (provider B)."""
    async with session_factory() as session:
        alias = ModelDef(
            name="routed",
            provider_id=None,
            upstream_model=None,
            is_alias=True,
            is_active=True,
            route_rule="first_available",
            route_sticky_ttl_seconds=0,
        )
        session.add(alias)
        await session.flush()
        base = seeded.provider
        for position, name in enumerate(("t-a", "t-b")[:targets]):
            provider = Provider(
                name=f"prov-{name}",
                base_url=base.base_url,
                api_key_encrypted=base.api_key_encrypted,
            )
            session.add(provider)
            await session.flush()
            model = ModelDef(name=name, upstream_model=f"up-{name}", provider_id=provider.id)
            session.add(model)
            await session.flush()
            session.add(
                ModelPrice(model_id=model.id, input_per_mtok=1, output_per_mtok=2, currency="EUR")
            )
            session.add(
                ModelRouteTarget(
                    alias_id=alias.id, target_model_id=model.id, position=position, weight=1
                )
            )
            if position == 0:
                first = provider.id
        session.add(GroupModelAccess(group_id=seeded.group.id, model_id=alias.id))
        await session.commit()
        return first


async def provider_named(factory: async_sessionmaker[AsyncSession], name: str) -> Provider:
    async with factory() as session:
        return (await session.execute(select(Provider).where(Provider.name == name))).scalar_one()


async def age_probe(factory: async_sessionmaker[AsyncSession], name: str, minutes: int) -> None:
    async with factory() as session:
        await session.execute(
            update(Provider)
            .where(Provider.name == name)
            .values(credit_probe_at=utcnow() - timedelta(minutes=minutes))
        )
        await session.commit()


class TestMarkAndSkip:
    async def test_a_refusal_marks_falls_back_then_skips_and_probes(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        upstreams: Upstreams,
    ) -> None:
        await two_providers_route(session_factory, seeded)
        upstreams.set("up-t-a", 402)

        assert (await post(client, seeded, chat())).status_code == 200
        assert upstreams.calls == ["up-t-a", "up-t-b"]
        marked = await provider_named(session_factory, "prov-t-a")
        assert marked.out_of_credit_at is not None
        began = marked.out_of_credit_at
        assert (await provider_named(session_factory, "prov-t-b")).out_of_credit_at is None

        # Skipped: no attempt reaches the marked provider.
        upstreams.calls.clear()
        assert (await post(client, seeded, chat())).status_code == 200
        assert upstreams.calls == ["up-t-b"]

        # After the interval one real request probes it; still empty: it falls
        # back, keeps its incident start, and is then skipped again.
        await age_probe(session_factory, "prov-t-a", 11)
        upstreams.calls.clear()
        assert (await post(client, seeded, chat())).status_code == 200
        assert upstreams.calls == ["up-t-a", "up-t-b"]
        assert (await provider_named(session_factory, "prov-t-a")).out_of_credit_at == began
        upstreams.calls.clear()
        await post(client, seeded, chat())
        assert upstreams.calls == ["up-t-b"]

        # Topped up: the probe succeeds and clears the mark.
        upstreams.set("up-t-a", 200)
        await age_probe(session_factory, "prov-t-a", 11)
        upstreams.calls.clear()
        assert (await post(client, seeded, chat())).status_code == 200
        assert upstreams.calls == ["up-t-a"]
        cleared = await provider_named(session_factory, "prov-t-a")
        assert (cleared.out_of_credit_at, cleared.credit_probe_at, cleared.credit_notified_at) == (
            None,
            None,
            None,
        )

    async def test_the_error_is_forwarded_unchanged(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        fake_upstream: FakeUpstream,
    ) -> None:
        fake_upstream.set_json(BALANCE, status=402)
        response = await post(client, seeded, chat(seeded.model.name))
        assert response.status_code == 402
        assert response.json() == BALANCE
        assert (await provider_named(session_factory, seeded.provider.name)).out_of_credit_at

    async def test_a_lone_marked_target_still_gets_the_providers_own_error(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        upstreams: Upstreams,
    ) -> None:
        await two_providers_route(session_factory, seeded, targets=1)
        upstreams.set("up-t-a", lambda request: httpx.Response(402, json=BALANCE))
        first = await post(client, seeded, chat())
        second = await post(client, seeded, chat())
        assert first.status_code == second.status_code == 402
        assert first.json() == second.json() == BALANCE
        # Not "no available target": the cause stays visible.
        assert upstreams.calls == ["up-t-a", "up-t-a"]

    async def test_a_byok_provider_is_never_marked(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
    ) -> None:
        async with session_factory() as session:
            await session.execute(
                update(Provider)
                .where(Provider.id == seeded.provider.id)
                .values(owner_kind="user", owner_id=seeded.user.id)
            )
            await session.commit()
        assert await provider_credit.mark(session_factory, seeded.provider.id) is False
        assert (
            await provider_named(session_factory, seeded.provider.name)
        ).out_of_credit_at is None

    async def test_a_success_elsewhere_does_not_clear_an_unrelated_mark(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        upstreams: Upstreams,
    ) -> None:
        await two_providers_route(session_factory, seeded)
        upstreams.set("up-t-a", 402)
        await post(client, seeded, chat())
        await post(client, seeded, chat())  # served by B, A still marked
        assert (await provider_named(session_factory, "prov-t-a")).out_of_credit_at is not None


class TestAnnouncement:
    async def test_one_mail_per_administrator_per_incident(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async with session_factory() as session:
            session.add(
                User(
                    issuer="https://idp.test",
                    subject="adm-1",
                    email="admin1@example.test",
                    is_admin=True,
                )
            )
            session.add(
                User(
                    issuer="https://idp.test",
                    subject="adm-2",
                    email="admin2@example.test",
                    is_admin=True,
                )
            )
            await session.commit()
        sent = AsyncMock()
        monkeypatch.setattr(provider_credit, "send_mail_async", sent)

        class Usable:
            usable = True

            def to_smtp_settings(self) -> object:
                return object()

        monkeypatch.setattr(provider_credit, "effective_smtp", AsyncMock(return_value=Usable()))
        notifier = CreditNotifier(session_factory, Settings(), SecretBox([]))

        assert await notifier.notify_once() == 0  # nothing marked
        async with session_factory() as session:
            session.add(
                UsageRecord(
                    request_id="req-refused-1",
                    status=UsageStatus.UPSTREAM_ERROR,
                    model_id=seeded.model.id,
                    provider_id=seeded.provider.id,
                    model_name=seeded.model.name,
                    upstream_status=402,
                    error_message="You need a subscription to access this API.",
                    currency="EUR",
                )
            )
            await session.commit()
        assert await provider_credit.mark(session_factory, seeded.provider.id) is True
        assert await notifier.notify_once() == 2
        recipients = {call.args[1] for call in sent.await_args_list}
        assert recipients == {"admin1@example.test", "admin2@example.test"}
        assert seeded.provider.name in sent.await_args_list[0].args[2]
        # What the provider said and which model was refused is in the text, and it
        # does not claim the account is empty.
        text = sent.await_args_list[0].args[3]
        assert "You need a subscription" in text
        assert seeded.model.name in text
        assert "no credit left" not in text

        # The same incident: another refusal (a failed probe) and another pass say nothing.
        assert await provider_credit.mark(session_factory, seeded.provider.id) is False
        assert await notifier.notify_once() == 0
        assert sent.await_count == 2

        # Recovery, then a new incident, is announced again.
        async with session_factory() as session:
            await provider_credit.clear(session, seeded.provider.id)
        assert await provider_credit.mark(session_factory, seeded.provider.id) is True
        assert await notifier.notify_once() == 2

    async def test_without_mail_configured_the_incident_is_still_claimed_once(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sent = AsyncMock()
        monkeypatch.setattr(provider_credit, "send_mail_async", sent)
        await provider_credit.mark(session_factory, seeded.provider.id)
        notifier = CreditNotifier(session_factory, Settings(), SecretBox([]))
        assert await notifier.notify_once() == 0
        sent.assert_not_awaited()
        provider = await provider_named(session_factory, seeded.provider.name)
        assert provider.credit_notified_at is not None


class TestBadge:
    async def test_the_console_api_carries_the_mark(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        listing = (await client.get("/api/admin/providers")).json()["items"]
        assert all(item["out_of_credit_at"] is None for item in listing)

        await provider_credit.mark(session_factory, seeded.provider.id)
        listing = (await client.get("/api/admin/providers")).json()["items"]
        mine = next(item for item in listing if item["id"] == str(seeded.provider.id))
        assert mine["out_of_credit_at"] is not None
        models = (await client.get("/api/admin/models")).json()["items"]
        assert next(m for m in models if m["id"] == str(seeded.model.id))[
            "provider_out_of_credit_at"
        ]


class TestMarkHealthy:
    async def test_an_administrator_clears_the_mark_by_hand(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        await provider_credit.mark(session_factory, seeded.provider.id)

        answer = await client.post(f"/api/admin/providers/{seeded.provider.id}/mark-healthy")

        assert answer.status_code == 200
        assert answer.json()["out_of_credit_at"] is None
        provider = await provider_named(session_factory, seeded.provider.name)
        assert provider.out_of_credit_at is None
        assert provider.credit_probe_at is None
        # An incident that begins afterwards is announced again.
        assert await provider_credit.mark(session_factory, seeded.provider.id) is True

    async def test_a_healthy_provider_is_left_alone(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        answer = await client.post(f"/api/admin/providers/{seeded.provider.id}/mark-healthy")
        assert answer.status_code == 200
        assert answer.json()["out_of_credit_at"] is None
