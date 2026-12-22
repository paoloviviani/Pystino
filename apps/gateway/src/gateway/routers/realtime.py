"""``GET /v1/realtime?intent=transcription``: live speech to text (ADR 0146).

A WebSocket that follows OpenAI's Realtime transcription contract (so OpenAI's
realtime client libraries work against it), offered only for models whose
upstream has a *native* live mode: no emulation. Any other transcription model
is refused at the upgrade with a 409 ``realtime_transcription_unavailable``
that says to use ``POST /v1/audio/transcriptions``; ``GET /v1/models`` says which are which
(``supported_features`` has ``realtime_transcription``).

**Before the socket is accepted**, exactly what the batch route does before it
calls anything, in the same order, answered as an HTTP denial (status and the
usual error body) on the upgrade: the credential (``Authorization: Bearer``, or
``api-key``; a browser cannot set headers on a WebSocket, so a browser reaches
this through its own server, as Cerea's does), the model and the caller's
access groups, the privacy rules (a routing rule that refuses, and
``transcription.allowed_under_redaction``), a per-user concurrency cap, and the
reservation against cost caps (the first slice must fit: the P50 headroom
rule). Only then is the upgrade accepted.

**Not offered**: a private (bring-your-own-key) model. Its upstream is reached
through a guarded HTTP client that checks the address at connect time, and the
live socket would bypass it.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Request, WebSocket
from fastapi.responses import JSONResponse
from starlette.responses import Response

from gateway.accounting import TokenCounts, select_price
from gateway.deps import get_principal
from gateway.errors import (
    AuthenticationError,
    BadRequestError,
    GatewayError,
    PermissionError_,
    TooManyRequestsError,
)
from gateway.models import ApiSurface, UsageStatus
from gateway.plugins import registry as plugin_registry
from gateway.plugins.base import realtime_transcription_adapter
from gateway.realtime import session as session_module
from gateway.realtime.adapters import ADAPTERS
from gateway.realtime.events import UNAVAILABLE_CODE, UNAVAILABLE_MESSAGE
from gateway.realtime.meter import RESERVE_SLICE_SECONDS, SessionMeter
from gateway.realtime.session import LiveSession, Params
from gateway.routers import _metered
from gateway.routers.transcription import redaction_in_force

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["openai"])

SURFACE = ApiSurface.TRANSCRIPTION_REALTIME


class RealtimeUnavailableError(GatewayError):
    """This model has no native live mode: use the file route."""

    status_code = 409
    code = UNAVAILABLE_CODE


async def _deny(websocket: WebSocket, response: Response, code: str) -> None:
    """Refuse the upgrade with an HTTP answer, or a policy close where the server cannot."""
    try:
        await websocket.send_denial_response(response)
    except RuntimeError:
        await websocket.close(code=1008, reason=code)


async def _deny_error(websocket: WebSocket, exc: GatewayError) -> None:
    headers = {"www-authenticate": "Bearer"} if isinstance(exc, AuthenticationError) else None
    await _deny(
        websocket,
        JSONResponse(status_code=exc.status_code, content=exc.to_payload(), headers=headers),
        exc.code or "refused",
    )


@router.websocket("/realtime")
async def realtime(websocket: WebSocket) -> None:
    app = websocket.app
    settings = app.state.settings
    # The routes' dependencies are written against `Request`; a WebSocket scope
    # with the HTTP type is the same headers, query and app state.
    request = Request({**websocket.scope, "type": "http", "method": "GET"})
    params = websocket.query_params
    held: Any = None
    try:
        if params.get("intent") != "transcription":
            raise BadRequestError(
                "Only live transcription is served: connect with ?intent=transcription.",
                code="unsupported_intent",
            )
        model_name = (params.get("model") or "").strip()
        if not model_name:
            raise BadRequestError(
                "'model' is required: connect to /v1/realtime?intent=transcription&model=<model>.",
                code="model_required",
            )
        async with app.state.session_factory() as db:
            principal = await get_principal(request, db)
            request_id = _metered.request_id_for(request, settings)
            resolved = await _metered.resolve_model(
                db, model_name, principal=principal, surface=SURFACE
            )
            model = resolved.model
            plugin = _plugin_of(resolved.provider.plugin)
            adapter_name = (
                None
                if model.is_private or plugin is None
                else realtime_transcription_adapter(
                    plugin, resolved.upstream_model, model.supported_features or []
                )
            )
            if adapter_name is None or adapter_name not in ADAPTERS:
                # A refused upgrade (409), not an event after accept: a client
                # that falls back to the file route needs no live socket to learn it.
                raise RealtimeUnavailableError(UNAVAILABLE_MESSAGE)
            upstream = await _metered.resolve_upstream(app.state.providers, resolved)

            facts, combined = await _metered.plan_privacy(
                request, kind="chat", principal=principal, model=model, surface=SURFACE
            )
            if combined.refused:
                assert combined.winner is not None
                await _metered.refuse_by_rule(
                    request,
                    db,
                    principal=principal,
                    model=model,
                    surface=SURFACE,
                    settings=settings,
                    request_id=request_id,
                    routing=_metered._routing_for(request, facts, combined, outcome="refused"),
                    rule_name=combined.winner.rule.name,
                    pipeline_name=combined.winner.pipeline.name,
                    why="this request is not allowed.",
                )
            if not settings.transcription.allowed_under_redaction and redaction_in_force(
                _metered.effective_policy_of(request, combined), settings, app.state.redactor
            ):
                raise PermissionError_(
                    "A redaction rule applies to this request, and audio cannot be screened "
                    "before it reaches the provider. This deployment does not allow "
                    "transcription under redaction.",
                    code="transcription_not_allowed_under_redaction",
                )
            price = select_price(list(model.prices))
            if (
                price is not None
                and price.per_minute is None
                and not price.input_per_mtok
                and not price.output_per_mtok
                and not plugin_registry.is_self_hosted(resolved.provider.plugin)
            ):
                raise BadRequestError(
                    f"{model_name!r} has no per-minute price, and its token prices are zero. "
                    "An administrator needs to set a rate per minute of audio on the model.",
                    code="no_per_minute_price",
                )

            sessions: dict[Any, int] | None = getattr(app.state, "realtime_sessions", None)
            if sessions is None:
                sessions = app.state.realtime_sessions = {}
            user_id = principal.user.id
            if sessions.get(user_id, 0) >= session_module.MAX_SESSIONS_PER_USER:
                raise TooManyRequestsError(
                    f"At most {session_module.MAX_SESSIONS_PER_USER} live transcription sessions "
                    "may be open at once; close one first.",
                    code="too_many_sessions",
                )
            # The first slice of audio, reserved against every cap like any
            # request; the cost headroom must hold all of it (P50).
            metered = await _metered.begin(
                fx=app.state.fx,
                session_factory=app.state.session_factory,
                session=db,
                principal=principal,
                settings=settings,
                quota=app.state.quota_engine,
                estimator=app.state.token_estimator,
                resolved=resolved,
                surface=SURFACE,
                request_id=request_id,
                worst_case=TokenCounts(audio_seconds=Decimal(RESERVE_SLICE_SECONDS)),
                outcome=None,
                streamed=True,
            )
            if isinstance(metered, JSONResponse):
                await _deny(websocket, metered, "quota_exceeded")
                return
            sessions[user_id] = sessions.get(user_id, 0) + 1
            held = (sessions, user_id)
    except GatewayError as exc:
        await _deny_error(websocket, exc)
        return

    meter = SessionMeter(
        metered,
        resolved=resolved,
        principal=principal,
        settings=settings,
        quota=app.state.quota_engine,
        fx=app.state.fx,
        session_factory=app.state.session_factory,
        max_session_seconds=session_module.MAX_SESSION_SECONDS,
    )
    adapter_cls = ADAPTERS[adapter_name]

    def make_adapter(live: Params) -> Any:
        return adapter_cls(
            upstream,
            upstream_model=resolved.upstream_model,
            rate=live.rate,
            language=live.language,
            keywords=live.keywords,
            request_id=request_id,
        )

    try:
        try:
            await websocket.accept()
        except Exception:
            # The client left between the upgrade and the accept: the row and
            # the reservation exist, so they are settled all the same.
            await meter.settle(
                seconds=Decimal(0),
                status=UsageStatus.CLIENT_DISCONNECTED,
                error_code="client_disconnected",
                error_message=None,
                reported=None,
            )
            return
        await LiveSession(
            websocket, model_name=model_name, make_adapter=make_adapter, meter=meter
        ).run()
    finally:
        sessions, user_id = held
        left = sessions.get(user_id, 1) - 1
        if left > 0:
            sessions[user_id] = left
        else:
            sessions.pop(user_id, None)


def _plugin_of(name: str | None) -> Any:
    try:
        return plugin_registry.resolve(name)
    except plugin_registry.UnknownPluginError:
        return None
