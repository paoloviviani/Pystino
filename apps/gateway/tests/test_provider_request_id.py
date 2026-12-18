"""The provider's own id is stored on the usage row (spend reconciliation, P52).

It is what a provider's bill or logs can be matched on, so a wrong or missing
value is a row that cannot be reconciled. Melious also gets our request id in the
body, so its side carries the id the ledger already has.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
from conftest import FakeUpstream, Seeded
from gateway.models import BillingMode
from sqlalchemy.ext.asyncio import AsyncSession
from test_billing_modes import ask, configure, latest


def completion(id_: str | None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "object": "chat.completion",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "x"}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2},
    }
    if id_ is not None:
        body["id"] = id_
    return body


def sse(obj: dict[str, Any]) -> bytes:
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


class TestStored:
    async def test_the_response_id(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        fake_upstream.set_json(completion("chatcmpl-abc123"))
        assert (await ask(client, seeded)).status_code == 200
        assert (await latest(session)).provider_request_id == "chatcmpl-abc123"

    async def test_a_stream_keeps_the_first_id(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        fake_upstream.set_stream(
            [
                sse({"id": "gen-1", "choices": [{"index": 0, "delta": {"content": "x"}}]}),
                sse({"id": "gen-2", "choices": [], "usage": {"prompt_tokens": 3}}),
                b"data: [DONE]\n\n",
            ]
        )
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": seeded.model.name,
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
            headers=seeded.auth,
        )
        assert response.status_code == 200
        assert (await latest(session)).provider_request_id == "gen-1"

    async def test_a_header_when_the_body_has_no_id(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        fake_upstream.set_json(completion(None), headers={"request-id": "req_011abc"})
        assert (await ask(client, seeded)).status_code == 200
        assert (await latest(session)).provider_request_id == "req_011abc"

    async def test_our_own_id_echoed_back_is_not_the_providers(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        # The upstream echoes whatever x-request-id we sent.
        def responder(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json=completion(None),
                headers={"x-request-id": request.headers["x-request-id"]},
            )

        fake_upstream._responder = responder
        assert (await ask(client, seeded)).status_code == 200
        assert (await latest(session)).provider_request_id is None

    async def test_null_when_the_provider_sends_none(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        fake_upstream.set_json(completion(None))
        assert (await ask(client, seeded)).status_code == 200
        assert (await latest(session)).provider_request_id is None


class TestMeliousBody:
    async def test_our_request_id_goes_in_the_body(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        await configure(session, seeded, mode=BillingMode.OWN_PRICES, plugin="melious")
        fake_upstream.set_json(completion("chatcmpl-m1"))
        assert (await ask(client, seeded)).status_code == 200
        record = await latest(session)
        assert fake_upstream.last_body["request_id"] == record.request_id
        assert record.provider_request_id == "chatcmpl-m1"

    async def test_a_caller_set_value_is_kept(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        await configure(session, seeded, mode=BillingMode.OWN_PRICES, plugin="melious")
        fake_upstream.set_json(completion("chatcmpl-m2"))
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": seeded.model.name,
                "messages": [{"role": "user", "content": "hi"}],
                "request_id": "caller-1",
            },
            headers=seeded.auth,
        )
        assert response.status_code == 200
        assert fake_upstream.last_body["request_id"] == "caller-1"

    async def test_other_providers_get_no_such_field(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        fake_upstream.set_json(completion("chatcmpl-g"))
        assert (await ask(client, seeded)).status_code == 200
        assert "request_id" not in fake_upstream.last_body
