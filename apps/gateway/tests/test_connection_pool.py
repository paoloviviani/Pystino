"""A request must not hold a pooled database connection while it waits.

The gateway failed under about sixty simultaneous chat requests on default
settings (a pool of 10 plus 20 overflow): every request held the connection of
its own session and then asked for a second one to open its usage row, so once
thirty held one each, none could get the second, and they failed together
thirty seconds later with a 500. The session was also held for the whole
upstream call, so thirty long generations were enough to stop everything else.

The burst tests send twice as many requests as the pool has connections, to an
upstream that answers none of them until all have arrived, which can only finish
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
import pytest_asyncio
from conftest import FakeUpstream, Seeded
from fastapi import FastAPI
from gateway.accounting.search_price import quote_search
from gateway.models import (
    FXRate,
    LimitMetric,
    LimitRule,
    LimitScope,
    ModelPrice,
    SearchPrice,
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


# One connection in the whole pool: a request that needs two at a time can never
# be served, so each place is caught on its own, with no race to win.


@pytest_asyncio.fixture
async def single_connection(app: FastAPI) -> None:
    # Dispose first: connections the app's start left idle in the pool would
    # otherwise still be handed out.
    await app.state.engine.dispose()
    pool = app.state.engine.sync_engine.pool
    pool._timeout = POOL_TIMEOUT
    pool._max_overflow = 1 - pool.size()


@pytest_asyncio.fixture
async def rate_in_the_database(
    app: FastAPI, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    """As on the first request of the day: a rate stored, none in memory."""
    async with session_factory() as db:
        db.add(FXRate(base="USD", quote="EUR", rate=Decimal("0.9"), fetched_at=utcnow()))
        await db.commit()
    app.state.fx._memory.clear()


async def test_a_foreign_price_needs_no_second_connection(
    client: httpx.AsyncClient,
    seeded: Seeded,
    fake_upstream: FakeUpstream,
    session_factory: async_sessionmaker[AsyncSession],
    rate_in_the_database: None,
    single_connection: None,
) -> None:
    async with session_factory() as db:
        await db.execute(
            update(ModelPrice).where(ModelPrice.model_id == seeded.model.id).values(currency="USD")
        )
        await db.commit()
    fake_upstream.set_json(completion_body())

    assert statuses(await send(client, seeded, 1)) == {200}


async def test_a_foreign_search_price_needs_no_second_connection(
    app: FastAPI,
    session_factory: async_sessionmaker[AsyncSession],
    rate_in_the_database: None,
    single_connection: None,
) -> None:
    async with session_factory() as db:
        db.add(SearchPrice(backend="tavily", per_request=Decimal("0.01"), currency="USD"))
        await db.commit()
        quote = await quote_search(
            db, fx=app.state.fx, backend="tavily", tier=None, count=1, billing_currency="EUR"
        )

    assert quote.billed == Decimal("0.009")


async def test_the_callers_usage_needs_no_second_connection(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: async_sessionmaker[AsyncSession],
    single_connection: None,
) -> None:
    """What running requests reserved is read from the ledger, counters up or not."""
    async with session_factory() as db:
        db.add(
            LimitRule(
                name="monthly",
                scope=LimitScope.USER,
                scope_id=seeded.user.id,
                metric=LimitMetric.REQUESTS,
                window_seconds=3600,
                limit_value=Decimal(100),
            )
        )
        await db.commit()

    response = await client.get("/v1/pystino/usage", headers=seeded.auth)

    assert response.status_code == 200
    (limit,) = response.json()["limits"]
    # Null is how a read that failed on the pool's timeout is reported.
    assert limit["reserved"] is not None
