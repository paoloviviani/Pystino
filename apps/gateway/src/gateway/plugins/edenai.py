"""Eden AI: a unified gateway to many model vendors behind an OpenAI-shaped API.

Read from Eden AI's documentation and its public model lists on 2026-12-03
(sources in ``catalogue_data/providers.d/edenai.yaml``), and confirmed on
2026-12-03 with the owner's short-lived key: streamed chat usage (a usage object
on the last chunk before ``[DONE]`` when ``stream_options.include_usage`` is sent),
the async OCR job and the System One decision call, as recorded below. Everything
else behind a key (embeddings, transcription, rerank, images, the upload route, a
failed job) is as documented, not observed. The unauthenticated ``GET /v3/models``
family was observed without a key.

Findings that drive the code:

* **The base URL is ``https://api.edenai.run/v3``.** Chat completions, embeddings,
  ``/audio/transcriptions``, ``/images/generations`` and ``/rerank`` hang off it
  in the OpenAI (rerank: Cohere v2) shape, Bearer auth, so the generic request
  handling applies unchanged. An EU host, ``https://api.eu.edenai.run/v3``, is
  the same API with the same key, restricted to EU-cleared providers.
* **The model list is not OpenAI's.** ``GET /v3/models`` answers
  ``{"object": "list", "data": [...]}`` but each entry carries ``pricing`` in **USD
  per token** (``input_cost_per_token``), ``capabilities`` (``supports_*`` flags
  and modalities), ``context_length`` and ``max_output_tokens``, and the chat,
  embedding and transcription models are on separate lists. The default parser
  would read none of the prices (wrong key names, wrong unit), so ``fetch_catalogue``
  reshapes them. A model id is a routable name (``gpt-5.6-sol``, ``~claude-sonnet-latest``,
  Eden picks the provider) or ``provider/model`` (pins one). Each name's endpoints
  are nested in it, with their own rates. Discovery offers the pinned
  ``provider/model`` ids, priced exactly; bare names only on request
  (``?routed=true``), priced at the **highest** of their endpoints' rates.
* **OCR is Eden AI's own shape, translated both ways** (``ocr`` below, ADR 0083).
  Eden AI runs OCR through ``POST /v3/universal-ai`` (``ocr/ocr/{provider}``, sync)
  and ``POST /v3/universal-ai/async`` (``ocr/ocr_async/{provider}[/{model}]``, a job
  polled at ``GET /v3/universal-ai/async/{id}``). Only the async engines are offered:
  the sync response is ``{text, bounding_boxes}`` with no page count, and OCR is
  metered per page, so a page count would have to be guessed; the async response
  carries ``number_of_pages`` and ``pages``. Sources: the OCR pages
  ``/v3/expert-models/features/ocr/ocr.md`` and ``.../ocr-async.md``,
  ``GET /v3/info/ocr/ocr_async`` (the engines and their per-page USD prices, no key
  needed), the universal-ai OpenAPI reference and ``/v3/llms/file-upload.md``, all
  read 2026-12-03. **Observed live 2026-12-03**: create answers ``processing`` with a
  ``public_id`` (HTTP 200 or 202, both accepted), the poll answers ``success`` with
  ``output {number_of_pages, pages, raw_text}`` and ``cost`` (0.0015 for one page at
  $1.5 per 1,000), a bare https URL in ``input.file`` works, and a URL Eden AI cannot
  fetch is refused at create time as ``{"detail": "Unable to access file URL (status
  403)"}``. Not observed: the ``/v3/upload`` route and a ``fail`` job.
* **Decisions are System One, so they map directly** (``decisions`` below, ADR
  0100). Eden AI's ``POST /v3/alpha/decisions`` takes TypeSafe's System One body
  (``state`` and a ``questions`` object of ``noul`` / ``choice`` / ``score``) and
  answers ``{status, id, model, answers, usage: {input_tokens, output_tokens}, cost,
  provider}`` (observed live 2026-12-03 on ``clef-flash``). The
  list is ``GET /v3/alpha/decisions/models``, shaped like the chat list. Source:
  ``/v3/llms/decisions.md`` (marked **alpha** by Eden AI), read 2026-12-03.
  **Observed live 2026-12-21: a ``state`` containing ``s3://`` or ``gs://`` (any
  case) is refused with HTTP 400 "Files must be given as an http(s) URL, a data:
  URI or a file id from /v3/upload."**, whether ``state`` is a string, an array
  or an object with any key but ``text``, nested or not (Eden reads it as a file
  reference). Cerea's command reviewer sends ``aws s3 sync ./out s3://backups/out``
  inside its text, so it hit this. An object whose **only** key is ``text`` with a
  string value is accepted (200) and the model reads it (input tokens rise with
  the text); other schemes (http(s), ftp, file, az, hf) are never refused, and
  Melious accepts all of it. So the plugin sets ``state_as_text``: the gateway sends
  ``state`` as ``{"text": <string>}`` (an object or array serialised to JSON
  text), the content unchanged.
* **Cost is read, and is billed only when a provider is set to pass it through.** A
  non-streamed chat response carries a top-level ``cost`` (USD; observed
  2026-12-03), and so does the last stream chunk, the one with ``usage`` (observed
  2026-12-19 with a sandbox key, whose mock model answered ``0``: the field is
  proven, the amounts, rounding and any Eden AI fee in it are not). It sits beside
  ``usage``, not in it, so the recorder hands it to ``read_reported_cost`` under
  ``cost_beside_usage``. A speech reply has no body to carry it: see
  ``read_speech_headers``. The default stays the configured prices; a provider whose
  billing mode is ``provider_reported`` is charged this figure, converted from USD.
  OCR polls and decisions carry a cost too and are not read here.
"""

