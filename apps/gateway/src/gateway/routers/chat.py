"""``POST /v1/chat/completions``.

The ordering here is the whole point of the endpoint, so it is spelled out:

1. resolve the model and check the billing group may use it;
2. redact the outbound messages;
3. count the prompt locally (needed for the reservation, and as the fallback if
   the upstream never reports usage);
4. **check quotas and reserve** the worst case — before any money is spent;
5. create the in-progress usage row — before the upstream call, so a client that
   vanishes still leaves a record;
6. call the upstream, forcing ``stream_options.include_usage``;
7. stream through the pipeline, accumulating usage and text as we go;
8. **finalise accounting and settle the reservation** — after, on every exit path
   including client disconnect.

Stage order inside the pipeline matters as much as step order. Usage capture is
placed *before* usage stripping, so accounting sees the token counts even when the
client never asked for them and will not receive them.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from typing import Any

import orjson
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from llmp_shared import Restored

from gateway.accounting import (
    RequestAccounting,
    TokenCounts,
)
from gateway.deps import (
    EstimatorDep,
    PrincipalDep,
    ProvidersDep,
    QuotaDep,
    RedactorDep,
    SessionDep,
    SettingsDep,
)
from gateway.errors import (
    BadRequestError,
    error_payload,
)
from gateway.models import ApiSurface, ModelDef, UsageStatus
from gateway.plugins.base import shape_reply
from gateway.protocols import reader_for
from gateway.quota import (
    QuotaEngine,
    Reservation,
)
from gateway.redaction import (
    RedactionOutcome,
    Redactor,
    inject_system_note,
    restore_reasoning_and_arguments,
)
from gateway.routers import _metered
from gateway.routing import affinity_key
from gateway.schemas import ChatCompletionRequest
from gateway.sse import SSEEvent, chain, iter_sse_events
from gateway.sse.pipeline import StreamStage, tap
from gateway.translate.anthropic_chat import reject_unsupported
from gateway.translate.anthropic_upstream import (
    MessagesBackedChatUpstream,
    serves_chat_via_messages,
)
from gateway.translate.thinking_store import principal_key, store_for
from gateway.upstream import OpenAICompatibleUpstream, UpstreamError

#: What the two response builders call: the provider's own client, or, for a
#: provider that serves chat completions through another API, the wrapper that
#: speaks OpenAI to this route and that API to the provider.
ChatUpstream = OpenAICompatibleUpstream | MessagesBackedChatUpstream

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["openai"])

SURFACE = ApiSurface.CHAT_COMPLETIONS

#: Re-exported: the embeddings route and the tests import it from here, and it
#: was defined here before the metering was shared out.

STREAM_HEADERS = {
    "cache-control": "no-cache",
    "connection": "keep-alive",
    # Stops nginx buffering the stream into uselessness.
    "x-accel-buffering": "no",
}


def rename_model_stage(client_facing_name: str) -> StreamStage:
    """Report our model name, not the upstream's.

    We rewrite ``model`` on the way out, so leaving the provider's name in the
    response would leak the mapping and break clients that compare the echoed
    name with what they sent.
    """

    async def stage(events: AsyncIterator[SSEEvent]) -> AsyncIterator[SSEEvent]:
        async for event in events:
            payload = event.json()
            if isinstance(payload, dict) and payload.get("model") not in (
                None,
                client_facing_name,
            ):
                payload["model"] = client_facing_name
                event.replace_json(payload)
            yield event

    return stage


def reply_shape_stage(plugin: object) -> StreamStage:
    """The counterparty's reply in the OpenAI shape, see ``shape_reply``.

    First in the pipeline: accounting's estimate, redaction's restore and the
    citation shift all read ``content`` as text and reasoning beside it.
    """

    async def stage(events: AsyncIterator[SSEEvent]) -> AsyncIterator[SSEEvent]:
        async for event in events:
            payload = event.json()
            if shape_reply(plugin, payload):
                event.replace_json(payload)
            yield event

    return stage


def usage_visibility_stage(client_wants_usage: bool) -> StreamStage:
    """Strip token usage from the client's stream unless it asked for it.

    Two distinct cases, and conflating them corrupts the stream:

    * a *usage-only* frame (usage present, ``choices`` empty) is dropped whole;
    * a frame carrying both usage and content has only its ``usage`` key removed,
      because dropping it would swallow generated text.
    """

    async def stage(events: AsyncIterator[SSEEvent]) -> AsyncIterator[SSEEvent]:
        async for event in events:
            if client_wants_usage:
                yield event
                continue

            payload = event.json()
            if isinstance(payload, dict) and payload.get("usage") is not None:
                if not payload.get("choices"):
                    continue
                payload.pop("usage", None)
                event.replace_json(payload)
            yield event

    return stage


def redaction_summary_stage(summary: dict[str, Any]) -> StreamStage:
    """Put the ``pystino_redaction`` object on the stream's final chunk.

    The final chunk is the one carrying ``usage``, or, when the client is not
    shown one (or the provider sends none), the chunk that finishes the answer.
    Never a separate event: an OpenAI client that opted in is still reading a
    plain chat-completion stream.

    Placed after :func:`usage_visibility_stage`, so it sees what the client
    sees. Only a *candidate* chunk (a finish or a usage chunk) is held, and only
    until the next frame shows whether it was the last: holding every frame
    would delay every token by one. A provider that repeats usage on every chunk
    therefore gets the object on the last of them, as the contract says. A
    stream with neither kind of chunk carries nothing, which no provider does.
    """
    terminal = reader_for(SURFACE).is_terminal

    def attach(event: SSEEvent) -> SSEEvent:
        payload = event.json()
        if isinstance(payload, dict):
            payload[_metered.REDACTION_SUMMARY_FIELD] = summary
            event.replace_json(payload)
        return event

    async def stage(events: AsyncIterator[SSEEvent]) -> AsyncIterator[SSEEvent]:
        held: SSEEvent | None = None
        try:
            async for event in events:
                if event.is_done():
                    if held is not None:
                        yield attach(held)
                        held = None
                    yield event
                    continue
                if held is not None:
                    yield held
                    held = None
                payload = event.json()
                if isinstance(payload, dict) and (
                    payload.get("usage") is not None or terminal(payload)
                ):
                    held = event
                    continue
                yield event
        except Exception:
            # The upstream failed before the next frame: the chunk held back
            # (the one that finishes the answer) must still reach the client,
            # with the summary, ahead of the error. A cancellation (the client
            # left) is not an Exception and has nobody to send it to.
            if held is not None:
                pending, held = held, None
                yield attach(pending)
            raise
        if held is not None:
            yield attach(held)

    return stage


def charge_stage(
    metered: _metered.Metered,
) -> StreamStage:
    """Report this gateway's charge on every usage frame the client is shown.

    The same figure as the non-streaming body (``usage.cost`` and
    ``usage.cost_currency``, see ``Metered.report_charge``), computed from the
    usage the recorder has just observed. Placed after the usage-visibility
    stage so that a client that was not shown usage is not shown a cost either.
    The counterparty's own cost is removed from every frame.
    """

    async def stage(events: AsyncIterator[SSEEvent]) -> AsyncIterator[SSEEvent]:
        async for event in events:
            if not event.is_done() and not event.is_comment_only():
                payload = event.json()
                if isinstance(payload, dict):
                    if isinstance(payload.get("usage"), dict):
                        await metered.report_charge(payload)
                        metered.scrub_cost_beside_usage(payload)
                        event.replace_json(payload)
                    elif "billing_cost" in payload or "cost" in payload:
                        _metered.scrub_provider_cost(payload)
                        metered.scrub_cost_beside_usage(payload)
                        event.replace_json(payload)
            yield event

    return stage


def build_upstream_payload(
    body: ChatCompletionRequest,
    *,
    outcome: RedactionOutcome,
    upstream_model: str,
) -> dict[str, Any]:
    """The request we actually send, before the counterparty's plugin sees it.

    ``exclude_unset`` forwards exactly what the client sent — including every
    parameter this gateway knows nothing about — and nothing it did not. Adding
    defaults of our own would silently change model behaviour.

    Which is why ``stream_options.include_usage`` is no longer added here. Asking
    for usage on a stream is not a property of this route: a generic
    OpenAI-compatible endpoint sends none unless asked, while the reference router
    sends it either way and warns against undocumented parameters. That was
    ``providers.forward_stream_options`` and is now
    ``GenericOpenAIPlugin.prepare_payload`` — see ADR 0032. The route calls
    ``metered.shape_payload`` next.
    """
    payload = body.model_dump(exclude_unset=True)
    payload["model"] = upstream_model
    payload["messages"], prediction = body.split_messages(outcome.messages)
    if prediction is not None:
        payload["prediction"] = prediction
    return payload


def apply_default_reasoning_effort(payload: dict[str, Any], default: str | None) -> None:
    """Give a request that chose no reasoning effort the model's default.

    Applied here, in the gateway, rather than only advertised in ``/v1/models``,
    so that every client behaves the same: a client that ignores the field, one
    written before it existed, and a bare curl all get what the operator set.
    A client's own choice always wins, and so does an OpenRouter-style
    ``reasoning`` object, which is also a choice. An explicit ``null`` counts as
    no choice. The provider's plugin then maps the effort to what its upstream
    needs (SGLang's DeepSeek V4 reads ``chat_template_kwargs.thinking``).
    """
    if not default:
        return
    if payload.get("reasoning_effort") is None and payload.get("reasoning") is None:
        payload["reasoning_effort"] = default


# response_model=None because this endpoint returns either a JSONResponse or a
# StreamingResponse, and FastAPI would otherwise try to build a Pydantic response
# model from that union. The response body is OpenAI's schema, not ours, and is
# passed through rather than re-validated.
@router.post("/chat/completions", response_model=None)
async def chat_completions(
    request: Request,
    body: ChatCompletionRequest,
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

    # Agents used to resolve here (ADR 0062) — prompt, tools, retrieval and a
    # model swap, all gateway-side. They moved to the chat (ADR 0067): a
    # client's own construction, assembled before this call, and the wire name
    # arriving here is always a plain model.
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
        # The **target**, when the name sent was an alias (ADR 0101). Everything
        # below — the upstream call, the price, the quota, the ledger — follows what
        # serves the request; `resolved.requested_name` is the only thing that
        # remembers what the caller typed.
        model = resolved.model
        provider_upstream = await _metered.resolve_upstream(providers, resolved)
        upstream: ChatUpstream = provider_upstream
        if serves_chat_via_messages(provider_upstream):
            # Anthropic: native /v1/messages, translated at the upstream boundary
            # (gateway.translate). Refusals that need no translation come first,
            # before redaction and the reservation, so they leave no ledger row.
            reject_unsupported(body.model_dump(exclude_unset=True))
            upstream = MessagesBackedChatUpstream(
                provider_upstream,
                settings=settings.anthropic,
                store=store_for(request.app.state),
                owner=principal_key(principal.user.id),
                client_model=resolved.requested_name,
                max_output_tokens=model.max_output_tokens,
            )

        # -- redaction (step 2) -------------------------------------------------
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

        # -- local counting and reservation estimate (steps 3-4) ----------------
        # Without the prediction: a provider does not bill it as input.
        prompt_tokens = estimator.count_messages(
            body.split_messages(outcome.messages)[0]
        ) + estimator.count_tools((body.model_extra or {}).get("tools"))
        _metered.enforce_input_limit(model, prompt_tokens)
        max_output = (
            body.requested_max_output_tokens(settings.quota.default_max_output_tokens)
            * body.choice_count()
        )
        # Server-side web search is charged per search on top of tokens, and
        # nothing in the request bounds it unless the caller said so (ADR 0058).
        # Read once, here: the same object supplies the reservation below and the
        # cap written into the outgoing tools, so the two cannot disagree.
        search = _metered.bound_web_search(
            (body.model_extra or {}).get("tools"),
            default=settings.quota.default_max_web_searches,
        )
        worst_case = TokenCounts(
            prompt=prompt_tokens, completion=max_output, searches=search.reserved
        )

        # -- reserve, then open the usage row (steps 4-5) -----------------------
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

        summary = _metered.redaction_summary_for(
            request, principal=principal, outcome=outcome, request_id=request_id
        )
        payload = build_upstream_payload(
            body, outcome=outcome, upstream_model=resolved.upstream_model
        )
        apply_default_reasoning_effort(payload, resolved.model.default_reasoning_effort)
        search.apply(payload)
        inject_system_note(payload, outcome, surface=SURFACE)
        payload = metered.shape_payload(payload, surface=SURFACE)

        if body.stream:
            return await _stream_response(
                request=request,
                payload=payload,
                model=model,
                client_facing_name=resolved.requested_name,
                body=body,
                outcome=outcome,
                redactor=redactor,
                upstream=upstream,
                metered=metered,
                request_id=request_id,
                summary=summary,
            )

        return await _buffered_response(
            payload=payload,
            model=model,
            client_facing_name=resolved.requested_name,
            outcome=outcome,
            redactor=redactor,
            upstream=upstream,
            metered=metered,
            request_id=request_id,
            summary=summary,
        )

    return await _metered.serve_with_failover(session, plan, serve)


async def _buffered_response(
    *,
    payload: dict[str, Any],
    model: ModelDef,
    client_facing_name: str,
    outcome: RedactionOutcome,
    redactor: Redactor,
    upstream: ChatUpstream,
    metered: _metered.Metered,
    request_id: str,
    summary: dict[str, Any] | None = None,
) -> JSONResponse:
    """Non-streaming completion.

    ``model`` is what serves the request and ``client_facing_name`` is what the
    caller asked for, which differ when the name was an alias (ADR 0101). The
    response echoes the name they sent: echoing the target's would name a model
    they may not be allowed to see, which is the one thing an alias card is
    forbidden to do and a response body should not undo.
    """
    try:
        response = await upstream.chat_completion(payload, request_id=request_id)
    except UpstreamError as exc:
        raise await metered.upstream_unreachable(exc) from exc

    if not response.ok:
        return await metered.upstream_refused(
            status_code=response.status_code,
            message=(response.raw[:500].decode("utf-8", "replace") if response.raw else None),
            content=response.payload
            or error_payload("The upstream provider returned an error.", type_="api_error"),
        )

    body_payload = response.payload or {}
    shape_reply(metered.accounting.plugin, body_payload)
    metered.accounting.observe_payload(body_payload, headers=response.headers)

    # Report the name the caller sent, and restore any placeholders we
    # introduced.
    body_payload["model"] = client_facing_name
    # One restoration per choice, kept by choice index: each choice is different
    # text, so the *positions* the substitutions edited differ even though the
    # placeholder map is one per request.
    restored_by_choice: dict[int, Restored] = {}
    for position, choice in enumerate(body_payload.get("choices") or []):
        if not isinstance(choice, dict):
            continue
        declared = choice.get("index")
        which = declared if isinstance(declared, int) else position
        message = choice.get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            restored = await redactor.restore_response(message["content"], outcome)
            message["content"] = restored.text
            restored_by_choice[which] = restored
        elif isinstance(message, dict) and isinstance(message.get("content"), list):
            # Some providers return the content as a list of parts.
            for part in message["content"]:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    part["text"] = (await redactor.restore_response(part["text"], outcome)).text

    # The reasoning and the tool calls' arguments hold placeholders too.
    restore_reasoning_and_arguments(body_payload, outcome, surface=SURFACE)

    # A citation is character offsets into the text just rewritten, so it moves
    # with it or it points at the wrong words (ADR 0059).
    if any(item.moved for item in restored_by_choice.values()):
        reader_for(SURFACE).shift_citations(
            body_payload,
            lambda choice_index, offset: (
                restored_by_choice[choice_index].shift(offset)
                if choice_index in restored_by_choice
                else offset
            ),
        )

    if summary is not None:
        body_payload[_metered.REDACTION_SUMMARY_FIELD] = summary

    await metered.report_charge(body_payload)
    metered.scrub_cost_beside_usage(body_payload)
    # Finalised after the answer is sent, not before it (ADR 0060).
    return JSONResponse(
        status_code=200,
        content=body_payload,
        background=metered.completed_after_response(upstream_status=response.status_code),
    )


async def _stream_response(
    *,
    request: Request,
    payload: dict[str, Any],
    model: ModelDef,
    client_facing_name: str,
    body: ChatCompletionRequest,
    outcome: RedactionOutcome,
    redactor: Redactor,
    upstream: ChatUpstream,
    metered: _metered.Metered,
    request_id: str,
    summary: dict[str, Any] | None = None,
) -> JSONResponse | StreamingResponse:
    """Streaming completion.

    The upstream stream is opened *before* the response is returned, so that an
    upstream error can still become a real HTTP status. Once a StreamingResponse
    has been handed back, the status line is already committed and the only way to
    report a failure is an error frame inside the stream.

    ``client_facing_name`` as in ``_buffered_response``: the name echoed in
    every frame is the one the caller sent, not the model's (ADR 0101).
    """
    stack = AsyncExitStack()
    try:
        upstream_response, source = await _metered.open_stream(
            stack, upstream.stream_chat_completion(payload, request_id=request_id), metered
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
            events = iter_sse_events(source)
            plugin = metered.accounting.plugin
            shaping = hasattr(plugin, "shape_reply_message")
            pipeline = chain(
                events,
                *([reply_shape_stage(plugin)] if shaping else []),
                # Observe first: accounting must see usage frames that the client
                # will not be shown.
                tap(metered.accounting.observe_event),
                rename_model_stage(client_facing_name),
                redactor.response_stage(outcome),
                usage_visibility_stage(body.client_wants_usage()),
                charge_stage(metered),
                *([redaction_summary_stage(summary)] if summary is not None else []),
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
                    # The client went away (or something failed mid-stream). We are
                    # very likely inside a cancelled task, where awaiting anything
                    # re-raises immediately — so finalisation is handed to a detached
                    # task instead of awaited. Without this, the tokens already
                    # generated and paid for would never be recorded.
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
        body_iterator(),
        media_type="text/event-stream",
        headers=STREAM_HEADERS,
    )


async def settle_completed(
    request: Request, *, metered: _metered.Metered, upstream_status: int | None
) -> None:
    """Settle a stream that ran to the end, even if the client leaves mid-write.

    This looks like it could be a bare ``await metered.completed(...)`` and was
    one, and that was a bug worth spelling out because it is invisible in every
    test and in most manual use.

    A client that closes the connection the instant it reads the terminal
    ``data: [DONE]`` frame does so while this coroutine is inside the database
    write that settles the request. uvicorn cancels the request task; the
    ``await`` raises ``CancelledError`` part-way through; the connection is torn
    down mid-statement, and the row stays ``in_progress`` with zero tokens and
    zero cost for a request the provider generated and billed us for in full.
    Measured against the live stack on 2026-08-28, from the chat application,
    which drains its stream and then hangs up promptly — exactly the well-behaved
    client that triggers it most reliably.

    The disconnect branch beside this one has been cancellation-proof since it
    was written, and its comment explains why in almost these words. The
    reasoning was simply never applied to its neighbour: a stream that *finished*
    looked like the safe case.

    The write runs as a detached task, and this awaits it through
    ``shield``. So the ordering is unchanged when nothing goes wrong — the
    response does not complete until the row is settled, which is what the
    ledger tests rely on — and when the outer task is cancelled the write is
    already running somewhere that cancellation does not reach.

    ``RequestAccounting`` opens its own session for finalisation, so the
    detached write does not depend on a request-scoped session that is being
    torn down. That is what makes detaching sufficient rather than merely
    hopeful.
    """
    task = asyncio.create_task(metered.completed(upstream_status=upstream_status))
    # A strong reference, for the same reason spawn_finalisation keeps one: a
    # task nothing refers to can be collected mid-flight, losing precisely the
    # write this exists to protect.
    tasks: set[asyncio.Task[Any]] = request.app.state.background_tasks
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    await asyncio.shield(task)


def spawn_finalisation(
    request: Request,
    *,
    accounting: RequestAccounting,
    quota: QuotaEngine,
    reservation: Reservation,
    upstream_status: int | None,
) -> None:
    """Finalise a disconnected stream outside the cancelled task."""

    async def finalise() -> None:
        try:
            actuals = await accounting.finalise(
                status=UsageStatus.CLIENT_DISCONNECTED,
                upstream_status=upstream_status,
            )
            await quota.settle(reservation, actuals)
        except Exception:
            logger.exception("failed to finalise a disconnected stream")

    task = asyncio.create_task(finalise())
    # Keep a strong reference: a task with no references can be garbage
    # collected mid-flight, which would lose exactly the write we are trying to
    # protect.
    tasks: set[asyncio.Task[None]] = request.app.state.background_tasks
    tasks.add(task)
    task.add_done_callback(tasks.discard)
