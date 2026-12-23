"""``POST /v1/audio/speech`` and ``GET /v1/audio/voices``.

Kokoro-FastAPI's OpenAI-compatible speech contract is forwarded through the
same resolve, redaction, quota and accounting pipeline as the other model
routes. The successful response is binary audio, so it is returned unchanged
with a filename; there is no JSON usage body to rewrite.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from gateway.accounting import TokenCounts, select_price
from gateway.deps import (
    EstimatorDep,
    PrincipalDep,
    ProvidersDep,
    QuotaDep,
    RedactorDep,
    SessionDep,
    SettingsDep,
)
from gateway.errors import BadRequestError, UpstreamUnavailableError, error_payload
from gateway.models import ApiSurface
from gateway.plugins import registry as plugin_registry
from gateway.routers import _metered
from gateway.routing import affinity_key
from gateway.schemas import SpeechRequest
from gateway.upstream import UpstreamError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["openai"])
SURFACE = ApiSurface.SPEECH


@router.post("/audio/speech", response_model=None)
async def synthesize_speech(
    request: Request,
    body: SpeechRequest,
    principal: PrincipalDep,
    session: SessionDep,
    settings: SettingsDep,
    quota: QuotaDep,
    redactor: RedactorDep,
    providers: ProvidersDep,
    estimator: EstimatorDep,
) -> Response:
    stream = getattr(body, "stream", False)
    if stream is True or (isinstance(stream, str) and stream.strip().lower() == "true"):
        raise BadRequestError(
            "Streaming is not supported on this route; request a complete audio file.",
            code="stream_unsupported",
        )
    if not body.model.strip():
        raise BadRequestError("'model' must not be empty.")
    if not body.input.strip():
        raise BadRequestError("'input' must not be empty.")
    if len(body.input) > settings.speech.max_input_characters:
        raise BadRequestError(
            f"'input' is longer than this deployment accepts "
            f"({settings.speech.max_input_characters} characters).",
            code="input_too_long",
        )
    if not body.voice.strip() or len(body.voice) > 200:
        raise BadRequestError("'voice' must be a non-empty voice id of at most 200 characters.")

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

    async def serve(resolved: _metered.ResolvedModel) -> Response:
        model = resolved.model
        upstream = await _metered.resolve_upstream(providers, resolved)
        outcome = await _metered.redact_or_block(
            request,
            [{"role": "user", "content": body.input}],
            redactor=redactor,
            session=session,
            principal=principal,
            model=model,
            settings=settings,
            surface=SURFACE,
            request_id=request_id,
        )
        text = str(outcome.messages[0].get("content") or "") if outcome.messages else ""
        prompt_tokens = estimator.count_text(text)
        _metered.enforce_input_limit(model, prompt_tokens)

        price = select_price(list(model.prices))
        if (
            price is not None
            and price.input_per_mtok is None
            and not plugin_registry.is_self_hosted(resolved.provider.plugin)
        ):
            raise BadRequestError(
                f"{body.model!r} has no input-token price. An administrator needs to set "
                "an input rate per million tokens on the speech model.",
                code="no_input_price",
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
            worst_case=TokenCounts(prompt=prompt_tokens),
            outcome=outcome,
            streamed=False,
        )
        if isinstance(metered, JSONResponse):
            return metered

        payload = body.upstream_payload(outcome, upstream_model=resolved.upstream_model)
        payload = metered.shape_payload(payload, surface=SURFACE)
        try:
            response = await upstream.speech(
                payload,
                timeout_seconds=settings.speech.timeout_seconds,
                request_id=request_id,
            )
        except UpstreamError as exc:
            raise await metered.upstream_unreachable(exc) from exc

        if response.status_code >= 400:
            return await metered.upstream_refused(
                status_code=response.status_code,
                message=_metered.error_text(response.payload)
                or response.raw.decode("utf-8", "replace")[:300]
                or None,
                content=response.payload
                or error_payload("The upstream provider returned an error.", type_="api_error"),
            )

        content_type = response.headers.get("content-type", "")
        if not response.raw or not (
            content_type.startswith("audio/") or content_type == "application/octet-stream"
        ):
            return await metered.upstream_refused(
                status_code=502,
                upstream_status=response.status_code,
                message="The speech provider returned an empty or non-audio response.",
                content=error_payload(
                    "The speech provider returned an empty or non-audio response.",
                    type_="api_error",
                    code="invalid_audio_response",
                ),
            )

        filename = f"speech.{body.response_format}"
        return Response(
            content=response.raw,
            status_code=response.status_code,
            media_type=content_type or "application/octet-stream",
            headers={"content-disposition": f'inline; filename="{filename}"'},
            background=metered.completed_after_response(upstream_status=response.status_code),
        )

    return await _metered.serve_with_failover(session, plan, serve)


@router.get("/audio/voices", response_model=None)
async def list_speech_voices(
    request: Request,
    model: str,
    principal: PrincipalDep,
    session: SessionDep,
    settings: SettingsDep,
    providers: ProvidersDep,
) -> Response:
    """List the selected speech model's voices without creating a usage row."""
    if not model.strip():
        raise BadRequestError("'model' must not be empty.")
    resolved = await _metered.resolve_model(session, model, principal=principal, surface=SURFACE)
    upstream = await _metered.resolve_upstream(providers, resolved)
    request_id = _metered.request_id_for(request, settings)
    try:
        response = await upstream.get_json("/audio/voices", request_id=request_id)
    except UpstreamError as exc:
        raise UpstreamUnavailableError("The speech provider could not list its voices.") from exc
    if response.status_code >= 400:
        return JSONResponse(
            status_code=response.status_code,
            content=response.payload
            or error_payload("The speech provider returned an error.", type_="api_error"),
        )
    if response.payload is None or not isinstance(response.payload.get("voices"), list):
        raise UpstreamUnavailableError("The speech provider returned an invalid voice list.")
    return JSONResponse(content=response.payload)
