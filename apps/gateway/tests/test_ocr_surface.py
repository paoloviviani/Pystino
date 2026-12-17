"""``POST /v1/ocr``: one surface, metered by the page.

What is pinned here is the part that would otherwise be found on an invoice:
that the page count comes from the counterparty's own `usage_info` and not from
the length of the text it returned, that a page is charged as a unit, that an
OCR model is refused on the surfaces it does not belong to, and that the
document reaches the provider in the shape the caller sent it.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import httpx
import orjson
import pytest
from conftest import FakeUpstream, Seeded
from gateway.models import (
    ApiSurface,
    GroupModelAccess,
    LimitMetric,
    LimitRule,
    LimitScope,
    ModelDef,
    ModelKind,
    ModelPrice,
    Provider,
    UsageRecord,
    UsageSource,
)
from gateway.routers import _metered as metered
from gateway.schemas import OcrRequest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_admin import as_user, make_admin

DOCUMENT = {"type": "document_url", "document_url": "https://example.org/invoice.pdf"}

IBAN = "IT60X0542811101000000123456"


def install_detector(app: Any, findings: list[tuple[str, str]]) -> None:
    """Give the app a detector that finds exactly `(entity_type, needle)`.

    Uses the same fake-detector approach as test_redaction_http: what is under
    test here is the gateway's half — that the extracted text goes through
    detection at all and comes back substituted — not whether Presidio can
    recognise an IBAN, which is Presidio's test and runs in services/redaction.
    """
    from gateway.config import EntityMode, RedactionPolicy, RedactionSettings
    from gateway.redaction.http import HttpDetectionRedactor
    from pydantic import SecretStr

    def handler(request: httpx.Request) -> httpx.Response:
        payload = orjson.loads(request.content)
        out = []
        for index, text in enumerate(payload["texts"]):
            spans = []
            for entity_type, needle in findings:
                start = text.find(needle)
                while start != -1:
                    spans.append(
                        {
                            "start": start,
                            "end": start + len(needle),
                            "entity_type": entity_type,
                            "score": 0.99,
                        }
                    )
                    start = text.find(needle, start + 1)
            out.append({"index": index, "spans": spans})
        return httpx.Response(200, json={"findings": out, "engine": "fake"})

    # No resolver, so the redactor's own policy is the effective one. With a
    # resolver present and no rules written, ADR 0039's default applies and
    # nothing is substituted — correct behaviour, and it would make every
    # assertion below pass against a redactor that does nothing.
    app.state.redaction = None
    app.state.redactor = HttpDetectionRedactor(
        RedactionSettings(
            engine="http",
            endpoint="http://detector:8080",
            placeholder_key=SecretStr("ocr-test-key"),
            # Without this the policy default is "off" and every assertion
            # below would pass against a redactor that does nothing.
            policy=RedactionPolicy(default_mode=EntityMode.ANONYMISE_RESTORE),
        ),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


async def add_ocr_model(
    session: AsyncSession,
    seeded: Seeded,
    *,
    name: str = "reader",
    per_page: str | None = "0.01",
    upstream: str = "mistral-ocr-4.1",
) -> ModelDef:
    model = ModelDef(
        name=name, upstream_model=upstream, provider_id=seeded.provider.id, kind=ModelKind.OCR
    )
    session.add(model)
    await session.flush()
    session.add(
        ModelPrice(
            model_id=model.id,
            # An OCR model that charges nothing per token is the normal case,
            # and zero rates here prove the page charge is not coming from them.
            input_per_mtok=Decimal(0),
            output_per_mtok=Decimal(0),
            per_page=Decimal(per_page) if per_page else None,
            currency="EUR",
        )
    )
    session.add(GroupModelAccess(group_id=seeded.group.id, model_id=model.id))
    await session.commit()
    return model


def ocr_response(pages: int = 3, **extra: Any) -> dict[str, Any]:
    """A response in the shape Cortecs and Mistral document."""
    body: dict[str, Any] = {
        "model": "mistral-ocr-4.1",
        "pages": [
            {"index": index, "markdown": f"page {index} text", "images": []}
            for index in range(pages)
        ],
        "usage_info": {"pages_processed": pages, "credits": 0.03},
    }
    body.update(extra)
    return body


async def latest_record(session: AsyncSession) -> UsageRecord:
    return (
        (
            await session.execute(
                select(UsageRecord).order_by(UsageRecord.created_at.desc()).limit(1)
            )
        )
        .scalars()
        .one()
    )


class TestMetering:
    async def test_pages_are_read_from_usage_info_and_billed(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        """`usage_info.pages_processed`, not `usage`, and not the text length."""
        model = await add_ocr_model(session, seeded, per_page="0.01")
        fake_upstream.set_json(ocr_response(pages=7))

        response = await client.post(
            "/v1/ocr", json={"model": model.name, "document": DOCUMENT}, headers=seeded.auth
        )
        assert response.status_code == 200

        record = await latest_record(session)
        assert record.api_surface is ApiSurface.OCR
        assert record.cost == Decimal("0.07")
        # Exactly known, because the counterparty counted it.
        assert record.usage_source is UsageSource.UPSTREAM_EXACT
        # No tokens on this surface: reporting some would bill one request twice.
        assert record.total_tokens == 0

    async def test_an_unpriced_ocr_model_records_zero_rather_than_guessing(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        """The same rule as an unpriced chat model: no cost ceiling at all, and
        the console's unpriced count is what warns about it."""
        model = await add_ocr_model(session, seeded, name="unpriced", per_page=None)
        fake_upstream.set_json(ocr_response(pages=4))

        response = await client.post(
            "/v1/ocr", json={"model": model.name, "document": DOCUMENT}, headers=seeded.auth
        )
        assert response.status_code == 200
        record = await latest_record(session)
        assert record.cost == Decimal(0)

    async def test_the_document_reaches_the_provider_unchanged(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        """Options are forwarded rather than validated: the set is long,
        provider-specific and grows without us."""
        model = await add_ocr_model(session, seeded, name="passthrough")
        fake_upstream.set_json(ocr_response(pages=1))

        await client.post(
            "/v1/ocr",
            json={
                "model": model.name,
                "document": DOCUMENT,
                "table_format": "html",
                "eu_native": True,
                "confidence_scores_granularity": "page",
            },
            headers=seeded.auth,
        )
        sent = fake_upstream.last_body
        assert sent["document"] == DOCUMENT
        assert sent["table_format"] == "html"
        assert sent["eu_native"] is True
        # The upstream's own model id, not ours.
        assert sent["model"] == "mistral-ocr-4.1"

    async def test_our_model_name_is_echoed_not_the_upstreams(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        """Clients compare the echoed name with what they sent."""
        model = await add_ocr_model(session, seeded, name="ours")
        fake_upstream.set_json(ocr_response(pages=1))

        response = await client.post(
            "/v1/ocr", json={"model": model.name, "document": DOCUMENT}, headers=seeded.auth
        )
        assert response.json()["model"] == "ours"
        record = await latest_record(session)
        assert record.upstream_model == "mistral-ocr-4.1"

    async def test_credits_in_usage_info_do_not_affect_cost(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        """Cortecs reports `usage_info.credits` too. Credits are not money —
        billing stays on `pages_processed` regardless of what `credits` says,
        even when it is wildly different from the page-based charge."""
        model = await add_ocr_model(session, seeded, name="credits-ocr", per_page="0.01")
        fake_upstream.set_json(
            ocr_response(pages=5, usage_info={"pages_processed": 5, "credits": 999})
        )

        response = await client.post(
            "/v1/ocr", json={"model": model.name, "document": DOCUMENT}, headers=seeded.auth
        )
        assert response.status_code == 200
        record = await latest_record(session)
        # 5 pages at 0.01, not anything derived from 999 credits.
        assert record.cost == Decimal("0.05")

    async def test_the_pages_come_back_to_the_caller(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        model = await add_ocr_model(session, seeded, name="passthru2")
        fake_upstream.set_json(ocr_response(pages=2))

        body = (
            await client.post(
                "/v1/ocr", json={"model": model.name, "document": DOCUMENT}, headers=seeded.auth
            )
        ).json()
        assert [page["index"] for page in body["pages"]] == [0, 1]
        assert body["usage_info"]["pages_processed"] == 2


def _ocr_request(**pages_kwargs: Any) -> OcrRequest:
    return OcrRequest.model_validate(
        {
            "model": "m",
            "document": {"type": "document_url", "document_url": "https://x/doc.pdf"},
            **pages_kwargs,
        }
    )


class TestPageCountParsing:
    """`OcrRequest.page_count()` in isolation, away from the database — the
    same reason `TestOcrUsageReader` in test_cost.py stays a pure-function
    test: this is where a wrong answer becomes a wrong reservation."""

    def test_no_selection_is_none(self) -> None:
        assert _ocr_request().page_count() is None

    def test_an_empty_list_is_none_not_zero(self) -> None:
        """Matches the pre-existing `len(body.pages) if body.pages else 1`
        behaviour for a falsy list: the route still floors it to one page."""
        assert _ocr_request(pages=[]).page_count() is None

    def test_a_list_counts_its_own_length(self) -> None:
        assert _ocr_request(pages=[0, 1, 2, 3]).page_count() == 4

    def test_a_range_string_counts_inclusively(self) -> None:
        assert _ocr_request(pages="0-5").page_count() == 6
        assert _ocr_request(pages="3-3").page_count() == 1

    def test_a_malformed_range_raises_at_validation_time(self) -> None:
        import pytest
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            _ocr_request(pages="not-a-range")
        with pytest.raises(ValidationError):
            _ocr_request(pages="5-2")


class TestPageSelection:
    """`pages` accepts a list of indices or an inclusive range string
    ("0-5"), the shape Mistral and Cortecs both document — and the
    reservation must count real pages, never characters in the string."""

    async def test_a_list_reserves_its_own_length(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
        monkeypatch: Any,
    ) -> None:
        """Captures the `worst_case` reservation `_metered.begin` actually
        receives — the exact value the fix in `routers/ocr.py` computes —
        rather than inferring it indirectly through quota admission. (Quota
        here refuses on *pre-existing* window usage, not on a request's own
        size — see the module docstring's "floor, not a ceiling" — so a
        single request's own size cannot be observed by whether it is
        admitted.)"""
        model = await add_ocr_model(session, seeded, name="list-pages", per_page="0.01")
        fake_upstream.set_json(ocr_response(pages=3))
        captured: dict[str, Any] = {}
        original = metered.begin

        async def spy(**kwargs: Any) -> Any:
            captured["pages"] = kwargs["worst_case"].pages
            return await original(**kwargs)

        monkeypatch.setattr(metered, "begin", spy)

        response = await client.post(
            "/v1/ocr",
            json={"model": model.name, "document": DOCUMENT, "pages": [0, 1, 2]},
            headers=seeded.auth,
        )
        assert response.status_code == 200
        assert captured["pages"] == 3

    async def test_a_range_string_reserves_the_true_page_count_not_its_length(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
        monkeypatch: Any,
    ) -> None:
        """`"0-5"` selects 6 pages (inclusive bounds) though the string is 3
        characters long. `len("0-5")` would reserve 3; the true count is 6."""
        model = await add_ocr_model(session, seeded, name="range-pages", per_page="0.01")
        fake_upstream.set_json(ocr_response(pages=6))
        captured: dict[str, Any] = {}
        original = metered.begin

        async def spy(**kwargs: Any) -> Any:
            captured["pages"] = kwargs["worst_case"].pages
            return await original(**kwargs)

        monkeypatch.setattr(metered, "begin", spy)

        response = await client.post(
            "/v1/ocr",
            json={"model": model.name, "document": DOCUMENT, "pages": "0-5"},
            headers=seeded.auth,
        )
        assert response.status_code == 200
        assert captured["pages"] == 6

    async def test_a_wide_range_string_reserves_the_true_page_count(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
        monkeypatch: Any,
    ) -> None:
        """The case named in the brief: `"0-100"` is 101 pages, and
        `len("0-100")` is 6 — the widest gap between the two readings."""
        model = await add_ocr_model(session, seeded, name="wide-range-pages", per_page="0.01")
        fake_upstream.set_json(ocr_response(pages=101))
        captured: dict[str, Any] = {}
        original = metered.begin

        async def spy(**kwargs: Any) -> Any:
            captured["pages"] = kwargs["worst_case"].pages
            return await original(**kwargs)

        monkeypatch.setattr(metered, "begin", spy)

        response = await client.post(
            "/v1/ocr",
            json={"model": model.name, "document": DOCUMENT, "pages": "0-100"},
            headers=seeded.auth,
        )
        assert response.status_code == 200
        assert captured["pages"] == 101

    async def test_usage_actually_accumulates_by_true_pages_across_requests(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        fake_upstream: FakeUpstream,
    ) -> None:
        """End-to-end proof the fix matters: a first request settles its real
        cost from a range selection, and a second request is then refused
        against a ceiling that only the *true* page count — not `len()` of
        the range string — would actually reach."""
        model = await add_ocr_model(session, seeded, name="accum-range", per_page="0.01")
        async with session_factory() as rule_session:
            rule_session.add(
                LimitRule(
                    name="six pages worth",
                    scope=LimitScope.GROUP,
                    scope_id=seeded.group.id,
                    metric=LimitMetric.COST,
                    window_seconds=3600,
                    # The range "0-5" is six pages (0.06), which the cap must
                    # hold for the first request to start at all (P50: a request
                    # whose minimum exceeds the headroom is refused). Once it
                    # settles at its true 0.06 a one-page request (0.01) no
                    # longer fits in 0.065; settled at len("0-5") == 3 pages
                    # (0.03) it would, and the second request below would be
                    # admitted. Only the true count makes it fail.
                    limit_value=Decimal("0.065"),
                )
            )
            await rule_session.commit()
        fake_upstream.set_json(ocr_response(pages=6))

        first = await client.post(
            "/v1/ocr",
            json={"model": model.name, "document": DOCUMENT, "pages": "0-5"},
            headers=seeded.auth,
        )
        assert first.status_code == 200

        second = await client.post(
            "/v1/ocr",
            json={"model": model.name, "document": DOCUMENT, "pages": [0]},
            headers=seeded.auth,
        )
        assert second.status_code == 429

    async def test_a_malformed_range_is_refused_with_a_clear_400(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        model = await add_ocr_model(session, seeded, name="bad-range")

        response = await client.post(
            "/v1/ocr",
            json={"model": model.name, "document": DOCUMENT, "pages": "start-end"},
            headers=seeded.auth,
        )
        assert response.status_code == 400
        assert "pages" in response.json()["error"]["message"]

    async def test_a_backwards_range_is_refused_with_a_clear_400(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        model = await add_ocr_model(session, seeded, name="backwards-range")

        response = await client.post(
            "/v1/ocr",
            json={"model": model.name, "document": DOCUMENT, "pages": "5-2"},
            headers=seeded.auth,
        )
        assert response.status_code == 400


class TestIncludeImageBase64:
    """`include_image_base64` is a declared field now, not a stray that
    happened to survive `extra="allow"` — the local extractor is fine
    returning no images, but the field itself must be a known part of the
    contract rather than silently dropped."""

    def test_it_is_a_declared_field_not_an_extra(self) -> None:
        request = OcrRequest.model_validate(
            {
                "model": "m",
                "document": {"type": "document_url", "document_url": "https://x/doc.pdf"},
                "include_image_base64": True,
            }
        )
        assert request.include_image_base64 is True
        assert "include_image_base64" not in (request.model_extra or {})

    async def test_accepted_on_the_local_extractor_path_which_returns_no_images(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        extractor = FakeExtractor()
        app.state.control_http = extractor.client()
        model = await add_local_model(session, seeded, name="local-images")

        response = await client.post(
            "/v1/ocr",
            json={
                "model": model.name,
                "document": {"type": "document_url", "document_url": INLINE_DOCX},
                "include_image_base64": True,
            },
            headers=seeded.auth,
        )
        assert response.status_code == 200
        assert "images" not in response.json()["pages"][0]

    async def test_forwarded_to_a_proxied_upstream(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        model = await add_ocr_model(session, seeded, name="images-upstream")
        fake_upstream.set_json(ocr_response(pages=1))

        await client.post(
            "/v1/ocr",
            json={
                "model": model.name,
                "document": DOCUMENT,
                "include_image_base64": True,
            },
            headers=seeded.auth,
        )
        assert fake_upstream.last_body["include_image_base64"] is True


class TestRefusals:
    async def test_a_chat_model_is_refused_here(
        self, client: httpx.AsyncClient, seeded: Seeded
    ) -> None:
        """Sent to the right route rather than forwarded to fail upstream with a
        provider-specific error nobody can act on."""
        response = await client.post(
            "/v1/ocr", json={"model": seeded.model.name, "document": DOCUMENT}, headers=seeded.auth
        )
        assert response.status_code == 400
        assert "/v1/chat/completions" in response.text

    async def test_an_ocr_model_is_refused_on_the_chat_route(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        model = await add_ocr_model(session, seeded, name="reader2")
        response = await client.post(
            "/v1/chat/completions",
            json={"model": model.name, "messages": [{"role": "user", "content": "hi"}]},
            headers=seeded.auth,
        )
        assert response.status_code == 400
        assert "/v1/ocr" in response.text

    async def test_a_document_with_no_location_is_refused(
        self, client: httpx.AsyncClient, seeded: Seeded, session: AsyncSession
    ) -> None:
        model = await add_ocr_model(session, seeded, name="reader3")
        response = await client.post(
            "/v1/ocr",
            json={"model": model.name, "document": {"type": "document_url"}},
            headers=seeded.auth,
        )
        assert response.status_code == 400

    async def test_a_model_nobody_granted_is_invisible(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        """The allowlist holds on this surface too: absence of a grant means no
        access, and the answer must not distinguish "exists" from "yours"."""
        model = ModelDef(
            name="ungranted",
            upstream_model="mistral-ocr-4.1",
            provider_id=seeded.provider.id,
            kind=ModelKind.OCR,
        )
        session.add(model)
        await session.commit()

        response = await client.post(
            "/v1/ocr", json={"model": "ungranted", "document": DOCUMENT}, headers=seeded.auth
        )
        assert response.status_code == 404


# --------------------------------------------------------------------------
# The local backend
# --------------------------------------------------------------------------

INLINE_DOCX = (
    "data:application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    ";base64,UEsDBBQAAAAIAA=="
)


class FakeExtractor:
    """The extraction service, answering on the control-plane client."""

    def __init__(self, engines: tuple[str, ...] = ("markitdown", "ocr", "docling")) -> None:
        self.bodies: list[bytes] = []
        self.headers: list[httpx.Headers] = []
        #: What `/healthz` reports the extractor can run (`extractor_engines`).
        self.engines = engines
        self._payload: dict[str, Any] = {
            "kind": "text",
            "text": "Invoice for Luca Bianchi",
            "extractor": "markitdown",
            "pages": 0,
        }

    def set(self, **payload: Any) -> None:
        self._payload = payload

    def client(self) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path == "/healthz":
                return httpx.Response(200, json={"extractor_engines": list(self.engines)})
            self.bodies.append(request.content)
            self.headers.append(request.headers)
            return httpx.Response(200, json=self._payload)

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class SlowExtractor:
    """An extractor that takes `seconds` to answer, without sleeping.

    The handler honours the timeout httpx would have applied to the request
    (`request.extensions["timeout"]`): if the simulated duration exceeds the read
    timeout it raises `ReadTimeout`, exactly what a real slow server does to a
    client with a short deadline.
    """

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.read_timeouts: list[float | None] = []

    def client(self) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            read = request.extensions["timeout"]["read"]
            self.read_timeouts.append(read)
            if read is not None and self.seconds > read:
                raise httpx.ReadTimeout("simulated slow extraction", request=request)
            return httpx.Response(
                200,
                json={
                    "kind": "text",
                    "text": "slow but fine",
                    "extractor": "markitdown",
                    "pages": 50,
                },
            )

        # The control-plane client's own default: what production had.
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler), timeout=httpx.Timeout(10.0)
        )


async def add_local_model(
    session: AsyncSession,
    seeded: Seeded,
    *,
    name: str = "local-reader",
    per_page: str | None = "0.001",
) -> ModelDef:
    """A model whose provider is this deployment's own extractor."""
    provider = Provider(
        name=f"{name}-provider",
        base_url="http://extractor:8080",
        plugin="extractor",
    )
    session.add(provider)
    await session.flush()
    model = ModelDef(
        name=name, upstream_model="markitdown", provider_id=provider.id, kind=ModelKind.OCR
    )
    session.add(model)
    await session.flush()
    session.add(
        ModelPrice(
            model_id=model.id,
            input_per_mtok=Decimal(0),
            output_per_mtok=Decimal(0),
            per_page=Decimal(per_page) if per_page else None,
            currency="EUR",
        )
    )
    session.add(GroupModelAccess(group_id=seeded.group.id, model_id=model.id))
    await session.commit()
    return model


class TestLocalBackend:
    async def test_the_document_never_leaves_the_deployment(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        """The whole point of the local backend: no provider is called at all."""
        extractor = FakeExtractor()
        app.state.control_http = extractor.client()
        model = await add_local_model(session, seeded)

        response = await client.post(
            "/v1/ocr",
            json={
                "model": model.name,
                "document": {"type": "document_url", "document_url": INLINE_DOCX},
            },
            headers=seeded.auth,
        )
        assert response.status_code == 200
        # The extractor saw the bytes; the upstream saw nothing.
        assert extractor.bodies, "the extraction service was not called"
        assert not fake_upstream.bodies

        body = response.json()
        assert body["pages"][0]["markdown"] == "Invoice for Luca Bianchi"
        assert body["extractor"] == "markitdown"
        assert body["model"] == model.name

    async def test_the_ledger_records_the_extractor_and_no_substitution(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        """Found on the live deployment, in a report nobody could explain.

        The reports screen said "2 request(s) were served by a substitute model
        and priced at the requested model's price, so this total may not match
        the provider's invoice for them" — for a locally-extracted document
        that cost nothing and had no counterparty to invoice it.

        The cause: this branch built its response with the *client-facing*
        model name, and the recorder reads the served model out of that same
        dict. So it compared `local-documents` against `markitdown` — two names
        for one thing — and recorded a substitution that never happened.
        """
        extractor = FakeExtractor()
        app.state.control_http = extractor.client()
        model = await add_local_model(session, seeded)

        response = await client.post(
            "/v1/ocr",
            json={
                "model": model.name,
                # A data: URL, because the local backend refuses to fetch one.
                "document": {"type": "document_url", "document_url": INLINE_DOCX},
            },
            headers=seeded.auth,
        )
        assert response.status_code == 200
        # The caller still compares the echoed name with what they sent.
        assert response.json()["model"] == model.name

        record = await latest_record(session)
        assert record.upstream_model == model.upstream_model
        assert record.model_substituted is False

    async def test_a_url_is_refused_rather_than_fetched(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        """A security decision, not a missing feature: fetching a caller-supplied
        URL from the gateway is server-side request forgery against our own
        network."""
        extractor = FakeExtractor()
        app.state.control_http = extractor.client()
        model = await add_local_model(session, seeded, name="local-url")

        response = await client.post(
            "/v1/ocr",
            json={
                "model": model.name,
                "document": {"type": "document_url", "document_url": "http://169.254.169.254/"},
            },
            headers=seeded.auth,
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "document_url_not_supported"
        # Nothing was fetched, by us or by anyone.
        assert not extractor.bodies

    async def test_a_scan_is_refused_with_the_reason_not_an_empty_success(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        """An empty `pages` array is indistinguishable from a blank document, so
        a caller that indexed it would have indexed nothing and not known."""
        extractor = FakeExtractor()
        extractor.set(kind="no_text_layer", text="", extractor="markitdown", pages=12)
        app.state.control_http = extractor.client()
        model = await add_local_model(session, seeded, name="local-scan")

        response = await client.post(
            "/v1/ocr",
            json={
                "model": model.name,
                "document": {"type": "document_url", "document_url": INLINE_DOCX},
            },
            headers=seeded.auth,
        )
        assert response.status_code == 422
        body = response.json()
        assert body["error"]["code"] == "no_text_layer"
        # It names the next step rather than just failing.
        assert "OCR model" in body["error"]["message"]

    async def test_the_extractors_reason_reaches_the_caller(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        """The extractor says *why* — which format, what to do — and a generic
        "not supported" in its place sends the caller guessing."""
        extractor = FakeExtractor()
        extractor.set(
            kind="unsupported",
            text="",
            extractor="",
            pages=0,
            detail="old PowerPoint .ppt (pre-2007) is not supported; save as .pptx",
        )
        app.state.control_http = extractor.client()
        model = await add_local_model(session, seeded, name="local-ppt")

        response = await client.post(
            "/v1/ocr",
            json={
                "model": model.name,
                "document": {"type": "document_url", "document_url": INLINE_DOCX},
            },
            headers=seeded.auth,
        )
        assert response.status_code == 422
        error = response.json()["error"]
        assert error["code"] == "unsupported_document"
        assert "old PowerPoint .ppt" in error["message"]
        assert "save as .pptx" in error["message"]

    async def test_an_unreadable_documents_reason_is_appended_to_the_generic_text(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        extractor = FakeExtractor()
        extractor.set(
            kind="unreadable",
            text="",
            extractor="",
            pages=0,
            detail="this old Word .doc is password-protected; remove the password and resend",
        )
        app.state.control_http = extractor.client()
        model = await add_local_model(session, seeded, name="local-locked")

        response = await client.post(
            "/v1/ocr",
            json={
                "model": model.name,
                "document": {"type": "document_url", "document_url": INLINE_DOCX},
            },
            headers=seeded.auth,
        )
        message = response.json()["error"]["message"]
        assert "could not be opened" in message
        assert "password-protected" in message

    async def test_a_scan_returns_page_images_when_asked(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        """The frozen contract with the chat: 200, empty text, page images."""
        extractor = FakeExtractor()
        extractor.set(
            kind="text",
            text="Cover sheet",
            extractor="pypdfium2",
            pages=30,
            page_texts=["Cover sheet", "", ""],
            page_images=[
                {"page": 2, "mime": "image/jpeg", "data": "QUJD"},
                {"page": 3, "mime": "image/jpeg", "data": "REVG"},
            ],
            images_truncated=True,
        )
        app.state.control_http = extractor.client()
        model = await add_local_model(session, seeded, name="local-scan-images")

        response = await client.post(
            "/v1/ocr",
            json={
                "model": model.name,
                "document": {"type": "document_url", "document_url": INLINE_DOCX},
                "page_images": {"max_pages": 500, "long_side": 9000},
            },
            headers=seeded.auth,
        )
        assert response.status_code == 200
        body = response.json()
        # One entry per PDF page, in order: text where there is text.
        assert [(p["index"], p["markdown"]) for p in body["pages"]] == [
            (0, "Cover sheet"),
            (1, ""),
            (2, ""),
        ]
        assert body["page_images"] == [
            {"page": 2, "mime": "image/jpeg", "data": "QUJD"},
            {"page": 3, "mime": "image/jpeg", "data": "REVG"},
        ]
        assert body["usage_info"]["pages_processed"] == 3
        assert body["page_count"] == 30
        assert body["truncated"] is True
        assert body["model"] == model.name
        # Asked for 500 pages at 9000px: clamped to 50 at 2048 on the way out.
        assert extractor.headers[-1]["x-page-images"] == "50"
        assert extractor.headers[-1]["x-page-image-long-side"] == "2048"

    async def test_a_scan_without_the_request_is_still_refused(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        extractor = FakeExtractor()
        extractor.set(kind="no_text_layer", text="", extractor="markitdown", pages=3)
        app.state.control_http = extractor.client()
        model = await add_local_model(session, seeded, name="local-scan-plain")

        response = await client.post(
            "/v1/ocr",
            json={
                "model": model.name,
                "document": {"type": "document_url", "document_url": INLINE_DOCX},
            },
            headers=seeded.auth,
        )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "no_text_layer"
        assert "x-page-images" not in extractor.headers[-1]

    async def test_page_images_are_not_forwarded_to_a_remote_provider(self) -> None:
        from gateway.schemas import OcrRequest

        request = OcrRequest.model_validate(
            {
                "model": "m",
                "document": {"type": "document_url", "document_url": "https://x/y.pdf"},
                "page_images": {"max_pages": 5},
            }
        )
        assert "page_images" not in request.upstream_payload(upstream_model="up")

    async def test_a_refused_document_is_not_charged(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        extractor = FakeExtractor()
        extractor.set(kind="unsupported", text="", extractor="", pages=0)
        app.state.control_http = extractor.client()
        model = await add_local_model(session, seeded, name="local-unsupported")

        await client.post(
            "/v1/ocr",
            json={
                "model": model.name,
                "document": {"type": "document_url", "document_url": INLINE_DOCX},
            },
            headers=seeded.auth,
        )
        record = await latest_record(session)
        assert record.cost == Decimal(0)

    async def test_a_pdf_page_count_is_billed_locally(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        """A deployment may price its own extractor — an internal chargeback —
        and the count comes from the document, never from the text length."""
        extractor = FakeExtractor()
        extractor.set(kind="text", text="page one page two", extractor="markitdown", pages=2)
        app.state.control_http = extractor.client()
        model = await add_local_model(session, seeded, name="local-priced", per_page="0.001")

        response = await client.post(
            "/v1/ocr",
            json={
                "model": model.name,
                "document": {"type": "document_url", "document_url": INLINE_DOCX},
            },
            headers=seeded.auth,
        )
        assert response.json()["usage_info"]["pages_processed"] == 2
        record = await latest_record(session)
        assert record.cost == Decimal("0.002")

    async def test_a_format_without_pages_reports_zero_not_one(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        """A spreadsheet has no pages until something picks a paper size.
        Reporting one would be a billing figure invented to look tidy."""
        extractor = FakeExtractor()
        extractor.set(kind="text", text="a,b,c", extractor="markitdown", pages=0)
        app.state.control_http = extractor.client()
        model = await add_local_model(session, seeded, name="local-sheet", per_page="0.001")

        response = await client.post(
            "/v1/ocr",
            json={
                "model": model.name,
                "document": {"type": "document_url", "document_url": INLINE_DOCX},
            },
            headers=seeded.auth,
        )
        assert response.json()["usage_info"]["pages_processed"] == 0
        record = await latest_record(session)
        assert record.cost == Decimal(0)

    async def test_an_extractor_that_is_down_is_a_502_like_any_provider(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no route to host")

        app.state.control_http = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
        model = await add_local_model(session, seeded, name="local-down")

        response = await client.post(
            "/v1/ocr",
            json={
                "model": model.name,
                "document": {"type": "document_url", "document_url": INLINE_DOCX},
            },
            headers=seeded.auth,
        )
        assert response.status_code == 502


# --------------------------------------------------------------------------
# The response is the sensitive half
# --------------------------------------------------------------------------


class TestResponseRedaction:
    """Extraction is where a picture of a document becomes searchable text.

    Every other surface redacts the request and restores placeholders on the
    way back. Here the document left as bytes or as a URL — with a URL we never
    held it — so the only place PII can be caught is the response, and these
    assert it is caught there.
    """

    async def test_extracted_text_is_redacted_before_the_caller_sees_it(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        install_detector(app, [("IBAN_CODE", IBAN)])
        model = await add_ocr_model(session, seeded, name="redacted-ocr")
        fake_upstream.set_json(
            {
                "model": "mistral-ocr-4.1",
                "pages": [{"index": 0, "markdown": f"Pay to {IBAN} immediately."}],
                "usage_info": {"pages_processed": 1},
            }
        )

        response = await client.post(
            "/v1/ocr", json={"model": model.name, "document": DOCUMENT}, headers=seeded.auth
        )
        assert response.status_code == 200
        markdown = response.json()["pages"][0]["markdown"]
        assert IBAN not in markdown
        assert "<IBAN_CODE_" in markdown

    async def test_the_row_records_what_the_response_cost_and_what_it_hid(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        """The count is discovered after the row is created, so it has to be
        written at settle — a row saying zero for a request that had one
        replaced is worse than one saying nothing."""
        install_detector(app, [("IBAN_CODE", IBAN)])
        model = await add_ocr_model(session, seeded, name="counted-ocr", per_page="0.01")
        fake_upstream.set_json(
            {
                "model": "mistral-ocr-4.1",
                "pages": [{"index": 0, "markdown": f"Pay {IBAN}."}],
                "usage_info": {"pages_processed": 2},
            }
        )

        await client.post(
            "/v1/ocr", json={"model": model.name, "document": DOCUMENT}, headers=seeded.auth
        )
        record = await latest_record(session)
        assert record.redacted_entity_count == 1
        assert record.redaction_engine is not None
        # Charged for what was read, whatever was then hidden.
        assert record.cost == Decimal("0.02")

    async def test_every_page_is_walked_not_only_the_first(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        install_detector(app, [("IBAN_CODE", IBAN)])
        model = await add_ocr_model(session, seeded, name="multipage-ocr")
        fake_upstream.set_json(
            {
                "model": "mistral-ocr-4.1",
                "pages": [
                    {"index": 0, "markdown": "cover page"},
                    {"index": 1, "markdown": f"account {IBAN}"},
                ],
                "usage_info": {"pages_processed": 2},
            }
        )

        body = (
            await client.post(
                "/v1/ocr", json={"model": model.name, "document": DOCUMENT}, headers=seeded.auth
            )
        ).json()
        assert IBAN not in orjson.dumps(body).decode()

    async def test_locally_extracted_text_is_redacted_too(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        """The local path is not a shortcut past the policy: a document read
        here still has its text inspected before it is handed over."""
        extractor = FakeExtractor()
        extractor.set(kind="text", text=f"Transfer to {IBAN}", extractor="markitdown", pages=1)
        app.state.control_http = extractor.client()
        install_detector(app, [("IBAN_CODE", IBAN)])
        model = await add_local_model(session, seeded, name="local-redacted")

        response = await client.post(
            "/v1/ocr",
            json={
                "model": model.name,
                "document": {"type": "document_url", "document_url": INLINE_DOCX},
            },
            headers=seeded.auth,
        )
        assert response.status_code == 200
        assert IBAN not in response.json()["pages"][0]["markdown"]

    async def test_a_clean_document_is_returned_untouched(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        install_detector(app, [])
        model = await add_ocr_model(session, seeded, name="clean-ocr")
        fake_upstream.set_json(
            {
                "model": "mistral-ocr-4.1",
                "pages": [{"index": 0, "markdown": "Minutes of the meeting."}],
                "usage_info": {"pages_processed": 1},
            }
        )

        body = (
            await client.post(
                "/v1/ocr", json={"model": model.name, "document": DOCUMENT}, headers=seeded.auth
            )
        ).json()
        assert body["pages"][0]["markdown"] == "Minutes of the meeting."
        record = await latest_record(session)
        assert record.redacted_entity_count == 0


def test_the_wire_contract_accepts_the_ocr_kind() -> None:
    """Found live, not by a test.

    `ModelCreateRequest.kind` is a `Literal` spelled out by hand, so adding a
    value to `ModelKind` left the API answering "kind: Input should be 'chat',
    'embedding' or 'image'". An OCR model was impossible to create through the
    API or the console while the surface that serves them worked perfectly —
    which is why this asserts the two agree rather than trusting that they do.
    """
    from gateway.models import ModelKind
    from gateway.schemas import ModelCreateRequest, ModelUpdateRequest

    for kind in ModelKind:
        assert (
            ModelCreateRequest(
                name=f"m-{kind.value}",
                upstream_model="x",
                provider_id=uuid.uuid4(),
                kind=kind.value,
            ).kind
            == kind.value
        )
        assert ModelUpdateRequest(kind=kind.value).kind == kind.value


class TestDiscoverAgainstTheBuiltInExtractor:
    """Found in the console, on a phone: pressing Discover on the local
    extractor answered

        Could not read the provider catalogue: could not fetch
        http://extractor:8080/models: 404 Not Found

    — an error naming a URL the operator never typed, for the one provider that
    cannot have a catalogue endpoint because it is not a counterparty. A plugin
    that *is* the thing being served answers the question itself.
    """

    async def test_it_offers_its_own_model_instead_of_failing(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        session_factory: Any,
    ) -> None:

        provider = Provider(
            name="local-extractor", base_url="http://extractor:8080", plugin="extractor"
        )
        session.add(provider)
        await session.commit()

        # No transport for /models at all: if the route reaches for the network
        # this fails, which is the point.
        def refuse(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"the route fetched {request.url}")

        app.state.control_http = httpx.AsyncClient(transport=httpx.MockTransport(refuse))

        as_user(app, await make_admin(session_factory, seeded))
        response = await client.get(f"/api/admin/models/discover?provider_id={provider.id}")
        assert response.status_code == 200
        body = response.json()
        offered = {row["upstream_model"] for row in body["available"]}
        assert offered == {"markitdown", "markitdown-ocr", "docling"}

    async def test_its_model_is_offered_as_ocr_and_unpriced(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        session_factory: Any,
    ) -> None:
        """Unpriced rather than free: what a deployment charges for reading a
        document locally is nobody else's decision, and a rate invented here
        would be a ledger figure with no source."""

        provider = Provider(
            name="local-extractor-2", base_url="http://extractor:8080", plugin="extractor"
        )
        session.add(provider)
        await session.commit()

        as_user(app, await make_admin(session_factory, seeded))
        response = await client.get(f"/api/admin/models/discover?provider_id={provider.id}")
        row = response.json()["available"][0]
        assert row["kind"] == "ocr"
        assert row["input_per_mtok"] is None
        assert row["per_page"] is None
        assert row["blocked_reason"] is not None


class TestSlowExtraction:
    async def test_a_24_second_extraction_succeeds_on_the_default_timeout(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        """Regression: a 50-page PDF took ~24 s and the shared 10 s control
        client cut it off, so a successful extraction surfaced as a 502."""
        extractor = SlowExtractor(24.0)
        app.state.control_http = extractor.client()
        model = await add_local_model(session, seeded, name="local-slow")

        response = await client.post(
            "/v1/ocr",
            json={
                "model": model.name,
                "document": {"type": "document_url", "document_url": INLINE_DOCX},
            },
            headers=seeded.auth,
        )
        assert response.status_code == 200, response.text
        assert response.json()["pages"][0]["markdown"] == "slow but fine"
        assert extractor.read_timeouts == [180.0]

    async def test_a_timeout_says_which_setting_to_raise(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        app.state.settings.extractor.timeout_seconds = 5.0
        app.state.control_http = SlowExtractor(24.0).client()
        model = await add_local_model(session, seeded, name="local-timeout")

        with caplog.at_level("WARNING", logger="gateway.extraction"):
            response = await client.post(
                "/v1/ocr",
                json={
                    "model": model.name,
                    "document": {"type": "document_url", "document_url": INLINE_DOCX},
                },
                headers=seeded.auth,
            )
        assert response.status_code == 502
        assert "GATEWAY_EXTRACTOR__TIMEOUT_SECONDS" in response.json()["error"]["message"]
        warned = [r.getMessage() for r in caplog.records if "timed out" in r.getMessage()]
        assert warned and "GATEWAY_EXTRACTOR__TIMEOUT_SECONDS" in warned[0]
        assert "limit 5s" in warned[0]


class TestReadPipelinesDoNotRedact:
    """P33: a read pipeline chooses a reader or refuses; it hides nothing in the returned text."""

    async def test_a_stored_read_rule_with_a_redact_with_policy_leaves_the_text_alone(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        session_factory: Any,
        fake_upstream: FakeUpstream,
    ) -> None:
        from gateway.config import EntityPolicy
        from privacy_helpers import add_pipeline, add_policy

        resolver = app.state.redaction
        install_detector(app, [("IBAN_CODE", IBAN)])
        # The resolver is back, so only a pipeline's policy (or the deployment's, which hides
        # nothing) can redact: what this asserts is that the read pipeline's does not.
        app.state.redaction = resolver
        pid = await add_policy(
            app, session_factory, "Ibans", entities={"IBAN_CODE": EntityPolicy()}
        )
        # A row as an older gateway stored it, before migration 0088 strips it.
        await add_pipeline(
            app,
            session_factory,
            "read",
            "Files",
            otherwise={"level": "default", "redact_with": str(pid)},
        )
        rules = app.state.privacy.pipelines_of("extract")[0].rules
        assert rules and all(not r.policies and r.mode == "off" for r in rules)
        model = await add_ocr_model(session, seeded, name="plain-ocr")
        fake_upstream.set_json(
            {
                "model": "mistral-ocr-4.1",
                "pages": [{"index": 0, "markdown": f"Pay to {IBAN} immediately."}],
                "usage_info": {"pages_processed": 1},
            }
        )
        response = await client.post(
            "/v1/ocr", json={"model": model.name, "document": DOCUMENT}, headers=seeded.auth
        )
        assert response.status_code == 200
        assert response.json()["pages"][0]["markdown"] == f"Pay to {IBAN} immediately."
