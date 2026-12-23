"""``POST /v1/audio/speech`` and ``GET /v1/audio/voices``.

The OpenAI speech shape is forwarded through the same resolve, redaction,
quota and accounting pipeline as the other model routes. The successful response
is binary audio, so it is returned unchanged with a filename; there is no JSON
usage body to rewrite.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from gateway.accounting import TokenCounts
from gateway.db import release_connection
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
    if len(body.input) + len(body.instructions or "") > settings.speech.max_input_characters:
        raise BadRequestError(
            f"'input' and 'instructions' together are longer than this deployment accepts "
            f"({settings.speech.max_input_characters} characters).",
            code="input_too_long",
        )
    if body.voice is not None and (not body.voice.strip() or len(body.voice) > 200):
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
            body.screened_messages(),
            redactor=redactor,
            session=session,
            principal=principal,
            model=model,
            settings=settings,
            surface=SURFACE,
            request_id=request_id,
        )
        prompt_tokens = sum(
            estimator.count_text(str(message.get("content") or "")) for message in outcome.messages
        )
        _metered.enforce_input_limit(model, prompt_tokens)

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


def _voice_list(raw: list[Any], default: Any) -> dict[str, Any]:
    """The one shape ``GET /v1/audio/voices`` answers, which clients code against.

    Servers list voices as plain strings or as objects; an entry with no usable
    id is dropped.
    """
    voices: list[dict[str, str | None]] = []
    for entry in raw:
        item = {"id": entry} if isinstance(entry, str) else entry
        if not isinstance(item, dict):
            continue
        voice_id, name = item.get("id"), item.get("name")
        if not isinstance(voice_id, str) or not voice_id.strip():
            continue
        voices.append({"id": voice_id, "name": name if isinstance(name, str) else None})
    return {
        "voices": voices,
        "default_voice": default if isinstance(default, str) and default.strip() else None,
    }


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
    # Nothing below reads the database, and the provider may be slow.
    await release_connection(session)
    try:
        response = await upstream.get_json("/audio/voices", request_id=request_id)
    except UpstreamError as exc:
        raise UpstreamUnavailableError("The speech provider could not list its voices.") from exc
    # A provider with no voice list (OpenAI has none) is not an error.
    if response.status_code in (404, 405):
        return JSONResponse(content=_voice_list([], None))
    if response.status_code >= 400:
        return JSONResponse(
            status_code=response.status_code,
            content=response.payload
            or error_payload("The speech provider returned an error.", type_="api_error"),
        )
    payload = response.payload or {}
    raw = payload.get("voices")
    if not isinstance(raw, list):
        raise UpstreamUnavailableError("The speech provider returned an invalid voice list.")
    return JSONResponse(content=_voice_list(raw, payload.get("default_voice")))