from __future__ import annotations

import base64
import binascii
import time
from collections.abc import Mapping
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import anyio

from gateway.plugins.base import (
    DIALECT_SYSTEMONE,
    DecisionSupport,
    ProviderKind,
    ReportedCost,
)
from gateway.plugins.generic import GenericOpenAIPlugin
from gateway.upstream import UpstreamError, UpstreamResponse

if TYPE_CHECKING:
    import httpx

    from gateway.upstream import OpenAICompatibleUpstream

#: USD per token or per character to USD per million, and per second to per minute.
_PER_MTOK = Decimal(1_000_000)
_PER_MINUTE = Decimal(60)

#: Each list's path under the base URL and what its models are. Chat is the
#: primary list; a failure of the others only leaves their models out.
_EMBEDDING_PATH = "/embeddings/models"
_TRANSCRIPTION_PATH = "/audio/transcriptions/models"
_DECISION_PATH = "/alpha/decisions/models"
_SPEECH_PATH = "/audio/speech/models"
#: The async OCR feature's description, which lists its engines with prices.
_OCR_INFO_PATH = "/info/ocr/ocr_async"
_OCR_ENGINE_PREFIX = "ocr/ocr_async/"
_PAGES_PER_QUOTE = Decimal(1_000)


def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value))
    except (ArithmeticError, ValueError, TypeError):
        return None


def _rate(value: Any, factor: Decimal) -> str | None:
    amount = _decimal(value)
    return None if amount is None or amount < 0 else format(amount * factor, "f")


def _top(values: list[Any]) -> Any:
    """The highest of the values that are numbers, or ``None``."""
    numbers = [v for v in values if (d := _decimal(v)) is not None and d >= 0]
    return max(numbers, key=lambda v: Decimal(str(v))) if numbers else None


#: The rates that make a speech model one the gateway cannot price: it sends
#: text and gets audio back, with no count of tokens on either side.
_SPEECH_TOKEN_KEYS = (
    "input_cost_per_token",
    "output_cost_per_token",
    "output_cost_per_audio_token",
)


