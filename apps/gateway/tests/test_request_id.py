"""The /v1 request id: the caller's `x-request-id`, the ledger id, the response header.

The gateway returns its ledger request id (`usage_records.request_id`) as
`x-pystino-request-id`, also on a streamed response, and logs it beside the
caller's own id (accepted only when well formed) on the one "request completed"
line per metered /v1 request. The caller's id is never stored in its own column.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest
from conftest import FakeUpstream, Seeded
from gateway.request_id import (
    RESPONSE_HEADER,
    STATE_KEY,
    RequestIdMiddleware,
    clean_client_request_id,
)
from sqlalchemy.ext.asyncio import AsyncSession
from test_billing_modes import ask, latest
from test_eden_search_engines import add_backend, eden_answer
from test_provider_request_id import completion
from test_search_surface import latest_record


@pytest.mark.parametrize("good", ["abc", "a" * 128, "req-1.2_3:4", "0123456789abcdef"])
def test_a_well_formed_client_id_is_accepted(good: str) -> None:
    assert clean_client_request_id(good) == good


@pytest.mark.parametrize(
    "bad",
    ["", "a" * 129, "has space", "a\nb", 'q"uote', "é", "a/b", "{x}", None],
)
def test_a_malformed_client_id_is_ignored(bad: str | None) -> None:
    assert clean_client_request_id(bad) is None


def _completed(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "gateway.request"]


async def test_the_response_carries_the_ledger_id_and_the_log_names_both(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session: AsyncSession,
    fake_upstream: FakeUpstream,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="gateway.request")
    fake_upstream.set_json(completion(None))
    response = await ask(client, seeded)
    assert response.status_code == 200
    ledger = (await latest(session)).request_id
    assert response.headers[RESPONSE_HEADER] == ledger
    [record] = _completed(caplog)
    assert record.request_id == ledger  # type: ignore[attr-defined]
    assert record.client_request_id is None  # type: ignore[attr-defined]
    assert record.status == 200  # type: ignore[attr-defined]
    # Both ids are in the message text, so a plain-text formatter shows them.
    assert f"request_id={ledger}" in record.getMessage()
    assert "client_request_id=-" in record.getMessage()


async def test_a_well_formed_client_id_is_logged_beside_the_ledger_id(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session: AsyncSession,
    fake_upstream: FakeUpstream,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="gateway.request")
    fake_upstream.set_json(completion(None))
    response = await client.post(
        "/v1/chat/completions",
        json={"model": seeded.model.name, "messages": [{"role": "user", "content": "hi"}]},
        headers={**seeded.auth, "x-request-id": "client-trace-1"},
    )
    assert response.status_code == 200
    [record] = _completed(caplog)
    assert record.client_request_id == "client-trace-1"  # type: ignore[attr-defined]
    assert "client_request_id=client-trace-1" in record.getMessage()
    assert response.headers[RESPONSE_HEADER] == record.request_id  # type: ignore[attr-defined]


async def test_a_malformed_client_id_is_ignored_in_the_log_and_never_refused(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session: AsyncSession,
    fake_upstream: FakeUpstream,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="gateway.request")
    fake_upstream.set_json(completion(None))
    response = await client.post(
        "/v1/chat/completions",
        json={"model": seeded.model.name, "messages": [{"role": "user", "content": "hi"}]},
        headers={**seeded.auth, "x-request-id": 'has space and "quotes"'},
    )
    assert response.status_code == 200
    [record] = _completed(caplog)
    assert record.client_request_id is None  # type: ignore[attr-defined]


async def test_a_streamed_response_has_the_header_before_the_body(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session: AsyncSession,
    fake_upstream: FakeUpstream,
) -> None:
    fake_upstream.set_stream(
        [
            b"data: "
            + json.dumps({"choices": [{"index": 0, "delta": {"content": "x"}}]}).encode()
            + b"\n\n",
            b"data: [DONE]\n\n",
        ]
    )
    async with client.stream(
        "POST",
        "/v1/chat/completions",
        json={
            "model": seeded.model.name,
            "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        },
        headers=seeded.auth,
    ) as response:
        # Headers are in hand before the first body byte is read.
        header = response.headers[RESPONSE_HEADER]
        await response.aread()
    assert header == (await latest(session)).request_id


async def test_outside_v1_there_is_no_such_header(client: httpx.AsyncClient) -> None:
    response = await client.get("/healthz")
    assert RESPONSE_HEADER not in response.headers


async def test_an_unmetered_v1_route_has_no_header(
    client: httpx.AsyncClient, seeded: Seeded
) -> None:
    response = await client.get("/v1/models", headers=seeded.auth)
    assert response.status_code == 200
    assert RESPONSE_HEADER not in response.headers


async def test_the_header_is_in_the_response_start_before_the_first_body_chunk() -> None:
    """At the ASGI level, where a client library cannot reorder or hide it: the
    id must be on `http.response.start`, because a streamed body has no later
    place to carry a header."""

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        scope["state"][STATE_KEY] = "ledger-abc"
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"one", "more_body": True})
        await send({"type": "http.response.body", "body": b"two", "more_body": False})

    from gateway.config import Settings

    middleware = RequestIdMiddleware(app, settings=Settings())  # type: ignore[arg-type]
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {"type": "http", "path": "/v1/chat/completions", "method": "POST", "headers": []}
    scope["state"] = {}
    await middleware(scope, receive, send)  # type: ignore[arg-type]

    assert [m["type"] for m in sent] == [
        "http.response.start",
        "http.response.body",
        "http.response.body",
    ]
    assert (RESPONSE_HEADER.encode(), b"ledger-abc") in sent[0]["headers"]


async def test_passthrough_search_without_a_caller_id_reports_the_ledger_id_everywhere(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session: AsyncSession,
    fake_upstream: FakeUpstream,
) -> None:
    """The vendor passthrough route asks for the request id twice (the ledger
    row, then the upstream call). With no `x-request-id` each ask used to mint a
    different uuid: the header and the upstream got an id the ledger never held."""
    backend = await add_backend(session, seeded, plugin="edenai_search", name="eden-tavily")
    backend.upstream_model = "tavily"
    await session.commit()
    fake_upstream.set_json(eden_answer("tavily"))
    response = await client.post("/v1/search/eden-tavily", json={"query": "x"}, headers=seeded.auth)
    assert response.status_code == 200, response.text
    session.expire_all()
    ledger = (await latest_record(session)).request_id
    assert response.headers[RESPONSE_HEADER] == ledger
    assert fake_upstream.headers[-1]["x-request-id"] == ledger


async def test_an_unhandled_error_is_logged_with_status_500(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from gateway.config import Settings

    async def app(scope: Any, receive: Any, send: Any) -> None:
        scope["state"][STATE_KEY] = "ledger-1"
        raise RuntimeError("boom")

    middleware = RequestIdMiddleware(app, settings=Settings())  # type: ignore[arg-type]
    scope = {"type": "http", "path": "/v1/chat/completions", "method": "POST", "headers": []}
    scope["state"] = {}

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        raise AssertionError("nothing is sent")

    caplog.set_level(logging.INFO, logger="gateway.request")
    with pytest.raises(RuntimeError, match="boom"):
        await middleware(scope, receive, send)  # type: ignore[arg-type]
    [record] = [r for r in caplog.records if r.name == "gateway.request"]
    assert record.status == 500  # type: ignore[attr-defined]
