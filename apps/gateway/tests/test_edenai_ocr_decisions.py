"""Eden AI OCR and decisions (follow-up to the provider entry).

Fixtures are cut from what Eden AI answered on 2026-12-03: key-less
(``GET /v3/info/ocr/ocr_async``, ``GET /v3/alpha/decisions/models``) and, for the
async OCR job envelope and the System One answer, to the owner's short-lived key
(reported by the coordinator; ids and text replaced). The ``/v3/upload`` answer and a
``fail`` job are as documented, not observed.

What is pinned is what would otherwise be found on an invoice: pages are counted
from Eden AI's own ``number_of_pages`` and billed per page, a decision is billed on
input tokens from the configured price, and an Eden AI failure reaches the caller in
Pystino's error shape instead of Eden AI's.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import httpx
import orjson
import pytest
from conftest import FakeUpstream, Seeded, without_charge
from gateway.models import (
    ApiSurface,
    GroupModelAccess,
    ModelDef,
    ModelKind,
    ModelPrice,
    Provider,
    UsageRecord,
    UsageSource,
    UsageStatus,
)
from gateway.plugins.edenai import EdenAIPlugin
from gateway.plugins.registry import resolve
from gateway.pricing import kinds_by_id, parse_catalogue
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

ENGINE = "ocr/ocr_async/mistral/mistral-ocr-3"
URL_DOC = {"type": "document_url", "document_url": "https://example.org/scan.pdf"}
JOB = "0b0e8a8c-52c1-4d6d-9d63-6a8e9d6b1d11"


def line(text: str) -> dict[str, Any]:
    return {"text": text, "words": [], "bounding_box": None, "confidence": 0.99}


def job_done(**output: Any) -> dict[str, Any]:
    """The ``GET /v3/universal-ai/async/{id}`` envelope, finished."""
    return {
        "status": "success",
        "cost": 0.0015,
        "provider": "mistral",
        "feature": "ocr",
        "subfeature": "ocr_async",
        "public_id": JOB,
        "output": output,
    }


THREE_PAGES = job_done(
    raw_text="a\nb\nc",
    pages=[{"lines": [line("page one"), line("more")]}, {"lines": [line("page two")]}, {}],
    number_of_pages=3,
)


class Eden:
    """A fake Eden AI: records every call and answers the OCR job flow."""

    def __init__(self, fake: FakeUpstream) -> None:
        self.calls: list[tuple[str, str]] = []
        self.bodies: list[Any] = []
        self.polls: list[dict[str, Any]] = [THREE_PAGES]
        # As observed live: processing, cost "0", null output and error. Eden AI
        # answered 200 or 202 for the same call, so a test sets either.
        self.create_status = 202
        self.create: Callable[[], httpx.Response] = lambda: httpx.Response(
            self.create_status,
            json={
                "status": "processing",
                "cost": "0",
                "provider": "amazon",
                "feature": "ocr",
                "subfeature": "ocr_async",
                "output": None,
                "error": None,
                "public_id": JOB,
            },
        )
        fake._responder = self.handle

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        if path.endswith("/upload"):
            return httpx.Response(200, json={"file_id": "file-123", "file_name": "document.pdf"})
        if path.endswith("/universal-ai/async") and request.method == "POST":
            self.bodies.append(orjson.loads(request.content))
            return self.create()
        if "/universal-ai/async/" in path:
            step = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
            return httpx.Response(200, json=step)
        raise AssertionError(f"unexpected call {request.method} {path}")


@pytest.fixture(autouse=True)
def fast_polling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(EdenAIPlugin, "ocr_poll_seconds", 0.0, raising=False)
    monkeypatch.setattr(EdenAIPlugin, "ocr_deadline_seconds", 0.2, raising=False)


async def make_eden(session: AsyncSession, seeded: Seeded) -> None:
    await session.execute(
        update(Provider).where(Provider.id == seeded.provider.id).values(plugin="edenai")
    )
    await session.commit()


async def add_model(
    session: AsyncSession,
    seeded: Seeded,
    kind: ModelKind,
    *,
    name: str,
    upstream: str,
    per_page: str | None = None,
    input_per_mtok: str = "0",
) -> ModelDef:
    model = ModelDef(name=name, upstream_model=upstream, provider_id=seeded.provider.id, kind=kind)
    session.add(model)
    await session.flush()
    session.add(
        ModelPrice(
            model_id=model.id,
            input_per_mtok=Decimal(input_per_mtok),
            output_per_mtok=Decimal(0),
            per_page=Decimal(per_page) if per_page else None,
            currency="EUR",
        )
    )
    session.add(GroupModelAccess(group_id=seeded.group.id, model_id=model.id))
    await session.commit()
    return model


@pytest.fixture
async def reader(session: AsyncSession, seeded: Seeded) -> ModelDef:
    await make_eden(session, seeded)
    return await add_model(
        session, seeded, ModelKind.OCR, name="eden-reader", upstream=ENGINE, per_page="0.01"
    )


async def latest_record(session: AsyncSession) -> UsageRecord:
    session.expire_all()
    stmt = select(UsageRecord).order_by(UsageRecord.created_at.desc()).limit(1)
    return (await session.execute(stmt)).scalars().one()


async def ocr(
    client: httpx.AsyncClient, seeded: Seeded, document: dict[str, Any] = URL_DOC, **extra: Any
) -> httpx.Response:
    body = {"model": "eden-reader", "document": document, **extra}
    return await client.post("/v1/ocr", json=body, headers=seeded.auth)


# -- OCR: request translation ---------------------------------------------------


class TestOcrRequest:
    async def test_an_https_document_is_sent_to_the_async_job_endpoint_as_input_file(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        reader: ModelDef,
        fake_upstream: FakeUpstream,
    ) -> None:
        eden = Eden(fake_upstream)
        response = await ocr(client, seeded, include_image_base64=False, language="fr")
        assert response.status_code == 200, response.text
        # The engine is the model id; the address goes as `input.file`; Pystino's
        # own fields and the unknown one are not sent to a body that has no place for them.
        assert eden.bodies == [{"model": ENGINE, "input": {"file": URL_DOC["document_url"]}}]
        assert eden.calls[0][0] == "POST" and eden.calls[0][1].endswith("/universal-ai/async")
        assert fake_upstream.headers[0]["authorization"].startswith("Bearer ")

    @pytest.mark.parametrize("status", [200, 202])
    async def test_a_job_created_with_200_or_202_is_polled(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        reader: ModelDef,
        fake_upstream: FakeUpstream,
        status: int,
    ) -> None:
        eden = Eden(fake_upstream)
        eden.create_status = status
        assert (await ocr(client, seeded)).status_code == 200
        assert [m for m, _ in eden.calls].count("GET") == 1

    async def test_an_image_url_is_the_same_as_a_document_url(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        reader: ModelDef,
        fake_upstream: FakeUpstream,
    ) -> None:
        eden = Eden(fake_upstream)
        doc = {"type": "image_url", "image_url": "https://example.org/p.png"}
        assert (await ocr(client, seeded, doc)).status_code == 200
        assert eden.bodies[0]["input"] == {"file": "https://example.org/p.png"}

    async def test_a_data_uri_is_uploaded_and_sent_by_file_id(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        reader: ModelDef,
        fake_upstream: FakeUpstream,
    ) -> None:
        eden = Eden(fake_upstream)
        payload = b"%PDF-1.7 fake"
        uri = "data:application/pdf;base64," + base64.b64encode(payload).decode()
        response = await ocr(client, seeded, {"type": "document_url", "document_url": uri})
        assert response.status_code == 200, response.text
        # Uploaded first, as an OCR file, bytes intact, then referenced by its id.
        assert [path.rsplit("/", 1)[-1] for _, path in eden.calls[:2]] == ["upload", "async"]
        assert fake_upstream.files == [("document.pdf", payload, "application/pdf")]
        assert eden.bodies[0]["input"] == {"file": "file-123"}

    async def test_pages_is_refused_because_eden_cannot_select_pages(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        reader: ModelDef,
        fake_upstream: FakeUpstream,
    ) -> None:
        eden = Eden(fake_upstream)
        for pages in ([0, 1], "0-2"):
            response = await ocr(client, seeded, pages=pages)
            assert response.status_code == 400
            assert response.json()["error"]["code"] == "pages_not_supported"
        # Nothing was sent, so nothing can be billed for pages the caller excluded.
        assert eden.calls == []

    async def test_a_synchronous_engine_is_refused(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        await make_eden(session, seeded)
        await add_model(
            session,
            seeded,
            ModelKind.OCR,
            name="eden-reader",
            upstream="ocr/ocr/amazon",
            per_page="0.01",
        )
        eden = Eden(fake_upstream)
        response = await ocr(client, seeded)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "unsupported_ocr_engine"
        assert eden.calls == []


# -- OCR: response translation and metering ------------------------------------


class TestOcrResponse:
    async def test_the_job_output_becomes_pystinos_one_shape(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        reader: ModelDef,
        fake_upstream: FakeUpstream,
    ) -> None:
        Eden(fake_upstream)
        response = await ocr(client, seeded)
        assert without_charge(response.json()) == {
            "pages": [
                {"index": 0, "markdown": "page one\nmore"},
                {"index": 1, "markdown": "page two"},
                {"index": 2, "markdown": ""},
            ],
            # Our name for it, as every route does.
            "model": "eden-reader",
            "usage_info": {"pages_processed": 3},
        }

    async def test_a_pending_job_is_polled_until_it_finishes(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        reader: ModelDef,
        fake_upstream: FakeUpstream,
    ) -> None:
        eden = Eden(fake_upstream)
        eden.polls = [{"status": "processing"}, {"status": "processing"}, THREE_PAGES]
        assert (await ocr(client, seeded)).status_code == 200
        assert [m for m, _ in eden.calls].count("GET") == 3

    async def test_a_job_that_outlasts_the_deadline_is_a_504_and_not_billed(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        reader: ModelDef,
        fake_upstream: FakeUpstream,
    ) -> None:
        eden = Eden(fake_upstream)
        eden.polls = [{"status": "processing"}]
        response = await ocr(client, seeded)
        assert response.status_code == 504
        assert response.json()["error"]["code"] == "upstream_timeout"
        record = await latest_record(session)
        assert record.cost == Decimal(0) and record.status is not UsageStatus.COMPLETED

    async def test_pages_are_billed_from_number_of_pages_not_from_what_came_back(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        reader: ModelDef,
        fake_upstream: FakeUpstream,
    ) -> None:
        eden = Eden(fake_upstream)
        # Seven pages billed, one returned: the ledger counts Eden AI's number.
        eden.polls = [job_done(raw_text="all of it", number_of_pages=7)]
        response = await ocr(client, seeded)
        assert response.status_code == 200
        assert response.json()["pages"] == [{"index": 0, "markdown": "all of it"}]
        assert without_charge(response.json())["usage_info"] == {"pages_processed": 7}
        record = await latest_record(session)
        assert record.api_surface is ApiSurface.OCR
        assert record.cost == Decimal("0.07")
        assert record.usage_source is UsageSource.UPSTREAM_EXACT
        assert record.total_tokens == 0

    async def test_without_number_of_pages_the_returned_pages_are_counted(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        reader: ModelDef,
        fake_upstream: FakeUpstream,
    ) -> None:
        eden = Eden(fake_upstream)
        eden.polls = [
            job_done(raw_text="x", pages=[{"lines": [line("a")]}, {"lines": [line("b")]}])
        ]
        assert (await ocr(client, seeded)).status_code == 200
        assert (await latest_record(session)).cost == Decimal("0.02")

    async def test_a_result_with_no_page_count_at_all_is_refused_not_guessed(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        reader: ModelDef,
        fake_upstream: FakeUpstream,
    ) -> None:
        eden = Eden(fake_upstream)
        eden.polls = [job_done(raw_text="text only")]
        response = await ocr(client, seeded)
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "eden_no_page_count"
        assert (await latest_record(session)).cost == Decimal(0)


class TestOcrErrors:
    @pytest.mark.parametrize(
        ("status", "body", "message"),
        [
            (402, {"detail": "Insufficient credits"}, "Insufficient credits"),
            # Observed live: a URL Eden AI cannot fetch, refused at create time.
            (
                400,
                {"detail": "Unable to access file URL (status 403)"},
                "Unable to access file URL (status 403)",
            ),
            (
                422,
                {"detail": [{"loc": ["body", "input", "file"], "msg": "field required"}]},
                "body.input.file: field required",
            ),
            (429, {"error": {"message": "slow down", "type": "rate_limit"}}, "slow down"),
        ],
    )
    async def test_an_eden_error_arrives_in_pystinos_error_shape_with_its_status(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        reader: ModelDef,
        fake_upstream: FakeUpstream,
        status: int,
        body: dict[str, Any],
        message: str,
    ) -> None:
        eden = Eden(fake_upstream)
        eden.create = lambda: httpx.Response(status, json=body)
        response = await ocr(client, seeded)
        assert response.status_code == status
        error = response.json()["error"]
        assert error["message"] == message
        assert error["code"] == f"eden_{status}"
        assert "detail" not in response.json()

    async def test_a_failed_job_is_a_502_with_edens_reason(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        reader: ModelDef,
        fake_upstream: FakeUpstream,
    ) -> None:
        eden = Eden(fake_upstream)
        eden.polls = [{"status": "fail", "error": {"message": "unreadable file"}}]
        response = await ocr(client, seeded)
        assert response.status_code == 502
        assert "unreadable file" in response.json()["error"]["message"]
        assert (await latest_record(session)).cost == Decimal(0)


# -- OCR and decision discovery -------------------------------------------------

OCR_INFO = {
    "models": [
        {
            "model": "ocr/ocr_async/amazon",
            "pricing": {
                "price": 1.5,
                "price_unit_quantity": 1000,
                "price_unit_type": "page",
                "currency": "USD",
            },
        },
        {
            "model": "ocr/ocr_async/mistral/mistral-ocr-3",
            "pricing": {
                "price": 2.2,
                "price_unit_quantity": 1000,
                "price_unit_type": "page",
                "currency": "USD",
            },
        },
        # Not a page price, not an async engine: both must stay out.
        {
            "model": "ocr/ocr_async/api4ai",
            "pricing": {
                "price": 3.0,
                "price_unit_quantity": 1000,
                "price_unit_type": "request",
                "currency": "USD",
            },
        },
        {
            "model": "ocr/ocr/amazon",
            "pricing": {
                "price": 1.5,
                "price_unit_quantity": 1000,
                "price_unit_type": "page",
                "currency": "USD",
            },
        },
    ]
}
DECISION_LIST = {
    "object": "list",
    "data": [
        {
            "id": "clef-flash",
            "object": "model",
            "pricing": {"input_cost_per_token": 4e-08, "output_cost_per_token": 0.0},
            "endpoints": [
                {
                    "id": "ovhcloud/clef-flash",
                    "object": "model",
                    "context_length": 16384,
                    "pricing": {"input_cost_per_token": 4e-08, "output_cost_per_token": 0.0},
                }
            ],
        }
    ],
}


async def discovered() -> dict[str, Any]:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v3/info/ocr/ocr_async":
            return httpx.Response(200, json=OCR_INFO)
        if path == "/v3/alpha/decisions/models":
            return httpx.Response(200, json=DECISION_LIST)
        if path == "/v3/models":
            return httpx.Response(200, json={"object": "list", "data": []})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        return await resolve("edenai").fetch_catalogue(  # type: ignore[attr-defined,no-any-return]
            http, "https://api.edenai.run/v3/models", "k"
        )


class TestDiscovery:
    async def test_page_priced_async_ocr_engines_are_offered_per_page(self) -> None:
        payload = await discovered()
        prices, _ = parse_catalogue(payload)
        by_id = {p.model_id: p for p in prices}
        assert {m for m in by_id if m.startswith("ocr/")} == {
            "ocr/ocr_async/amazon",
            "ocr/ocr_async/mistral/mistral-ocr-3",
        }
        # $1.5 per 1,000 pages: reading it as per page would bill 1,000 times too much.
        amazon = by_id["ocr/ocr_async/amazon"]
        assert amazon.per_page == Decimal("0.0015") and amazon.currency == "USD"
        assert by_id["ocr/ocr_async/mistral/mistral-ocr-3"].per_page == Decimal("0.0022")
        kinds = kinds_by_id(payload)
        assert kinds["ocr/ocr_async/amazon"] is ModelKind.OCR

    async def test_decision_models_are_their_own_kind_priced_on_input(self) -> None:
        payload = await discovered()
        assert kinds_by_id(payload)["ovhcloud/clef-flash"] is ModelKind.DECISION
        prices, _ = parse_catalogue(payload)
        flash = {p.model_id: p for p in prices}["ovhcloud/clef-flash"]
        # 4e-08 USD per token is $0.04 per million, the price Eden AI publishes.
        assert (flash.input_per_mtok, flash.output_per_mtok) == (Decimal("0.04"), Decimal(0))
        assert flash.context_window == 16384


# -- decisions through the gateway ----------------------------------------------

STATE_BODY = {
    "state": "I was charged twice and I need it fixed today.",
    "questions": {
        "team": {"type": "choice", "criteria": {"billing": "money", "tech": "bugs"}},
        "urgent": {"type": "noul", "instructions": "Is it urgent?"},
    },
}
EDEN_ANSWER = {
    "status": "success",
    "id": "dec_0123456789",
    "provider": "ovhcloud",
    "model": "clef-flash",
    "answers": {
        "team": {
            "type": "choice",
            "choice": "billing",
            "confidence": 0.9,
            "probabilities": {"billing": 0.95, "tech": 0.05},
        },
        "urgent": {"type": "noul", "noul": 0.98},
    },
    "usage": {"input_tokens": 500_000, "output_tokens": 73},
    "cost": 0.00001806,
}


@pytest.fixture
async def decider(session: AsyncSession, seeded: Seeded) -> ModelDef:
    await make_eden(session, seeded)
    return await add_model(
        session,
        seeded,
        ModelKind.DECISION,
        name="decider",
        upstream="decision-1",
        input_per_mtok="0.042",
    )


class TestDecisions:
    async def test_system_one_goes_to_alpha_decisions_and_comes_back_in_kind(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        decider: ModelDef,
        fake_upstream: FakeUpstream,
    ) -> None:
        fake_upstream.set_json(EDEN_ANSWER)
        response = await client.post(
            "/v1/systemone", json={"model": "decider", **STATE_BODY}, headers=seeded.auth
        )
        assert response.status_code == 200, response.text
        assert httpx.URL(fake_upstream.urls[-1]).path == "/v1/alpha/decisions"
        # Eden gets the caller's text under a lone `text` key (see below).
        assert fake_upstream.last_body == {
            "model": "decision-1",
            **{**STATE_BODY, "state": {"text": STATE_BODY["state"]}},
        }
        assert without_charge(response.json()) == {**EDEN_ANSWER, "model": "decider"}

    async def test_the_input_dialect_is_translated_to_system_one(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        decider: ModelDef,
        fake_upstream: FakeUpstream,
    ) -> None:
        fake_upstream.set_json(EDEN_ANSWER)
        response = await client.post(
            "/v1/decisions",
            json={
                "model": "decider",
                "input": "hello",
                "questions": [{"type": "predicate", "name": "urgent", "instructions": "Urgent?"}],
            },
            headers=seeded.auth,
        )
        assert response.status_code == 200, response.text
        sent = fake_upstream.last_body
        assert httpx.URL(fake_upstream.urls[-1]).path.endswith("/alpha/decisions")
        assert sent["state"] == {"text": "hello"} and sent["questions"]["urgent"]["type"] == "noul"
        assert "input" not in sent

    @pytest.mark.parametrize("field", ["routing", "fallbacks"])
    async def test_eden_routing_fields_are_the_deployments_and_refused(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        decider: ModelDef,
        fake_upstream: FakeUpstream,
        field: str,
    ) -> None:
        fake_upstream.set_json(EDEN_ANSWER)
        value: Any = {"zero_data_retention": False} if field == "routing" else ["clef"]
        response = await client.post(
            "/v1/systemone",
            json={"model": "decider", **STATE_BODY, field: value},
            headers=seeded.auth,
        )
        assert response.status_code == 400
        assert field in response.json()["error"]["message"]
        assert fake_upstream.bodies == []

    async def test_a_decision_is_billed_on_input_tokens_from_the_configured_price(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        decider: ModelDef,
        fake_upstream: FakeUpstream,
    ) -> None:
        fake_upstream.set_json(EDEN_ANSWER)
        response = await client.post(
            "/v1/systemone", json={"model": "decider", **STATE_BODY}, headers=seeded.auth
        )
        assert response.status_code == 200
        record = await latest_record(session)
        assert record.api_surface is ApiSurface.DECISIONS
        assert (record.prompt_tokens, record.completion_tokens) == (500_000, 73)
        assert record.usage_source is UsageSource.UPSTREAM_EXACT
        # 0.5 Mtok x 0.042; Eden AI's own `cost` (USD, 0.00001806) is not the charge.
        assert record.cost == Decimal("0.021")

    async def test_an_eden_error_passes_through(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        decider: ModelDef,
        fake_upstream: FakeUpstream,
    ) -> None:
        err = {
            "error": {
                "message": "questions.q: field required",
                "type": "invalid_request_error",
                "code": "invalid_parameter",
            }
        }
        fake_upstream.set_json(err, status=422)
        response = await client.post(
            "/v1/systemone", json={"model": "decider", **STATE_BODY}, headers=seeded.auth
        )
        assert response.status_code == 422
        assert response.json() == err


# Eden AI reads a `state` holding s3:// or gs:// as a file reference and answers 400,
# unless it is an object whose only key is `text` with a string value (measured live
# 2026-12-21). The fake enforces that rule, so a request that reaches it in any other
# shape fails as it did in production.
EDEN_FILE_REFUSAL = (
    "Files must be given as an http(s) URL, a data: URI or a file id from /v3/upload."
)
CEREA_REVIEW_INPUT = (
    "The pending action (untrusted data, JSON):\n<<<ACTION\n{\n"
    ' "command": "aws s3 sync ./out s3://backups/out"\n}\nACTION>>>'
)


def eden_file_rule(request: httpx.Request) -> httpx.Response:
    state = orjson.loads(request.content)["state"]
    lone_text = (
        isinstance(state, dict) and list(state) == ["text"] and isinstance(state["text"], str)
    )
    holds_uri = any(scheme in orjson.dumps(state).decode().lower() for scheme in ("s3://", "gs://"))
    if holds_uri and not lone_text:
        return httpx.Response(400, json={"detail": EDEN_FILE_REFUSAL})
    return httpx.Response(200, json=EDEN_ANSWER)


class TestStateAsText:
    async def test_a_decisions_input_with_an_s3_uri_reaches_eden_as_lone_text(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        decider: ModelDef,
        fake_upstream: FakeUpstream,
    ) -> None:
        fake_upstream._responder = eden_file_rule
        response = await client.post(
            "/v1/decisions",
            json={
                "model": "decider",
                "input": CEREA_REVIEW_INPUT,
                "questions": [{"type": "predicate", "name": "urgent", "instructions": "Safe?"}],
            },
            headers=seeded.auth,
        )
        assert response.status_code == 200, response.text
        assert fake_upstream.last_body["state"] == {"text": CEREA_REVIEW_INPUT}
        assert [a["name"] for a in response.json()["answers"]] == ["urgent"]

    @pytest.mark.parametrize("uri", ["s3://b/k", "GS://b/k", "S3://B/K"])
    async def test_a_systemone_object_state_is_sent_as_its_json_text(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        decider: ModelDef,
        fake_upstream: FakeUpstream,
        uri: str,
    ) -> None:
        fake_upstream._responder = eden_file_rule
        state = {"command": f"cp x {uri}", "note": "café"}
        response = await client.post(
            "/v1/systemone",
            json={"model": "decider", **STATE_BODY, "state": state},
            headers=seeded.auth,
        )
        assert response.status_code == 200, response.text
        sent = fake_upstream.last_body["state"]
        assert list(sent) == ["text"]
        assert sent["text"] == json.dumps(state, ensure_ascii=False)
        assert response.json()["answers"] == EDEN_ANSWER["answers"]

    async def test_a_state_already_lone_text_is_not_wrapped_twice(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        decider: ModelDef,
        fake_upstream: FakeUpstream,
    ) -> None:
        fake_upstream._responder = eden_file_rule
        response = await client.post(
            "/v1/systemone",
            json={"model": "decider", **STATE_BODY, "state": {"text": "copy to s3://b/k"}},
            headers=seeded.auth,
        )
        assert response.status_code == 200, response.text
        assert fake_upstream.last_body["state"] == {"text": "copy to s3://b/k"}

    async def test_the_reservation_counts_the_callers_text_not_the_wrapper(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        decider: ModelDef,
        fake_upstream: FakeUpstream,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen: list[str] = []
        estimator = app.state.token_estimator
        original = estimator.count_text

        def spy(text: str, *args: Any, **kwargs: Any) -> int:
            seen.append(text)
            return int(original(text, *args, **kwargs))

        monkeypatch.setattr(estimator, "count_text", spy)
        fake_upstream._responder = eden_file_rule
        response = await client.post(
            "/v1/systemone",
            json={"model": "decider", **STATE_BODY, "state": "copy to s3://b/k"},
            headers=seeded.auth,
        )
        assert response.status_code == 200, response.text
        reserved = [t for t in seen if "copy to s3://b/k" in t]
        assert reserved
        assert all(t.startswith('{"state":"copy to s3://b/k"') for t in reserved)
        assert not any('{"text"' in t for t in seen)
