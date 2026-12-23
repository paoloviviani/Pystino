"""``POST /v1/audio/speech`` and ``GET /v1/audio/voices``, and their console twins.

The OpenAI speech shape is forwarded through the same resolve, redaction,
quota and accounting pipeline as the other model routes. The successful response
is binary audio, returned with a filename and otherwise as it came, except that
placeholder lengths in a WAV header are filled in; there is no JSON usage body to
rewrite.

``/v1`` takes a key or a token only, so the console's Speech screen, which has a
session cookie, has its own routes under ``/api/admin/speech``. They run the same
two functions with a principal built for the signed-in administrator and their
default billing group, so quotas, privacy rules, grants and accounting apply
exactly as on ``/v1``.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.accounting import TokenCounts, TokenEstimator
from gateway.accounting.cost import select_price
from gateway.config import Settings
from gateway.db import release_connection
from gateway.deps import (
    AdminUserDep,
    ControlHttpDep,
    EstimatorDep,
    Principal,
    PrincipalDep,
    ProvidersDep,
    QuotaDep,
    RedactorDep,
    SessionDep,
    SettingsDep,
    principal_for,
)
from gateway.errors import BadRequestError, UpstreamUnavailableError, error_payload
from gateway.models import ApiSurface, BillingMode, ModelKind, User
from gateway.plugins import registry as plugin_registry
from gateway.providers import ProviderRegistry
from gateway.quota import QuotaEngine
from gateway.redaction import Redactor
from gateway.routers import _metered
from gateway.routers.models import list_models
from gateway.routing import affinity_key
from gateway.schemas import SpeechModelChoice, SpeechModelChoices, SpeechRequest
from gateway.upstream import UpstreamError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["openai"])
admin_router = APIRouter(prefix="/api/admin/speech", tags=["admin"])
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
    return await _synthesize(
        request,
        body,
        principal=principal,
        session=session,
        settings=settings,
        quota=quota,
        redactor=redactor,
        providers=providers,
        estimator=estimator,
    )


async def _synthesize(
    request: Request,
    body: SpeechRequest,
    *,
    principal: Principal,
    session: AsyncSession,
    settings: Settings,
    quota: QuotaEngine,
    redactor: Redactor,
    providers: ProviderRegistry,
    estimator: TokenEstimator,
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
        _require_price(resolved, body.model)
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
        # Counted on what is actually sent: the redacted input and instructions.
        characters = sum(len(str(message.get("content") or "")) for message in outcome.messages)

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
            worst_case=TokenCounts(prompt=prompt_tokens, characters=characters),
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

        # Before the checks below: a reply that is refused as unusable was
        # still charged by the provider, and the row should say what it cost.
        metered.accounting.observe_payload({}, headers=response.headers)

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

        if _unplayable_wav(content_type, body.response_format, response.raw):
            return await metered.upstream_refused(
                status_code=502,
                upstream_status=response.status_code,
                message=_UNPLAYABLE_WAV,
                content=error_payload(
                    _UNPLAYABLE_WAV, type_="api_error", code="invalid_audio_response"
                ),
            )

        extension = _EXTENSIONS.get(_media_type(content_type), body.response_format)
        filename = f"speech.{extension}"
        return Response(
            content=_with_wav_lengths(response.raw),
            status_code=response.status_code,
            media_type=content_type or "application/octet-stream",
            headers={"content-disposition": f'inline; filename="{filename}"'},
            background=metered.completed_after_response(upstream_status=response.status_code),
        )

    return await _metered.serve_with_failover(session, plan, serve)


def _require_price(resolved: _metered.ResolvedModel, name: str) -> None:
    """Refuse a model that would be served free on a paid provider.

    The rule of the transcription route: a price row that charges nothing for
    the units this route meters, on a server the administrator does not run.
    One case is added. A provider on pass-through billing is charged what it
    reports, and where it reports nothing for speech (another Pystino) a model
    with no price row at all would be recorded at zero too.
    """
    provider = resolved.provider
    if plugin_registry.is_self_hosted(provider.plugin):
        return
    passthrough = provider.billing_mode is BillingMode.PROVIDER_REPORTED
    if passthrough and plugin_registry.reports_speech_cost(provider.plugin):
        return
    price = select_price(list(resolved.model.prices))
    if price is None:
        if not passthrough:
            return
    elif price.per_mchar is not None or price.input_per_mtok:
        return
    raise BadRequestError(
        f"{name!r} has no price per million characters, and no input token price. "
        "An administrator needs to set a rate on the model.",
        code="no_speech_price",
    )


#: The extension each audio media type is saved under; anything else keeps the
#: format that was asked for.
_EXTENSIONS = {
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/ogg": "opus",
    "audio/opus": "opus",
    "audio/flac": "flac",
    "audio/x-flac": "flac",
    "audio/aac": "aac",
    "audio/pcm": "pcm",
    "audio/l16": "pcm",
}

_UNPLAYABLE_WAV = (
    "The speech provider returned a WAV file that cannot be played. Choose another format."
)


def _media_type(content_type: str) -> str:
    return content_type.partition(";")[0].strip().lower()


def _unplayable_wav(content_type: str, requested: str, raw: bytes) -> bool:
    """A reply that claims to be WAV and has no RIFF header is bare PCM.

    Seen from Eden AI's ``amazon/neural``: no player can open it, because the
    sample rate is nowhere in the file.
    """
    media = _media_type(content_type)
    claims_wav = _EXTENSIONS.get(media) == "wav" or (
        requested == "wav" and media == "application/octet-stream"
    )
    return claims_wav and not raw.startswith(b"RIFF")


def _with_wav_lengths(raw: bytes) -> bytes:
    """The same WAV with its real lengths, where the header overstates them.

    An encoder that cannot seek back leaves ``0xFFFFFFFF`` in the RIFF and
    ``data`` sizes, and a player then shows a clip of many hours. Kokoro-FastAPI
    v0.10.0 does so even with ``stream: false``. Anything else is left alone.
    """
    if raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        return raw
    position = 12
    while position + 8 <= len(raw):
        size = int.from_bytes(raw[position + 4 : position + 8], "little")
        start = position + 8
        if raw[position : position + 4] == b"data":
            actual = len(raw) - start
            stated = int.from_bytes(raw[4:8], "little")
            if size <= actual and stated <= len(raw) - 8:
                return raw
            actual = min(size, actual)
            return b"".join(
                (
                    b"RIFF",
                    (len(raw) - 8).to_bytes(4, "little"),
                    raw[8 : position + 4],
                    actual.to_bytes(4, "little"),
                    raw[start:],
                )
            )
        # Chunks are padded to an even length.
        position = start + size + size % 2
    return raw


#: How many of a voice's languages are named beside it.
_LANGUAGES_SHOWN = 3


def _voice_name(voice_id: str, name: str | None, languages: Any) -> str | None:
    """The name with the voice's languages, so that a user can tell voices apart."""
    if not isinstance(languages, list):
        return name
    known = [value.strip() for value in languages if isinstance(value, str) and value.strip()]
    if not known:
        return name
    shown = known[:_LANGUAGES_SHOWN]
    if len(known) > _LANGUAGES_SHOWN:
        shown.append("...")
    return f"{name or voice_id} ({', '.join(shown)})"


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
        shown = _voice_name(
            voice_id, name if isinstance(name, str) else None, item.get("languages")
        )
        voices.append({"id": voice_id, "name": shown})
    if not (isinstance(default, str) and default.strip()):
        # Eden AI marks the model's default on the entry itself.
        default = next(
            (
                entry["id"]
                for entry in raw
                if isinstance(entry, dict)
                and entry.get("default") is True
                and isinstance(entry.get("id"), str)
            ),
            None,
        )
    return {
        "voices": voices,
        "default_voice": default if default and default.strip() else None,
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
    return await _voices(
        request,
        model,
        principal=principal,
        session=session,
        settings=settings,
        providers=providers,
    )


async def _voices(
    request: Request,
    model: str,
    *,
    principal: Principal,
    session: AsyncSession,
    settings: Settings,
    providers: ProviderRegistry,
) -> Response:
    if not model.strip():
        raise BadRequestError("'model' must not be empty.")
    resolved = await _metered.resolve_model(session, model, principal=principal, surface=SURFACE)
    upstream = await _metered.resolve_upstream(providers, resolved)
    request_id = _metered.request_id_for(request, settings)
    # Nothing below reads the database, and the provider may be slow.
    await release_connection(session)
    try:
        # Always name the model: Eden AI otherwise lists every vendor's voices,
        # and Kokoro-FastAPI ignores the parameter.
        query = urlencode({"model": resolved.upstream_model})
        response = await upstream.get_json(f"/audio/voices?{query}", request_id=request_id)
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
        raw = payload.get("data")
    if not isinstance(raw, list):
        raise UpstreamUnavailableError("The speech provider returned an invalid voice list.")
    return JSONResponse(content=_voice_list(raw, payload.get("default_voice")))


# -- the console's Speech screen ----------------------------------------------


def _as_principal(user: User) -> Principal:
    """The signed-in administrator as a ``/v1`` caller billing their default group."""
    return principal_for(user, pinned=None)


@admin_router.get("/models", response_model=SpeechModelChoices)
async def console_speech_models(
    user: AdminUserDep,
    session: SessionDep,
    control_http: ControlHttpDep,
    settings: SettingsDep,
) -> SpeechModelChoices:
    """The speech models this administrator may use: what ``/v1/models`` would list."""
    listed = await list_models(
        _as_principal(user), session, control_http, settings, include=ModelKind.SPEECH.value
    )
    return SpeechModelChoices(
        data=[SpeechModelChoice(id=card.id, display_name=card.display_name) for card in listed.data]
    )


@admin_router.get("/voices", response_model=None)
async def console_speech_voices(
    request: Request,
    model: str,
    user: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    providers: ProvidersDep,
) -> Response:
    return await _voices(
        request,
        model,
        principal=_as_principal(user),
        session=session,
        settings=settings,
        providers=providers,
    )


@admin_router.post("", response_model=None)
async def console_synthesize_speech(
    request: Request,
    body: SpeechRequest,
    user: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    quota: QuotaDep,
    redactor: RedactorDep,
    providers: ProvidersDep,
    estimator: EstimatorDep,
) -> Response:
    return await _synthesize(
        request,
        body,
        principal=_as_principal(user),
        session=session,
        settings=settings,
        quota=quota,
        redactor=redactor,
        providers=providers,
        estimator=estimator,
    )
