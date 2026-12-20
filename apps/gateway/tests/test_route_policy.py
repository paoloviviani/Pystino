"""Configurable error handling, attempts and breaker for routed aliases.

The defaults are today's behaviour (pinned by ``test_routing_policies``); these
tests pin what each setting changes and the precedence between them: the alias,
then the target model, then the deployment default. A direct call and a
single-target alias never consult any of it.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import Seeded
from gateway import failover_notice, route_policy
from gateway.config import Settings
from gateway.failover_notice import FailoverNotifier, FailoverTally
from gateway.models import ModelDef, RoutingSettings
from gateway.secrets import SecretBox
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_admin import as_user, make_admin
from test_routing_policies import Upstreams, chat, make_route, post, upstreams  # noqa: F401


async def set_alias(session_factory: Any, name: str = "routed", **fields: Any) -> None:
    async with session_factory() as session:
        alias = (await session.execute(select(ModelDef).where(ModelDef.name == name))).scalar_one()
        for key, value in fields.items():
            setattr(alias, key, value)
        await session.commit()


async def set_model(session_factory: Any, name: str, **fields: Any) -> None:
    await set_alias(session_factory, name, **fields)


def default_mode(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setattr(
        route_policy.DEFAULTS, "current", replace(route_policy.DEFAULTS.current, error_mode=mode)
    )


class TestErrorModes:
    async def test_passthrough_relays_an_upstream_error_that_standard_would_skip(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: Any,
        upstreams: Upstreams,  # noqa: F811
    ) -> None:
        await make_route(session_factory, seeded, ("t-a", 1), ("t-b", 1))
        await set_alias(session_factory, route_error_mode="passthrough")
        upstreams.set("up-t-a", 503)
        response = await post(client, seeded, chat())
        assert response.status_code == 503
        assert upstreams.calls == ["up-t-a"]

    async def test_passthrough_still_moves_on_when_there_is_no_answer(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: Any,
        upstreams: Upstreams,  # noqa: F811
    ) -> None:
        await make_route(session_factory, seeded, ("t-a", 1), ("t-b", 1))
        await set_alias(session_factory, route_error_mode="passthrough")
        upstreams.set("up-t-a", "connect")
        assert (await post(client, seeded, chat())).status_code == 200
        assert upstreams.calls == ["up-t-a", "up-t-b"]

    @pytest.mark.parametrize("status", [400, 404, 413, 422])
    async def test_all_moves_on_from_a_client_error_standard_relays(
        self,
        status: int,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: Any,
        upstreams: Upstreams,  # noqa: F811
    ) -> None:
        await make_route(session_factory, seeded, ("t-a", 1), ("t-b", 1))
        await set_alias(session_factory, route_error_mode="all")
        upstreams.set("up-t-a", status)
        assert (await post(client, seeded, chat())).status_code == 200
        assert upstreams.calls == ["up-t-a", "up-t-b"]

    async def test_all_relays_the_last_error_when_every_target_refuses(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: Any,
        upstreams: Upstreams,  # noqa: F811
    ) -> None:
        await make_route(session_factory, seeded, ("t-a", 1), ("t-b", 1))
        await set_alias(session_factory, route_error_mode="all")
        upstreams.set("up-t-a", 400)
        upstreams.set("up-t-b", 422)
        assert (await post(client, seeded, chat())).status_code == 422

    async def test_the_deployment_default_applies_to_an_alias_with_no_setting(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: Any,
        upstreams: Upstreams,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await make_route(session_factory, seeded, ("t-a", 1), ("t-b", 1))
        default_mode(monkeypatch, "passthrough")
        upstreams.set("up-t-a", 429)
        assert (await post(client, seeded, chat())).status_code == 429

    async def test_the_alias_beats_the_deployment_default(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: Any,
        upstreams: Upstreams,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await make_route(session_factory, seeded, ("t-a", 1), ("t-b", 1))
        default_mode(monkeypatch, "passthrough")
        upstreams.set("up-t-a", 503)
        await set_alias(session_factory, route_error_mode="standard")
        assert (await post(client, seeded, chat())).status_code == 200
        upstreams.calls.clear()
        upstreams.set("up-t-a", 503)
        await set_alias(session_factory, route_error_mode="passthrough")
        assert (await post(client, seeded, chat())).status_code == 503
        assert upstreams.calls == ["up-t-a"]

    async def test_a_value_left_on_a_served_model_is_ignored(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: Any,
        upstreams: Upstreams,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await make_route(session_factory, seeded, ("t-a", 1), ("t-b", 1))
        default_mode(monkeypatch, "passthrough")
        # Set straight in the database: the API no longer accepts it.
        await set_model(session_factory, "t-a", route_error_mode="standard")
        upstreams.set("up-t-a", 503)
        assert (await post(client, seeded, chat())).status_code == 503
        assert upstreams.calls == ["up-t-a"]

    async def test_a_single_target_alias_relays_everything_whatever_the_mode(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: Any,
        upstreams: Upstreams,  # noqa: F811
    ) -> None:
        await make_route(session_factory, seeded, ("t-a", 1))
        await set_alias(session_factory, route_error_mode="all")
        upstreams.set("up-t-a", 400)
        assert (await post(client, seeded, chat())).status_code == 400
        assert upstreams.calls == ["up-t-a"]


class TestAttemptsAndBreakerSettings:
    async def test_the_attempt_limit_is_per_alias(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: Any,
        upstreams: Upstreams,  # noqa: F811
    ) -> None:
        await make_route(session_factory, seeded, ("t-a", 1), ("t-b", 1), ("t-c", 1))
        await set_alias(session_factory, route_max_attempts=2)
        for name in ("up-t-a", "up-t-b", "up-t-c"):
            upstreams.set(name, 503)
        assert (await post(client, seeded, chat())).status_code == 503
        assert upstreams.calls == ["up-t-a", "up-t-b"]

    async def test_the_failure_count_is_per_alias(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: Any,
        upstreams: Upstreams,  # noqa: F811
    ) -> None:
        await make_route(session_factory, seeded, ("t-a", 1), ("t-b", 1))
        await set_alias(session_factory, route_breaker_failures=1)
        upstreams.set("up-t-a", 503)
        assert (await post(client, seeded, chat())).status_code == 200
        upstreams.calls.clear()
        assert (await post(client, seeded, chat())).status_code == 200
        assert upstreams.calls == ["up-t-b"]  # one failure was enough

    async def test_the_default_failure_count_still_needs_three(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: Any,
        upstreams: Upstreams,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await make_route(session_factory, seeded, ("t-a", 1), ("t-b", 1))
        monkeypatch.setattr(
            route_policy.DEFAULTS,
            "current",
            replace(route_policy.DEFAULTS.current, breaker_failures=2),
        )
        upstreams.set("up-t-a", 503)
        for _ in range(2):
            await post(client, seeded, chat())
        upstreams.calls.clear()
        await post(client, seeded, chat())
        assert upstreams.calls == ["up-t-b"]


class TestRoutingSettingsApi:
    async def test_read_change_and_apply(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        got = await client.get("/api/admin/routing/settings")
        assert got.status_code == 200, got.text
        assert got.json()["error_mode"] == "standard"
        assert got.json()["max_attempts"] == 3
        assert got.json()["breaker_failures"] == 3
        assert got.json()["breaker_cooldown_seconds"] == 30
        assert got.json()["breaker_first_byte_seconds"] == 300

        changed = await client.patch(
            "/api/admin/routing/settings",
            json={"error_mode": "all", "breaker_cooldown_seconds": 90},
        )
        assert changed.status_code == 200, changed.text
        assert changed.json()["error_mode"] == "all"
        assert changed.json()["breaker_cooldown_seconds"] == 90
        assert changed.json()["max_attempts"] == 3  # untouched
        # In force on this worker at once.
        assert route_policy.DEFAULTS.current.error_mode == "all"
        assert route_policy.DEFAULTS.current.breaker_cooldown_seconds == 90.0
        async with session_factory() as session:
            assert (await session.get(RoutingSettings, 1)) is not None

    @pytest.mark.parametrize(
        "body",
        [
            {"error_mode": "sometimes"},
            {"max_attempts": 0},
            {"max_attempts": 9},
            {"breaker_failures": 0},
            {"breaker_cooldown_seconds": 0},
            {"breaker_first_byte_seconds": 5000},
        ],
    )
    async def test_out_of_range_values_are_refused(
        self,
        body: dict[str, Any],
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        assert (await client.patch("/api/admin/routing/settings", json=body)).status_code == 400

    async def test_a_member_cannot_read_or_change_them(
        self, client: httpx.AsyncClient, seeded: Seeded
    ) -> None:
        assert (await client.get("/api/admin/routing/settings")).status_code in (401, 403)
        assert (
            await client.patch("/api/admin/routing/settings", json={"max_attempts": 1})
        ).status_code in (401, 403)

    async def test_an_alias_override_can_be_set_and_cleared(
        self,
        app: object,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        alias = await make_route(session_factory, seeded, ("t-a", 1), ("t-b", 1))
        url = f"/api/admin/aliases/{alias.id}"
        set_ = await client.patch(
            url, json={"route_error_mode": "passthrough", "route_max_attempts": 2}
        )
        assert set_.status_code == 200, set_.text
        assert set_.json()["route_error_mode"] == "passthrough"
        assert set_.json()["route_max_attempts"] == 2
        cleared = await client.patch(url, json={"route_error_mode": None})
        assert cleared.json()["route_error_mode"] is None
        assert cleared.json()["route_max_attempts"] == 2  # not sent, not touched


class TestHiddenErrorMail:
    async def test_a_hidden_failure_mails_the_admins_once_an_hour(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: Seeded,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from gateway.models import User

        async with session_factory() as session:
            session.add(
                User(
                    issuer="https://idp.test", subject="a1", email="a1@example.test", is_admin=True
                )
            )
            await session.commit()
        sent = AsyncMock()
        monkeypatch.setattr(failover_notice, "send_mail_async", sent)

        class Usable:
            usable = True

            def to_smtp_settings(self) -> object:
                return object()

        monkeypatch.setattr(failover_notice, "effective_smtp", AsyncMock(return_value=Usable()))
        clock = [1000.0]
        tally = FailoverTally()
        tally._clock = lambda: clock[0]
        notifier = FailoverNotifier(session_factory, Settings(), SecretBox([]), tally=tally)
        target = seeded.model.id

        assert await notifier.notify_once() == 0
        tally.record(target, "t-a", "fast", "upstream_503")
        tally.record(target, "t-a", "fast", "upstream_503")
        assert await notifier.notify_once() == 1
        assert "t-a" in sent.await_args_list[0].args[2]
        assert "2 time(s)" in sent.await_args_list[0].args[3]

        tally.record(target, "t-a", "fast", "upstream_503")
        assert await notifier.notify_once() == 0  # within the hour
        clock[0] += 3601
        assert await notifier.notify_once() == 1

    def test_a_billing_refusal_is_left_to_the_credit_notifier(self) -> None:
        tally = FailoverTally()
        import uuid

        tally.record(uuid.uuid4(), "t-a", "fast", "upstream_402", billing=True)
        assert tally.due() == []

    async def test_a_failover_is_tallied_but_the_users_error_is_not(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: Any,
        upstreams: Upstreams,  # noqa: F811
    ) -> None:
        await make_route(session_factory, seeded, ("t-a", 1), ("t-b", 1))
        upstreams.set("up-t-a", 503)
        assert (await post(client, seeded, chat())).status_code == 200
        due = failover_notice.TALLY.due()
        assert [(entry.model, entry.count) for _, entry in due] == [("t-a", 1)]
        # An error the user saw (passthrough) was not hidden, so is not tallied.
        failover_notice.TALLY.reset()
        await set_alias(session_factory, route_error_mode="passthrough")
        upstreams.set("up-t-a", 503)
        assert (await post(client, seeded, chat())).status_code == 503
        assert failover_notice.TALLY.due() == []