def _routed(group: dict[str, Any]) -> dict[str, Any] | None:
    """A bare name or ``~`` alias as one entry that never under-prices a request.

    Eden AI chooses the serving endpoint, so the charge is one of the endpoints'
    rates and which one is not known in advance. The entry takes the **highest**
    rate of each kind among its endpoints, so the ledger never records less than
    Eden AI charges; the group's own ``pricing`` is the cheapest endpoint's and
    is never used. Limits and capabilities take the weakest endpoint's, so a
    model is not promised more than every endpoint can do.
    """
    endpoints = [e for e in group.get("endpoints") or [] if isinstance(e, dict)]
    if not endpoints or not all(isinstance(e.get("pricing"), dict) for e in endpoints):
        return None
    quotes = [e["pricing"] for e in endpoints]
    pricing = {
        key: top
        for key in (
            "input_cost_per_token",
            "output_cost_per_token",
            "cache_read_input_token_cost",
            "input_cost_per_second",
            "input_cost_per_character",
            "output_cost_per_audio_token",
        )
        # A per-character rate bounds the charge only if every endpoint has one.
        if (
            key != "input_cost_per_character" or all(q.get(key) is not None for q in quotes)
        )
        and (top := _top([q.get(key) for q in quotes])) is not None
    }
    caps: list[dict[str, Any]] = [
        c if isinstance(c := e.get("capabilities"), dict) else {} for e in endpoints
    ]
    flags = {
        key: all(c.get(key) for c in caps)
        for key in ("supports_function_calling", "supports_response_schema", "supports_reasoning")
    }
    modalities = [set(c.get("input_modalities") or []) for c in caps]
    merged: dict[str, Any] = {
        **flags,
        "input_modalities": sorted(set.intersection(*modalities)) if modalities else [],
    }
    floors = {}
    for key in ("context_length", "max_output_tokens"):
        known = [e[key] for e in endpoints if isinstance(e.get(key), int)]
        floors[key] = min(known) if known and len(known) == len(endpoints) else None
    return {"id": group.get("id"), "pricing": pricing, "capabilities": merged, **floors}


def _entry(model: dict[str, Any], mode: str) -> dict[str, Any] | None:
    """One Eden AI list entry as ``parse_catalogue`` reads it."""
    model_id = model.get("id")
    if not isinstance(model_id, str) or not model_id or model_id.startswith("policy/"):
        # A routing policy of the caller's own: not a model with a price.
        return None
    quoted = model.get("pricing")
    quoted = quoted if isinstance(quoted, dict) else {}
    capabilities = model.get("capabilities")
    capabilities = capabilities if isinstance(capabilities, dict) else {}

    entry: dict[str, Any] = {"id": model_id}
    pricing: dict[str, Any] = {"currency": "USD"}
    if mode == "chat":
        # Chat-mode models answer text on /chat/completions; an image model has
        # its own list and route and is not discovered here.
        entry["output_modalities"] = ["text"]
    elif mode == "embedding":
        entry["output_modalities"] = ["embeddings"]
    elif mode == "speech":
        entry["tags"] = ["speech"]
        entry["input_modalities"] = ["text"]
        entry["output_modalities"] = ["audio"]
    elif mode == "decision":
        # Text in, text out like a chat model: only the tag tells them apart.
        entry["tags"] = ["Decision"]
    else:
        entry["tags"] = ["Transcription"]
    if isinstance(capabilities.get("input_modalities"), list) and mode == "chat":
        entry["input_modalities"] = capabilities["input_modalities"]
    for key in ("context_length", "max_output_tokens"):
        if isinstance(model.get(key), int) and not isinstance(model[key], bool):
            entry[key] = model[key]

    if mode == "speech":
        # Priced per character only. A model priced on tokens (the Gemini ones,
        # text in and audio out) is not offered: the gateway has neither count,
        # so it would bill a wrong amount that looks exact (as `_ocr_entries`).
        if any(_decimal(quoted.get(key)) for key in _SPEECH_TOKEN_KEYS):
            return None
        per_mchar = _rate(quoted.get("input_cost_per_character"), _PER_MTOK)
        if per_mchar is None:
            return None
        pricing.update(input="0", output="0", per_mchar=per_mchar)
    elif mode == "transcription":
        per_minute = _rate(quoted.get("input_cost_per_second"), _PER_MINUTE)
        if per_minute is None:
            return None
        pricing["per_minute"] = per_minute
    else:
        input_rate = _rate(quoted.get("input_cost_per_token"), _PER_MTOK)
        if input_rate is None:
            return None
        pricing["input"] = input_rate
        # An embedding or decision model is billed on input only.
        pricing["output"] = _rate(quoted.get("output_cost_per_token"), _PER_MTOK) or "0"
        cache_read = _rate(quoted.get("cache_read_input_token_cost"), _PER_MTOK)
        if cache_read is not None:
            pricing["cache_read"] = cache_read
    entry["pricing"] = pricing

    if mode == "chat":
        features = []
        if capabilities.get("supports_function_calling"):
            features.append("tools")
        if capabilities.get("supports_response_schema"):
            features.append("json_mode")
        if capabilities.get("supports_reasoning"):
            features.append("reasoning")
        if features:
            entry["supported_features"] = features
    return entry


