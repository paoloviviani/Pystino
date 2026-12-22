"""A request must not hold a pooled database connection while it waits.

The gateway failed under about sixty simultaneous chat requests on default
settings (a pool of 10 plus 20 overflow): every request held the connection of
its own session and then asked for a second one to open its usage row, so once
thirty held one each, none could get the second, and they failed together
thirty seconds later with a 500. The session was also held for the whole
upstream call, so thirty long generations were enough to stop everything else.

Each test sends twice as many requests as the pool has connections, to an
upstream that answers none of them until all have arrived. That can only finish
if a request waiting on its provider holds no connection, and if none waits for
a second one on the way there. A bigger pool passes neither: it moves the
number.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from decimal import Decimal
from typing import Any

import httpx
import orjson
import pytest
from conftest import FakeUpstream, Seeded
from fastapi import FastAPI
from gateway.models import (
    FXRate,
    LimitMetric,
    LimitRule,
    LimitScope,
    ModelPrice,
    UsageRecord,
    UsageStatus,
)
from gateway.types import utcnow
from helpers import chunk, completion_body, sse, usage_only_frame
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

#: Long enough for a slow machine to queue behind the pool honestly, short
#: enough that a deadlock does not take the default thirty seconds to show.
POOL_TIMEOUT = 5.0


@pytest.fixture
def burst(app: FastAPI) -> int:
    """Twice what the pool holds, with a pool that gives up soon."""
    pool = app.state.engine.sync_engine.pool
    pool._timeout = POOL_TIMEOUT
    return 2 * (pool.size() + pool._max_overflow)


def hold_until_all_arrive(fake_upstream: FakeUpstream, count: int, parts: Sequence[bytes]) -> None:
    """Answer *parts*, but only once *count* requests are waiting for them."""
    arrived = 0
    everyone = asyncio.Event()

    def responder(request: httpx.Request) -> httpx.Response:
        nonlocal arrived
        arrived += 1
        if arrived == count:
            everyone.set()

        async def content() -> AsyncIterator[bytes]:
            # Bounded, so that a failure is a failed assertion and not a hang.
            async with asyncio.timeout(4 * POOL_TIMEOUT):
                await everyone.wait()
            for part in parts:
                yield part

        streamed = orjson.loads(request.content).get("stream")
        kind = "text/event-stream" if streamed else "application/json"
        return httpx.Response(200, content=content(), headers={"content-type": kind})

    fake_upstream._responder = responder


async def send(
    client: httpx.AsyncClient, seeded: Seeded, count: int, **extra: Any
) -> list[httpx.Response]:
    body = {
        "model": seeded.model.name,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 5,
        **extra,
    }
    return await asyncio.gather(
        *(client.post("/v1/chat/completions", json=body, headers=seeded.auth) for _ in range(count))
    )


async def completed_rows(session_factory: async_sessionmaker[AsyncSession]) -> int:
    async with session_factory() as db:
        return (
            await db.execute(
                select(func.count(UsageRecord.id)).where(
                    UsageRecord.status == UsageStatus.COMPLETED
                )
            )
        ).scalar_one()


def statuses(responses: list[httpx.Response]) -> set[int]:
    return {response.status_code for response in responses}


async def test_more_requests_than_connections_are_all_served(
    client: httpx.AsyncClient,
    seeded: Seeded,
    fake_upstream: FakeUpstream,
    session_factory: async_sessionmaker[AsyncSession],
    burst: int,
) -> None:
    hold_until_all_arrive(fake_upstream, burst, [orjson.dumps(completion_body())])

    assert statuses(await send(client, seeded, burst)) == {200}
    assert await completed_rows(session_factory) == burst


async def test_more_streams_than_connections_are_all_served(
    client: httpx.AsyncClient,
    seeded: Seeded,
    fake_upstream: FakeUpstream,
    session_factory: async_sessionmaker[AsyncSession],
    burst: int,
) -> None:
    hold_until_all_arrive(
        fake_upstream,
        burst,
        [sse(chunk("ok", finish_reason="stop")), sse(usage_only_frame(3, 2)), sse("[DONE]")],
    )

    responses = await send(client, seeded, burst, stream=True)

    assert statuses(responses) == {200}
    assert all("[DONE]" in response.text for response in responses)
    assert await completed_rows(session_factory) == burst


async def test_a_quota_read_from_the_database_needs_no_second_connection(
    client: httpx.AsyncClient,
    app: FastAPI,
    seeded: Seeded,
    fake_upstream: FakeUpstream,
    session_factory: async_sessionmaker[AsyncSession],
    burst: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the counter store down, admission counts in the ledger instead."""
    async with session_factory() as db:
        db.add(
            LimitRule(
                name="plenty",
                scope=LimitScope.USER,
                scope_id=seeded.user.id,
                metric=LimitMetric.REQUESTS,
                window_seconds=3600,
                limit_value=Decimal(100_000),
            )
        )
        await db.commit()

    async def down(*_: Any, **__: Any) -> Any:
        raise ConnectionError("counter store down")

    monkeypatch.setattr(app.state.quota_engine._store, "apply_and_total", down)
    hold_until_all_arrive(fake_upstream, burst, [orjson.dumps(completion_body())])

    assert statuses(await send(client, seeded, burst)) == {200}


async def test_an_exchange_rate_needs_no_second_connection(
    client: httpx.AsyncClient,
    app: FastAPI,
    seeded: Seeded,
    fake_upstream: FakeUpstream,
    session_factory: async_sessionmaker[AsyncSession],
    burst: int,
) -> None:
    """The first burst of the day on a model priced in another currency."""
    async with session_factory() as db:
        await db.execute(
            update(ModelPrice).where(ModelPrice.model_id == seeded.model.id).values(currency="USD")
        )
        db.add(FXRate(base="USD", quote="EUR", rate=Decimal("0.9"), fetched_at=utcnow()))
        await db.commit()
    app.state.fx._memory.clear()
    hold_until_all_arrive(fake_upstream, burst, [orjson.dumps(completion_body())])

    assert statuses(await send(client, seeded, burst)) == {200}
