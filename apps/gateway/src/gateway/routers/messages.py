"""``POST /v1/messages`` — Anthropic's Messages API.

A second shape for the same chat models, metered through the same ledger. The
reference provider serves it from the same base URL with the same credential,
so this is a request/response translation problem and not a second gateway.

Three things are specific to this surface, and each of them is a place where
reusing the OpenAI code would have produced a wrong number rather than an
error:

**Usage arrives in two frames.** ``message_start`` carries the input count,
``message_delta`` a cumulative output count. Handled in ``protocols`` by
merging rather than letting the last frame win.

**``input_tokens`` excludes the cached tokens** — the opposite of OpenAI, where
``prompt_tokens`` includes them. Handled in ``TokenCounts.from_anthropic_usage``.

**Events are named.** ``event: message_start`` before each ``data:`` line, and
clients switch on that name, so a synthesised frame from the redaction stage
has to carry one too.

The system prompt is redacted with the messages, because a name in a system
prompt is exactly as sensitive as one in a user turn.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from typing import Any

import orjson
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from gateway.accounting import TokenCounts
from gateway.deps import (
    EstimatorDep,
    PrincipalDep,
    ProvidersDep,
    QuotaDep,
    RedactorDep,
    SessionDep,
    SettingsDep,
)
from gateway.errors import BadRequestError, error_payload
from gateway.models import ApiSurface
from gateway.redaction import inject_system_note, restore_reasoning_and_arguments
from gateway.routers import _metered
from gateway.routers.chat import STREAM_HEADERS, settle_completed, spawn_finalisation
from gateway.routing import affinity_key
from gateway.schemas import MessagesRequest
from gateway.sse import SSEEvent, chain, iter_sse_events
from gateway.sse.pipeline import StreamStage, tap
from gateway.upstream import UpstreamError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["anthropic"])

SURFACE = ApiSurface.MESSAGES


@router.post("/messages", response_model=None)
async def create_message(
    request: Request,
    body: MessagesRequest,
    principal: PrincipalDep,
    session: SessionDep,
    settings: SettingsDep,
    quota: QuotaDep,
    redactor: RedactorDep,
    providers: ProvidersDep,
    estimator: EstimatorDep,
) -> JSONResponse | StreamingResponse:
    if not body.messages:
        raise BadRequestError("'messages' must contain at least one message.")

    request_id = _metered.request_id_for(request, settings)
    plan = await _metered.resolve_plan(
        session,
        body.model,
        principal=principal,
        surface=SURFACE,
        affinity=affinity_key(request.headers, body),
        fx=request.app.state.fx,
        currency=settings.billing_currency,
        catalogue=request.app.state.catalogue,
    )

    async def serve(resolved: _metered.ResolvedModel) -> JSONResponse | StreamingResponse:
        # The target, when the name sent was an alias (ADR 0101); everything below
        # follows what serves the request.
        model = resolved.model
        upstream = await _metered.resolve_upstream(providers, resolved)

        outcome = await _metered.redact_or_block(
            request,
            body.as_messages(),
            redactor=redactor,
            session=session,
            principal=principal,
            model=model,
            settings=settings,
            surface=SURFACE,
            request_id=request_id,
            tools=(body.model_extra or {}).get("tools"),
        )

        prompt_tokens = estimator.count_messages(outcome.messages) + estimator.count_tools(
            (body.model_extra or {}).get("tools")
        )
        _metered.enforce_input_limit(model, prompt_tokens)
        # Server-side web search is charged per search on top of tokens, and
        # nothing in the request bounds it unless the caller said so (ADR 0058).
        # Read once, here: the same object supplies the reservation below and the
        # cap written into the outgoing tools, so the two cannot disagree.
        search = _metered.bound_web_search(
            (body.model_extra or {}).get("tools"),
            default=settings.quota.default_max_web_searches,
        )
        # `max_tokens` is required on this API, so the worst case is exact rather
        # than a configured guess — the one surface where that is true.
        worst_case = TokenCounts(
            prompt=prompt_tokens, completion=body.max_tokens, searches=search.reserved
        )

        metered = await _metered.begin(
            fx=request.app.state.fx,
            session_factory=request.app.state.session_factory,
            session=session,
            principal=principal,
            settings=settings,
            quota=quota,
            estimator=estimator,
            resolved=resolved,
            surface=SURFACE,
            request_id=request_id,
            tag=_metered.tag_for(request),
            worst_case=worst_case,
            outcome=outcome,
            streamed=body.stream,
            realistic_completion=True,
        )
        if isinstance(metered, JSONResponse):
            return metered

        payload = body.upstream_payload(outcome, upstream_model=resolved.upstream_model)
        search.apply(payload)
        inject_system_note(payload, outcome, surface=SURFACE)
        payload = metered.shape_payload(payload, surface=SURFACE)

        if body.stream:
            return await _stream(
                request=request,
                payload=payload,
                model_name=resolved.requested_name,
                outcome=outcome,
                redactor=redactor,
                upstream=upstream,
                metered=metered,
                request_id=request_id,
            )

        try:
            response = await upstream.messages(payload, request_id=request_id)
        except UpstreamError as exc:
            raise await metered.upstream_unreachable(exc) from exc

        if response.status_code >= 400:
            return await metered.upstream_refused(
                status_code=response.status_code,
                message=_anthropic_error_text(response.payload),
                content=response.payload
                or error_payload("The upstream provider returned an error.", type_="api_error"),
            )

        out = dict(response.payload or {})
        metered.accounting.observe_payload(out, headers=response.headers)

        if out.get("model") is not None:
            out["model"] = resolved.requested_name
        for block in out.get("content") or []:
            if (
                isinstance(block, dict)
                and block.get("type") in (None, "text")
                and isinstance(block.get("text"), str)
            ):
                # `.text` alone: this surface's citations carry their own copy of
                # the quoted text rather than offsets into ours (ADR 0059).
                block["text"] = (await redactor.restore_response(block["text"], outcome)).text
        restore_reasoning_and_arguments(out, outcome, surface=SURFACE)

        await metered.report_charge(out)
        # Finalised after the answer is sent, not before it (ADR 0060).
        return JSONResponse(
            status_code=response.status_code,
            content=out,
            background=metered.completed_after_response(upstream_status=response.status_code),
        )

    return await _metered.serve_with_failover(session, plan, serve)


def _anthropic_error_text(payload: Any) -> str | None:
    """Anthropic's error envelope, which is shaped like OpenAI's here.

    ``{"type": "error", "error": {"type": ..., "message": ...}}`` — the same
    nesting, so the shared reader works; kept as a named function so that a
    future divergence has somewhere to go.
    """
    return _metered.error_text(payload)


def _rename_stage(client_facing_name: str) -> StreamStage:
    """Report our model name. Only ``message_start`` carries one."""

    async def stage(events: AsyncIterator[SSEEvent]) -> AsyncIterator[SSEEvent]:
        async for event in events:
            payload = event.json()
            if isinstance(payload, dict) and payload.get("type") == "message_start":
                message = payload.get("message")
                if isinstance(message, dict) and message.get("model") not in (
                    None,
                    client_facing_name,
                ):
                    message["model"] = client_facing_name
                    event.replace_json(payload)
            yield event

    return stage


async def _stream(
    *,
    request: Request,
    payload: dict[str, Any],
    model_name: str,
    outcome: Any,
    redactor: Any,
    upstream: Any,
    metered: _metered.Metered,
    request_id: str,
) -> JSONResponse | StreamingResponse:
    stack = AsyncExitStack()
    try:
        upstream_response, source = await _metered.open_stream(
            stack, upstream.stream_messages(payload, request_id=request_id), metered
        )
    except UpstreamError as exc:
        await stack.aclose()
        raise await metered.upstream_unreachable(exc) from exc

    if upstream_response.status_code >= 400:
        raw = await upstream_response.aread()
        await stack.aclose()
        try:
            content = orjson.loads(raw) if raw else None
        except orjson.JSONDecodeError:
            content = None
        return await metered.upstream_refused(
            status_code=upstream_response.status_code,
            message=raw[:500].decode("utf-8", "replace") if raw else None,
            content=content
            or error_payload("The upstream provider returned an error.", type_="api_error"),
        )

    # The serving endpoint is a response *header* on some counterparties, and a
    # stream's frames never carry it. Told once, when the stream opens.
    metered.accounting.observe_served_by(
        metered.accounting.plugin.read_served_by(None, upstream_response.headers)
    )

    async def body_iterator() -> AsyncIterator[bytes]:
        completed = False
        try:
            pipeline = chain(
                iter_sse_events(source),
                tap(metered.accounting.observe_event),
                _rename_stage(model_name),
                redactor.response_stage(outcome, surface=SURFACE),
            )
            async for event in pipeline:
                yield event.encode()
                await metered.accounting.maybe_flush()
            completed = True
        finally:
            # Settle first, close the upstream second. Starlette cancels the body
            # inside an anyio cancel scope when the client goes, and that
            # cancellation re-raises at every checkpoint, so a close that awaits
            # ahead of the settle can abort the function before the tokens
            # already generated (and billed) are recorded.
            try:
                if completed:
                    await settle_completed(
                        request,
                        metered=metered,
                        upstream_status=upstream_response.status_code,
                    )
                else:
                    spawn_finalisation(
                        request,
                        accounting=metered.accounting,
                        quota=metered.quota,
                        reservation=metered.reservation,
                        upstream_status=upstream_response.status_code,
                    )
            finally:
                await stack.aclose()

    return StreamingResponse(
        body_iterator(), media_type="text/event-stream", headers=STREAM_HEADERS
    )