def _ocr_entries(info: Any) -> list[dict[str, Any]]:
    """The async OCR engines of ``GET /v3/info/ocr/ocr_async``, priced per page.

    Only engines Eden AI prices **per page** are offered: a per-request or per-file
    price (the sync ``api4ai``, ``sentisight``) or a per-token one is not what the
    ledger's page unit multiplies, and offering them would bill a wrong amount that
    looks exact. The price is quoted per ``price_unit_quantity`` pages (1,000 today),
    which becomes the per-1,000-pages rate the parser divides.
    """
    models = info.get("models") if isinstance(info, dict) else None
    entries: list[dict[str, Any]] = []
    for item in models if isinstance(models, list) else []:
        if not isinstance(item, dict):
            continue
        model_id = item.get("model")
        quoted = item.get("pricing")
        if not isinstance(model_id, str) or not model_id.startswith(_OCR_ENGINE_PREFIX):
            continue
        if not isinstance(quoted, dict) or quoted.get("price_unit_type") != "page":
            continue
        price, quantity = _decimal(quoted.get("price")), _decimal(quoted.get("price_unit_quantity"))
        if price is None or quantity is None or price < 0 or quantity <= 0:
            continue
        entries.append(
            {
                "id": model_id,
                "tags": ["OCR"],
                "pricing": {
                    "currency": str(quoted.get("currency") or "USD"),
                    "input": "0",
                    "output": "0",
                    "ocr_cost": format(price * _PAGES_PER_QUOTE / quantity, "f"),
                },
            }
        )
    return entries


def _error(status: int, message: str, code: str) -> UpstreamResponse:
    """Pystino's error shape (the OpenAI one) as a response, for a failure that
    Eden AI reported in its own."""
    kind = "invalid_request_error" if status < 500 else "api_error"
    body = {"error": {"message": message[:500], "type": kind, "code": code}}
    return UpstreamResponse(status_code=status, payload=body, raw=b"")


def _eden_message(payload: dict[str, Any] | None, raw: bytes) -> str:
    """The message in an Eden AI error body: ``{"error": {"message"}}``, FastAPI's
    ``{"detail": "..."}`` or ``{"detail": [{"loc", "msg"}]}``, else the status text."""
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
        if isinstance(error, str) and error:
            return error
        detail = payload.get("detail")
        if isinstance(detail, str) and detail:
            return detail
        if isinstance(detail, list):
            parts = [
                f"{'.'.join(str(p) for p in d.get('loc', []))}: {d.get('msg')}"
                for d in detail
                if isinstance(d, dict) and d.get("msg")
            ]
            if parts:
                return "; ".join(parts)
        if isinstance(payload.get("message"), str):
            return str(payload["message"])
    return raw.decode("utf-8", "replace")[:300] or "Eden AI refused the request"


def _refusal(response: UpstreamResponse) -> UpstreamResponse:
    """An Eden AI HTTP error, in Pystino's error shape and with its status."""
    return _error(
        response.status_code,
        _eden_message(response.payload, response.raw),
        f"eden_{response.status_code}",
    )


_SUFFIX_BY_MEDIA = {
    "application/pdf": "pdf",
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/tiff": "tiff",
}


