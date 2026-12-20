"""The /v1 request id: the caller's `x-request-id`, the ledger id, the response header.

The gateway returns its ledger request id (`usage_records.request_id`) as
`x-pystino-request-id`, also on a streamed response, and logs it beside the
caller's own id (accepted only when well formed) on the one "request completed"
line per metered /v1 request. The caller's id is never stored in its own column.
"""

from __future__ import annotations

import json
import logging

import httpx
import pytest
from conftest import FakeUpstream, Seeded
from gateway.request_id import RESPONSE_HEADER, clean_client_request_id
from sqlalchemy.ext.asyncio import AsyncSession
from test_billing_modes import ask, latest
from test_provider_request_id import completion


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
    return [r for r in caplog.records if r.getMessage() == "request completed"]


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
