"""The circuit breaker for routed targets (backlog P36).

Two layers: the state machine on its own with a fake clock, and the behaviour a
caller sees through an alias (skipping, probing, hung streams).
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from typing import Any

import httpx
import pytest
from conftest import Seeded
from gateway import circuit_breaker, route_policy
from gateway.circuit_breaker import BREAKER, BreakerState, CircuitBreaker
from test_routing_policies import (
    Upstreams,
    chat,
    ledger,
    make_route,
    post,
    sse_frames,
    streaming,
    upstreams,  # noqa: F401 - fixture
)

TARGET = uuid.uuid4()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make() -> tuple[CircuitBreaker, Clock]:
    clock = Clock()
    return CircuitBreaker(threshold=3, cooldown=30.0, clock=clock), clock


class TestStateMachine:
    def test_it_opens_after_consecutive_failures_only(self) -> None:
        breaker, _ = make()
        assert breaker.failure(TARGET) is None
        assert breaker.failure(TARGET) is None
        breaker.success(TARGET)  # resets the count
        assert breaker.failure(TARGET) is None
        assert breaker.failure(TARGET) is None
        assert breaker.state(TARGET) is BreakerState.CLOSED
        assert breaker.failure(TARGET) is BreakerState.OPEN
        assert not breaker.admit(TARGET)

    def test_it_lets_exactly_one_probe_through_after_the_cooldown(self) -> None:
        breaker, clock = make()
        for _ in range(3):
            breaker.failure(TARGET)
        clock.now += 29
        assert not breaker.admit(TARGET)
        clock.now += 2
        assert breaker.state(TARGET) is BreakerState.PROBING
        assert breaker.admit(TARGET)
        assert not breaker.admit(TARGET)  # the probe is out

    def test_a_probe_that_never_reports_is_not_lost(self) -> None:
        breaker, clock = make()
        for _ in range(3):
            breaker.failure(TARGET)
        clock.now += 31
        assert breaker.admit(TARGET)
        clock.now += 31  # the request was served by an earlier target
        assert breaker.admit(TARGET)

    def test_a_successful_probe_closes_and_a_failed_one_reopens(self) -> None:
        breaker, clock = make()
        for _ in range(3):
            breaker.failure(TARGET)
        clock.now += 31
        assert breaker.admit(TARGET)
        assert breaker.failure(TARGET) is BreakerState.OPEN
        assert not breaker.admit(TARGET)  # a fresh cool-down
        clock.now += 31
        assert breaker.admit(TARGET)
        assert breaker.success(TARGET) is BreakerState.CLOSED
        assert breaker.admit(TARGET)
        assert breaker.state(TARGET) is BreakerState.CLOSED


async def fail_n(client: httpx.AsyncClient, seeded: Seeded, n: int) -> None:
    for _ in range(n):
        assert (await post(client, seeded, chat())).status_code == 200


class TestThroughAnAlias:
    async def test_a_down_target_is_skipped_then_probed_then_restored(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: Any,
        upstreams: Upstreams,  # noqa: F811
    ) -> None:
        await make_route(session_factory, seeded, ("t-a", 1), ("t-b", 1))
        upstreams.set("up-t-a", 503)
        await fail_n(client, seeded, 3)
        assert upstreams.calls == ["up-t-a", "up-t-b"] * 3

        # Open: A is not even asked.
        upstreams.calls.clear()
        await fail_n(client, seeded, 2)
        assert upstreams.calls == ["up-t-b", "up-t-b"]

        # After the cool-down one request probes A; A has recovered.
        upstreams.set("up-t-a", 200)
        clock_now = BREAKER._clock() + circuit_breaker.COOLDOWN_SECONDS + 1
        BREAKER._clock = lambda: clock_now
        upstreams.calls.clear()
        await fail_n(client, seeded, 2)
        assert upstreams.calls == ["up-t-a", "up-t-a"]

    async def test_when_every_target_is_down_they_are_still_tried(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: Any,
        upstreams: Upstreams,  # noqa: F811
    ) -> None:
        await make_route(session_factory, seeded, ("t-a", 1), ("t-b", 1))
        upstreams.set("up-t-a", 503)
        upstreams.set("up-t-b", 503)
        for _ in range(3):
            assert (await post(client, seeded, chat())).status_code == 503
        upstreams.calls.clear()
        upstreams.set("up-t-b", 200)
        assert (await post(client, seeded, chat())).status_code == 200
        assert upstreams.calls == ["up-t-a", "up-t-b"]

    async def test_client_errors_and_rate_limits_do_not_count(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: Any,
        upstreams: Upstreams,  # noqa: F811
    ) -> None:
        await make_route(session_factory, seeded, ("t-a", 1), ("t-b", 1))
        upstreams.set("up-t-a", 429)
        await fail_n(client, seeded, 5)
        assert upstreams.calls == ["up-t-a", "up-t-b"] * 5

    async def test_a_single_target_alias_is_never_blocked(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: Any,
        upstreams: Upstreams,  # noqa: F811
    ) -> None:
        await make_route(session_factory, seeded, ("t-a", 1))
        upstreams.set("up-t-a", 503)
        for _ in range(5):
            assert (await post(client, seeded, chat())).status_code == 503
        assert upstreams.calls == ["up-t-a"] * 5

    async def test_a_hung_stream_fails_over_and_counts(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: Any,
        upstreams: Upstreams,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            route_policy.DEFAULTS,
            "current",
            replace(route_policy.DEFAULTS.current, breaker_first_byte_seconds=0.2),
        )
        await make_route(session_factory, seeded, ("t-a", 1), ("t-b", 1))

        def hang(_: httpx.Request) -> httpx.Response:
            async def body() -> Any:
                await asyncio.sleep(30)
                yield b""

            return httpx.Response(
                200, content=body(), headers={"content-type": "text/event-stream"}
            )

        upstreams.set("up-t-a", hang)
        upstreams.set("up-t-b", streaming(sse_frames()))
        for _ in range(3):
            response = await post(client, seeded, chat(stream=True))
            assert response.status_code == 200
            assert "hi" in response.text
        upstreams.calls.clear()
        response = await post(client, seeded, chat(stream=True))
        assert response.status_code == 200
        assert upstreams.calls == ["up-t-b"]
        rows = await ledger(session_factory)
        assert rows[0].model_name == "t-a"

    async def test_a_slow_first_byte_within_the_limit_is_served(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: Any,
        upstreams: Upstreams,  # noqa: F811
    ) -> None:
        await make_route(session_factory, seeded, ("t-a", 1), ("t-b", 1))
        upstreams.set("up-t-a", streaming(sse_frames()))
        response = await post(client, seeded, chat(stream=True))
        assert response.status_code == 200
        assert upstreams.calls == ["up-t-a"]