def _decode_data_uri(uri: str) -> tuple[bytes, str] | None:
    header, _, encoded = uri.partition(",")
    if not encoded or ";base64" not in header:
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return None
    return data, header[5:].split(";")[0] or "application/octet-stream"


def _page_text(page: Any) -> str:
    """One page of Eden AI's ``pages[]`` as text: its lines, one per row."""
    if not isinstance(page, dict):
        return ""
    lines = page.get("lines")
    if isinstance(lines, list):
        return "\n".join(
            str(line["text"]) for line in lines if isinstance(line, dict) and line.get("text")
        )
    return str(page.get("text") or "")


def ocr_response(output: Any, *, model: str) -> UpstreamResponse:
    """Eden AI's ``ocr_async`` output as Pystino's OCR response (ADR 0083).

    **The page count is Eden AI's own ``number_of_pages``**, a required field of the
    async output and the quantity it prices (per page), so the ledger and Eden
    AI's invoice count the same pages. If it is absent the count is the number of
    ``pages`` returned; if neither is there the document was read and billed but not
    counted, and the request is refused as a 502 rather than recorded at a guessed
    count. It is never inferred from text length.

    ``pages[].markdown`` is each page's lines joined by newlines (Eden AI returns
    lines and words, not markdown). With no ``pages`` the whole ``raw_text`` is one
    page, so a multi-page document in that case returns fewer entries than
    ``pages_processed`` says it was billed for. No images are returned.
    """
    if not isinstance(output, dict):
        return _error(502, "Eden AI returned no OCR output.", "eden_empty_output")
    pages_in = output.get("pages")
    pages_in = pages_in if isinstance(pages_in, list) else []
    reported = output.get("number_of_pages")
    if isinstance(reported, int) and not isinstance(reported, bool) and reported >= 0:
        counted = reported
    elif pages_in:
        counted = len(pages_in)
    else:
        return _error(
            502,
            "Eden AI did not report how many pages it read, so the request cannot be metered.",
            "eden_no_page_count",
        )
    if pages_in:
        pages = [{"index": i, "markdown": _page_text(p)} for i, p in enumerate(pages_in)]
    else:
        pages = [{"index": 0, "markdown": str(output.get("raw_text") or "")}]
    body = {"pages": pages, "model": model, "usage_info": {"pages_processed": counted}}
    return UpstreamResponse(status_code=200, payload=body, raw=b"")


class EdenAIPlugin(GenericOpenAIPlugin):
    """Eden AI: OpenAI-compatible, billed from the configured prices."""

    name = "edenai"
    label = "Eden AI"
    description = (
        "Eden AI, a gateway to many model vendors, OpenAI-compatible. Billed from the "
        "configured prices, which discovery reads from its public model lists (USD), or "
        "from the cost it reports (USD) when the provider is set to pass it through."
    )
    kind = ProviderKind.ROUTER
    default_base_url: str | None = "https://api.edenai.run/v3"
    #: Its charge is a bare number beside ``usage`` (``cost``, USD), in the body
    #: and on the last stream chunk; the recorder collects it for
    #: ``read_reported_cost``. A provider is billed from it only in
    #: ``provider_reported`` mode.
    reports_authoritative_cost = True
    cost_beside_usage = True
    #: The two hosts Eden AI documents; the EU one serves EU-cleared providers only.
    base_url_options: tuple[tuple[str, str], ...] = (
        ("https://api.edenai.run/v3", "api.edenai.run: global (default)"),
        ("https://api.eu.edenai.run/v3", "api.eu.edenai.run: EU-cleared providers only"),
    )

    #: Eden AI's decision endpoint takes System One only, at ``/alpha/decisions``
    #: (the gateway translates a ``decisions`` request). ``routing`` and
    #: ``fallbacks`` choose providers, so they are the provider row's settings and
    #: a caller sending them is refused, as for chat.
    decisions = DecisionSupport(
        paths={DIALECT_SYSTEMONE: "/alpha/decisions"},
        routing_fields=("routing", "fallbacks"),
        state_as_text=True,
    )

    #: Eden AI's OCR has no page selection, so ``pages`` is refused; the model card
    #: says so (``ocr.page_selection``) and a client asks for the whole document.
    ocr_page_selection = False

    #: How long one OCR request waits for its Eden AI job, and between polls.
    #: Class attributes so a test can shorten them.
    ocr_deadline_seconds: float = 120.0
    ocr_poll_seconds: float = 1.0
    ocr_upload_timeout_seconds: float = 60.0

    async def ocr(
        self,
        upstream: OpenAICompatibleUpstream,
        payload: dict[str, Any],
        *,
        request_id: str | None = None,
    ) -> UpstreamResponse:
        """``POST /v1/ocr`` served by an Eden AI async OCR engine (ADR 0083).

        Request: ``model`` is the engine (``ocr/ocr_async/mistral/mistral-ocr-3``).
        ``document_url`` / ``image_url`` with an ``https:`` address goes as
        ``input.file`` (Eden AI fetches it); a ``data:`` URI is uploaded to
        ``POST /v3/upload`` first and sent by file id. ``pages`` is **refused**
        (Eden AI's OCR has no page selection, so it would read and bill the whole
        document while the quota reserved the subset), and ``include_image_base64``
        and any other field are not sent (no images come back).

        Then ``POST /v3/universal-ai/async`` and a poll of
        ``GET /v3/universal-ai/async/{id}`` until the job is ``success`` or
        ``fail``, for at most ``ocr_deadline_seconds`` (120 s); a job still
        running then is a 504 and its result is dropped, though Eden AI may still
        bill it. Eden AI errors, and a failed job, become Pystino's error shape.
        """
        model = str(payload.get("model") or "")
        if not model.startswith(_OCR_ENGINE_PREFIX):
            return _error(
                400,
                f"Eden AI OCR is served by the async engines ('{_OCR_ENGINE_PREFIX}<provider>'); "
                f"'{model}' is not one. The synchronous engines report no page count.",
                "unsupported_ocr_engine",
            )
        if payload.get("pages") is not None:
            return _error(
                400,
                "Eden AI OCR reads the whole document and has no page selection: send "
                "the request without 'pages'.",
                "pages_not_supported",
            )
        document = payload.get("document")
        document = document if isinstance(document, dict) else {}
        location = str(document.get("document_url") or document.get("image_url") or "")
        if location.startswith("data:"):
            decoded = _decode_data_uri(location)
            if decoded is None:
                return _error(400, "The document is not a base64 data URI.", "invalid_document")
            data, media_type = decoded
            name = str(document.get("document_name") or "")
            name = name or f"document.{_SUFFIX_BY_MEDIA.get(media_type, 'bin')}"
            uploaded = await upstream.transcribe(
                "/upload",
                [("purpose", "ocr")],
                filename=name,
                content=data,
                content_type=media_type,
                timeout_seconds=self.ocr_upload_timeout_seconds,
                request_id=request_id,
            )
            file_id = (uploaded.payload or {}).get("file_id")
            if uploaded.status_code >= 400 or not isinstance(file_id, str):
                if uploaded.status_code < 400:
                    return _error(502, "Eden AI did not accept the upload.", "eden_upload")
                return _refusal(uploaded)
            location = file_id
        elif not location.startswith("https://"):
            return _error(
                400,
                "The document must be an https URL or a base64 data URI.",
                "invalid_document",
            )

        created = await upstream.post_json(
            "/universal-ai/async",
            {"model": model, "input": {"file": location}},
            request_id=request_id,
        )
        job = (created.payload or {}).get("public_id")
        if created.status_code >= 400:
            return _refusal(created)
        if not isinstance(job, str):
            return _error(502, "Eden AI did not return a job id.", "eden_no_job")

        deadline = time.monotonic() + self.ocr_deadline_seconds
        while True:
            try:
                polled = await upstream.get_json(
                    f"/universal-ai/async/{job}", request_id=request_id
                )
            except UpstreamError:
                polled = None
            body = polled.payload if polled is not None else None
            if polled is not None and polled.status_code >= 400 and polled.status_code != 404:
                return _refusal(polled)
            status = (body or {}).get("status") if polled is not None else None
            if status == "success":
                return ocr_response((body or {}).get("output"), model=model)
            if status == "fail":
                error = (body or {}).get("error")
                message = _eden_message({"error": error}, b"") if error else "the job failed"
                return _error(502, f"Eden AI could not read the document: {message}", "eden_failed")
            if time.monotonic() >= deadline:
                return _error(
                    504,
                    f"Eden AI had not finished reading the document after "
                    f"{self.ocr_deadline_seconds:.0f}s.",
                    "upstream_timeout",
                )
            await anyio.sleep(self.ocr_poll_seconds)

    def read_speech_headers(self, headers: Mapping[str, str]) -> tuple[str | None, str | None]:
        """``(cost, serving provider)`` of a speech reply, which is raw audio.

        There is no JSON body, so Eden AI puts the exact charge in USD in
        ``x-edenai-cost`` and who spoke it in ``x-edenai-provider`` (observed
        2026-12-23). The cost takes the same path as the one beside ``usage``.
        """
        return headers.get("x-edenai-cost"), headers.get("x-edenai-provider")

    def read_reported_cost(self, usage: dict[str, Any] | None) -> ReportedCost | None:
        """Eden AI's ``cost`` in USD, or nothing when it is absent or unreadable."""
        raw = usage.get("cost_beside_usage") if usage else None
        if raw is None or isinstance(raw, bool):
            return None
        try:
            # Via `str`, so a float's binary rounding never reaches a money column.
            amount = Decimal(str(raw))
        except (ArithmeticError, TypeError, ValueError):
            return None
        if not amount.is_finite() or amount < 0:
            return None
        return ReportedCost(amount=amount, currency="USD", authoritative=True)

    async def fetch_catalogue(
        self, http: httpx.AsyncClient, url: str, api_key: str | None
    ) -> dict[str, Any]:
        """Pinned ``provider/model`` entries, and with ``?routed=true`` bare names too.

        Eden AI lists each routable name with its endpoints nested. Every endpoint
        is offered as its own ``provider/model`` model, priced exactly from its own
        rate. The bare names and ``~`` aliases, where Eden AI picks the provider
        and the charge is not known in advance, are offered only when the
        catalogue URL carries ``routed=true`` (the administrator's catalogue URL
        override), and are then priced at the highest of their endpoints' rates.

        Embedding, transcription, decision and speech lists are other paths under
        the same base; a failure there leaves those models out rather than failing the chat models.
        """
        from gateway.pricing import CatalogueUnavailable, fetch_catalogue

        address, _, query = url.partition("?")
        routed = "routed=true" in query.lower().split("&")
        base = address.removesuffix("/models")
        entries: dict[str, dict[str, Any]] = {}
        lists = (
            ("/models", "chat"),
            (_EMBEDDING_PATH, "embedding"),
            (_TRANSCRIPTION_PATH, "transcription"),
            (_DECISION_PATH, "decision"),
            (_SPEECH_PATH, "speech"),
        )
        for path, mode in lists:
            try:
                payload = await fetch_catalogue(http, f"{base}{path}", api_key)
            except CatalogueUnavailable:
                if mode == "chat":
                    raise
                continue
            groups = payload.get("data") if isinstance(payload, dict) else None
            for group in groups if isinstance(groups, list) else []:
                if not isinstance(group, dict):
                    continue
                offered = [e for e in group.get("endpoints") or [] if isinstance(e, dict)]
                if routed and (merged := _routed(group)) is not None:
                    offered.append(merged)
                for item in offered:
                    entry = _entry(item, mode)
                    if entry is not None:
                        entries.setdefault(entry["id"], entry)
        try:
            info = await fetch_catalogue(http, f"{base}{_OCR_INFO_PATH}", api_key)
        except CatalogueUnavailable:
            info = None
        for entry in _ocr_entries(info):
            entries.setdefault(entry["id"], entry)
        return {"data": list(entries.values())}
