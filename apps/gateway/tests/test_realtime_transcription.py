"""``GET /v1/realtime?intent=transcription``: live speech to text (ADR 0146).

The gateway is served by a real uvicorn on a loopback port inside the test's
event loop (a WebSocket needs a real server; Starlette's TestClient would run
the app on another loop and another database connection), and the upstream is
an in-process fake Mistral built from Mistral's documentation: it speaks the
protocol the docs list (``session.created``, ``session.update``,
``input_audio.append`` / ``.end``, ``transcription.text.delta`` / ``.done``,
``error``) and nothing else, so a translator that guessed a field the docs do not
have fails here.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import http
import json
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import uvicorn
from conftest import Seeded
from fastapi import FastAPI
from gateway.config import Settings
from gateway.db import create_engine
from gateway.main import create_app, init_app_state, shutdown_app_state
from gateway.models import (
    ApiKey,
    ApiSurface,
    Base,
    BillingMode,
    Group,
    GroupModelAccess,
    LimitMetric,
    LimitRule,
    LimitScope,
    Membership,
    MembershipSource,
    ModelDef,
    ModelKind,
    ModelPrice,
    Provider,
    UsageRecord,
    UsageStatus,
    User,
)
from gateway.realtime import meter as meter_module
from gateway.realtime import session as session_module
from gateway.realtime.adapters import ADAPTERS
from gateway.realtime.session import Params, UpdateRefused, parse_session_update
from gateway.routers import realtime as realtime_router
from gateway.secrets import SecretBox, hint_for
from gateway.security import generate_api_key
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_transcription import (
    environment_with_detector,
    put_redaction_in_force,
    switch_engine,
)
from websockets.asyncio.client import ClientConnection, connect
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed, InvalidStatus

MISTRAL_KEY = "mistral-secret-key"
LIVE_MODEL = "voxtral-mini-transcribe-realtime-3"


def pcm(seconds: float, rate: int = 24000) -> bytes:
    return b"\x01\x02" * int(seconds * rate)


def append(data: bytes) -> str:
    return json.dumps(
        {"type": "input_audio_buffer.append", "audio": base64.b64encode(data).decode()}
    )


COMMIT = json.dumps({"type": "input_audio_buffer.commit"})


# --------------------------------------------------------------------------
# a Mistral built from its documentation
# --------------------------------------------------------------------------


@dataclass
class Connection:
    path: str
    authorization: str | None
    events: list[dict[str, Any]] = field(default_factory=list)
    closed_by_client: bool = False

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [event for event in self.events if event["type"] == kind]


class FakeMistral:
    """``wss://.../v1/audio/transcriptions/realtime?model=`` as documented.

    ``mode``: ``ok``; ``drop`` closes the connection after the first audio;
    ``error`` answers the first audio with an ``error`` event.
    """

    def __init__(self) -> None:
        self.connections: list[Connection] = []
        self.mode = "ok"
        self.port = 0
        self._server: Any = None

    async def _gate(self, connection: ServerConnection, request: Any) -> Any:
        if request.headers.get("Authorization") != f"Bearer {MISTRAL_KEY}":
            return connection.respond(http.HTTPStatus.UNAUTHORIZED, "bad key\n")
        return None

    async def _handle(self, ws: ServerConnection) -> None:
        conn = Connection(ws.request.path, ws.request.headers.get("Authorization"))
        self.connections.append(conn)
        await ws.send(json.dumps({"type": "session.created", "session": {}}))
        words: list[str] = []
        try:
            async for raw in ws:
                message = json.loads(raw)
                conn.events.append(message)
                if message["type"] == "input_audio.append":
                    if self.mode == "drop":
                        await ws.close(1011)
                        return
                    if self.mode == "error":
                        await ws.send(
                            json.dumps(
                                {"type": "error", "error": {"message": "bad audio", "code": 3001}}
                            )
                        )
                        await ws.close()
                        return
                    word = f"w{len(words) + 1}"
                    words.append(word)
                    await ws.send(
                        json.dumps({"type": "transcription.text.delta", "text": f"{word} "})
                    )
                elif message["type"] == "input_audio.end":
                    await ws.send(
                        json.dumps(
                            {
                                "type": "transcription.done",
                                "text": "".join(f"{w} " for w in words).strip(),
                                "segments": [],
                                "language": "en",
                                "model": LIVE_MODEL,
                                "usage": {},
                            }
                        )
                    )
                    await ws.close()
                    return
        except ConnectionClosed:
            pass
        # Reached only when the client (the gateway) went away first: every
        # path that ends the turn from here returns above.
        conn.closed_by_client = True

    async def start(self) -> None:
        self._server = await serve(self._handle, "127.0.0.1", 0, process_request=self._gate)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self._server.close()
        await self._server.wait_closed()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"


@pytest_asyncio.fixture
async def mistral() -> AsyncIterator[FakeMistral]:
    fake = FakeMistral()
    await fake.start()
    try:
        yield fake
    finally:
        await fake.stop()


class Served:
    """A gateway app served by uvicorn on a loopback port."""

    def __init__(self, app: FastAPI) -> None:
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="off")
        )
        self.task: asyncio.Task[None] | None = None
        self.port = 0

    async def start(self) -> None:
        self.task = asyncio.create_task(self.server.serve())
        for _ in range(200):
            if self.server.started:
                break
            await asyncio.sleep(0.02)
        self.port = self.server.servers[0].sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self.server.should_exit = True
        if self.task is not None:
            await asyncio.wait_for(self.task, 10)

    def url(
        self, model: str | None = LIVE_MODEL, intent: str = "transcription", **extra: str
    ) -> str:
        query = {"intent": intent, **({"model": model} if model else {}), **extra}
        return f"ws://127.0.0.1:{self.port}/v1/realtime?" + "&".join(
            f"{k}={v}" for k, v in query.items()
        )


@pytest_asyncio.fixture
async def served(app: FastAPI) -> AsyncIterator[Served]:
    served = Served(app)
    await served.start()
    try:
        yield served
    finally:
        await served.stop()


# --------------------------------------------------------------------------
# seeding
# --------------------------------------------------------------------------


async def add_live_model(
    factory: async_sessionmaker[AsyncSession],
    seeded: Seeded,
    base_url: str,
    *,
    name: str = LIVE_MODEL,
    upstream: str = LIVE_MODEL,
    plugin: str | None = "mistral",
    key: str = MISTRAL_KEY,
    per_minute: str | None = "0.60",
    features: list[str] | None = None,
    billing_mode: BillingMode = BillingMode.OWN_PRICES,
    grant: bool = True,
    kind: ModelKind = ModelKind.TRANSCRIPTION,
) -> ModelDef:
    box = SecretBox(["test-encryption-key-not-for-production"])
    async with factory() as db:
        provider = Provider(
            name=f"p-{uuid.uuid4().hex[:6]}",
            base_url=base_url,
            api_key_encrypted=box.encrypt(key),
            api_key_hint=hint_for(key),
            plugin=plugin,
            billing_mode=billing_mode,
        )
        db.add(provider)
        await db.flush()
        model = ModelDef(
            name=name,
            upstream_model=upstream,
            provider_id=provider.id,
            kind=kind,
            supported_features=features or [],
        )
        db.add(model)
        await db.flush()
        if per_minute is not None:
            db.add(
                ModelPrice(
                    model_id=model.id,
                    input_per_mtok=Decimal(0),
                    output_per_mtok=Decimal(0),
                    per_minute=Decimal(per_minute),
                    currency="EUR",
                )
            )
        if grant:
            db.add(GroupModelAccess(group_id=seeded.group.id, model_id=model.id))
        await db.commit()
        return model


@pytest_asyncio.fixture
async def live(
    session_factory: async_sessionmaker[AsyncSession], seeded: Seeded, mistral: FakeMistral
) -> ModelDef:
    return await add_live_model(session_factory, seeded, mistral.base_url)


async def rows(factory: async_sessionmaker[AsyncSession]) -> list[UsageRecord]:
    async with factory() as db:
        return list(
            (
                await db.execute(
                    select(UsageRecord).where(
                        UsageRecord.api_surface == ApiSurface.TRANSCRIPTION_REALTIME
                    )
                )
            )
            .scalars()
            .all()
        )


async def one_row(
    factory: async_sessionmaker[AsyncSession], *, status: UsageStatus | None = None
) -> UsageRecord:
    """The session's row, once it has been settled (it is written after the close)."""
    for _ in range(100):
        found = await rows(factory)
        if len(found) == 1 and found[0].status is not UsageStatus.IN_PROGRESS:
            assert status is None or found[0].status is status, found[0].status
            return found[0]
        await asyncio.sleep(0.05)
    raise AssertionError(f"no settled row: {[r.status for r in await rows(factory)]}")


async def next_event(ws: ClientConnection, wait: float = 5) -> dict[str, Any]:
    return json.loads(await asyncio.wait_for(ws.recv(), wait))


async def until(ws: ClientConnection, kind: str, wait: float = 5) -> dict[str, Any]:
    seen: list[str] = []
    while True:
        event = await next_event(ws, wait)
        seen.append(event["type"])
        if event["type"] == kind:
            return event
        assert event["type"] != "error" or kind == "error", (event, seen)


async def open_session(served: Served, seeded: Seeded, **kwargs: Any) -> ClientConnection:
    ws = await connect(served.url(**kwargs), additional_headers=seeded.auth)
    assert (await next_event(ws))["type"] == "session.created"
    return ws


async def closed(ws: ClientConnection) -> int:
    with contextlib.suppress(ConnectionClosed):
        await asyncio.wait_for(ws.recv(), 5)
    await asyncio.wait_for(ws.wait_closed(), 5)
    assert ws.close_code is not None
    return ws.close_code


# --------------------------------------------------------------------------
# the event mapping
# --------------------------------------------------------------------------


class TestMistralTranslation:
    async def test_a_turn_maps_every_event_and_is_billed_on_the_audio_received(
        self,
        served: Served,
        seeded: Seeded,
        live: ModelDef,
        mistral: FakeMistral,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        ws = await connect(served.url(), additional_headers=seeded.auth)
        created = await next_event(ws)
        assert created["type"] == "session.created"
        assert created["session"]["model"] == LIVE_MODEL
        assert created["session"]["limits"]["max_session_seconds"] == 1800

        await ws.send(
            json.dumps(
                {
                    "type": "session.update",
                    "session": {
                        "type": "transcription",
                        "audio": {
                            "input": {
                                "format": {"type": "audio/pcm", "rate": 24000},
                                "transcription": {
                                    "model": LIVE_MODEL,
                                    "language": "en",
                                    "keywords": ["Pystino"],
                                },
                                "turn_detection": None,
                            }
                        },
                    },
                }
            )
        )
        assert (await next_event(ws))["type"] == "session.updated"

        await ws.send(append(pcm(0.5)))
        await ws.send(append(pcm(0.5)))
        first = await until(ws, "conversation.item.input_audio_transcription.delta")
        second = await until(ws, "conversation.item.input_audio_transcription.delta")
        assert (first["delta"], second["delta"]) == ("w1 ", "w2 ")
        assert first["item_id"] == second["item_id"]

        await ws.send(COMMIT)
        committed = await until(ws, "input_audio_buffer.committed")
        assert committed["item_id"] == first["item_id"]
        done = await until(ws, "conversation.item.input_audio_transcription.completed")
        assert done["item_id"] == first["item_id"]
        assert done["transcript"] == "w1 w2"
        assert done["usage"] == {"type": "duration", "seconds": 1.0}

        await ws.close()
        record = await one_row(session_factory, status=UsageStatus.COMPLETED)
        # Exactly the audio received, measured: 1 s at 0.60 per minute.
        assert record.audio_seconds == Decimal("1.000")
        assert record.audio_seconds_source == "measured"
        assert record.cost == Decimal("0.01")
        assert record.api_surface is ApiSurface.TRANSCRIPTION_REALTIME

        # What Mistral was sent: documented events only, with our key.
        (upstream,) = mistral.connections
        assert upstream.authorization == f"Bearer {MISTRAL_KEY}"
        assert upstream.path.endswith(f"/v1/audio/transcriptions/realtime?model={LIVE_MODEL}")
        update = upstream.of("session.update")[0]["session"]
        assert update == {
            "audio_format": {"encoding": "pcm_s16le", "sample_rate": 24000},
            "language": "en",
            "context_bias": ["Pystino"],
        }
        assert len(upstream.of("input_audio.append")) == 2
        assert len(upstream.of("input_audio.end")) == 1
        assert base64.b64decode(upstream.of("input_audio.append")[0]["audio"]) == pcm(0.5)

    async def test_each_turn_is_its_own_upstream_connection(
        self, served: Served, seeded: Seeded, live: ModelDef, mistral: FakeMistral
    ) -> None:
        ws = await open_session(served, seeded)
        items = []
        for _ in range(2):
            await ws.send(append(pcm(0.2)))
            await ws.send(COMMIT)
            items.append((await until(ws, "input_audio_buffer.committed"))["item_id"])
            done = await until(ws, "conversation.item.input_audio_transcription.completed")
            assert done["item_id"] == items[-1]
            assert done["transcript"] == "w1"
        assert items[0] != items[1]
        assert len(mistral.connections) == 2
        await ws.close()

    async def test_clear_drops_the_turn_but_it_is_still_billed(
        self,
        served: Served,
        seeded: Seeded,
        live: ModelDef,
        mistral: FakeMistral,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        ws = await open_session(served, seeded)
        await ws.send(append(pcm(1.0)))
        await ws.send(json.dumps({"type": "input_audio_buffer.clear"}))
        assert (await until(ws, "input_audio_buffer.cleared"))[
            "type"
        ] == "input_audio_buffer.cleared"
        await ws.send(COMMIT)  # nothing left to commit
        error = await until(ws, "error")
        assert error["error"]["code"] == "input_audio_buffer_commit_empty"
        await ws.close()
        record = await one_row(session_factory)
        assert record.audio_seconds == Decimal("1.000")
        assert mistral.connections[0].of("input_audio.end") == []

    async def test_a_mistral_error_fails_the_turn_and_the_session_goes_on(
        self, served: Served, seeded: Seeded, live: ModelDef, mistral: FakeMistral
    ) -> None:
        mistral.mode = "error"
        ws = await open_session(served, seeded)
        await ws.send(append(pcm(0.2)))
        await ws.send(COMMIT)
        failed = await until(ws, "conversation.item.input_audio_transcription.failed")
        assert failed["error"]["message"] == "bad audio"
        assert failed["error"]["code"] == "3001"
        mistral.mode = "ok"
        await ws.send(append(pcm(0.2)))
        await ws.send(COMMIT)
        done = await until(ws, "conversation.item.input_audio_transcription.completed")
        assert done["transcript"] == "w1"
        await ws.close()

    async def test_the_flat_session_update_a_client_may_send_first(
        self, served: Served, seeded: Seeded, live: ModelDef, mistral: FakeMistral
    ) -> None:
        ws = await open_session(served, seeded)
        await ws.send(
            json.dumps(
                {
                    "type": "session.update",
                    "session": {
                        "input_audio_format": "pcm16",
                        "input_audio_transcription": {"model": LIVE_MODEL, "language": "fr"},
                        "turn_detection": None,
                    },
                }
            )
        )
        assert (await next_event(ws))["type"] == "session.updated"
        await ws.send(append(pcm(0.1)))
        await ws.send(COMMIT)
        await until(ws, "conversation.item.input_audio_transcription.completed")
        assert mistral.connections[0].of("session.update")[0]["session"]["language"] == "fr"
        await ws.close()

    async def test_sixteen_kilohertz_is_passed_to_mistral_as_it_is(
        self, served: Served, seeded: Seeded, live: ModelDef, mistral: FakeMistral
    ) -> None:
        ws = await open_session(served, seeded)
        await ws.send(
            json.dumps({"type": "session.update", "session": {"input_audio_format": "pcm16"}})
        )
        await next_event(ws)
        await ws.send(
            json.dumps(
                {
                    "type": "transcription_session.update",
                    "session": {
                        "audio": {"input": {"format": {"type": "audio/pcm", "rate": 16000}}}
                    },
                }
            )
        )
        assert (await next_event(ws))["type"] == "transcription_session.updated"
        await ws.send(append(pcm(0.5, 16000)))
        await ws.send(COMMIT)
        done = await until(ws, "conversation.item.input_audio_transcription.completed")
        assert done["usage"]["seconds"] == 0.5
        update = mistral.connections[0].of("session.update")[0]["session"]
        assert update["audio_format"]["sample_rate"] == 16000
        await ws.close()


class TestUpstreamFailures:
    async def test_a_dropped_upstream_ends_the_session_with_an_error_and_a_1011(
        self,
        served: Served,
        seeded: Seeded,
        live: ModelDef,
        mistral: FakeMistral,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        mistral.mode = "drop"
        ws = await open_session(served, seeded)
        await ws.send(append(pcm(0.5)))
        error = await until(ws, "error")
        assert error["error"]["code"] == "upstream_closed"
        assert await closed(ws) == 1011
        record = await one_row(session_factory, status=UsageStatus.UPSTREAM_ERROR)
        assert record.audio_seconds == Decimal("0.500")

    async def test_a_refused_handshake_is_an_upstream_auth_error(
        self,
        served: Served,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        mistral: FakeMistral,
    ) -> None:
        await add_live_model(session_factory, seeded, mistral.base_url, key="wrong")
        ws = await open_session(served, seeded)
        await ws.send(append(pcm(0.5)))
        error = await until(ws, "error")
        assert error["error"]["code"] == "upstream_auth"
        assert "401" in error["error"]["message"]
        # The caller never sees the key, ours or theirs.
        assert "wrong" not in json.dumps(error)
        assert await closed(ws) == 1011
        await one_row(session_factory, status=UsageStatus.UPSTREAM_ERROR)

    async def test_a_client_that_vanishes_is_still_metered_and_settled(
        self,
        served: Served,
        seeded: Seeded,
        live: ModelDef,
        mistral: FakeMistral,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        ws = await open_session(served, seeded)
        await ws.send(append(pcm(1.5)))
        await until(ws, "conversation.item.input_audio_transcription.delta")
        ws.transport.abort()
        record = await one_row(session_factory, status=UsageStatus.CLIENT_DISCONNECTED)
        assert record.audio_seconds == Decimal("1.500")
        for _ in range(50):
            if mistral.connections[0].closed_by_client:
                break
            await asyncio.sleep(0.05)
        assert mistral.connections[0].closed_by_client


# --------------------------------------------------------------------------
# before the socket is accepted
# --------------------------------------------------------------------------


async def refused(
    served: Served, seeded: Seeded | None, **kwargs: Any
) -> tuple[int, dict[str, Any]]:
    headers = seeded.auth if seeded else {}
    with pytest.raises(InvalidStatus) as caught:
        await connect(served.url(**kwargs), additional_headers=headers)
    response = caught.value.response
    return response.status_code, json.loads(response.body)


class TestEngineSwitchedOnInTheConsole:
    """The environment says ``noop``; the running engine decides."""

    @pytest.fixture
    def settings(self, settings: Settings) -> Settings:
        return environment_with_detector(settings, "noop")

    async def test_the_redaction_switch_applies(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        settings: Settings,
        served: Served,
        seeded: Seeded,
        live: ModelDef,
        mistral: FakeMistral,
    ) -> None:
        settings.transcription.allowed_under_redaction = False
        await switch_engine(app, client, seeded, "http")
        status, body = await refused(served, seeded)
        assert (status, body["error"]["code"]) == (403, "transcription_not_allowed_under_redaction")
        assert mistral.connections == []


class TestEngineSwitchedOffInTheConsole:
    @pytest.fixture
    def settings(self, settings: Settings) -> Settings:
        return environment_with_detector(settings, "http")

    async def test_live_transcription_is_no_longer_refused(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        settings: Settings,
        served: Served,
        seeded: Seeded,
        live: ModelDef,
    ) -> None:
        settings.transcription.allowed_under_redaction = False
        await switch_engine(app, client, seeded, "noop")
        async with connect(served.url(), additional_headers=seeded.auth) as ws:
            assert (await next_event(ws))["type"] == "session.created"


class TestRefusedAtTheUpgrade:
    async def test_no_credential_is_a_401(self, served: Served, live: ModelDef) -> None:
        status, body = await refused(served, None)
        assert status == 401
        assert body["error"]["code"] == "invalid_api_key"

    async def test_a_wrong_key_is_a_401(self, served: Served, live: ModelDef) -> None:
        with pytest.raises(InvalidStatus) as caught:
            await connect(served.url(), additional_headers={"authorization": "Bearer gwk_nope"})
        assert caught.value.response.status_code == 401

    async def test_only_transcription_is_served(
        self, served: Served, seeded: Seeded, live: ModelDef
    ) -> None:
        status, body = await refused(served, seeded, intent="conversation")
        assert (status, body["error"]["code"]) == (400, "unsupported_intent")

    async def test_the_model_is_required(
        self, served: Served, seeded: Seeded, live: ModelDef
    ) -> None:
        status, body = await refused(served, seeded, model=None)
        assert (status, body["error"]["code"]) == (400, "model_required")

    async def test_a_model_outside_the_callers_groups_is_refused(
        self,
        served: Served,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        mistral: FakeMistral,
    ) -> None:
        await add_live_model(session_factory, seeded, mistral.base_url, grant=False)
        status, _ = await refused(served, seeded)
        assert status in (403, 404)

    async def test_a_chat_model_is_refused_with_its_own_route_named(
        self, served: Served, seeded: Seeded
    ) -> None:
        status, body = await refused(served, seeded, model="test-model")
        assert status == 400
        assert "/v1/chat/completions" in body["error"]["message"]

    async def test_a_hosted_model_without_a_price_is_refused(
        self,
        served: Served,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        mistral: FakeMistral,
    ) -> None:
        async with session_factory() as db:
            model = await add_live_model(
                session_factory, seeded, mistral.base_url, per_minute=None, name="free"
            )
            db.add(
                ModelPrice(
                    model_id=model.id,
                    input_per_mtok=Decimal(0),
                    output_per_mtok=Decimal(0),
                    per_minute=None,
                    currency="EUR",
                )
            )
            await db.commit()
        status, body = await refused(served, seeded, model="free")
        assert (status, body["error"]["code"]) == (400, "no_per_minute_price")

    async def test_the_redaction_switch_applies(
        self,
        app: FastAPI,
        settings: Settings,
        served: Served,
        seeded: Seeded,
        live: ModelDef,
    ) -> None:
        put_redaction_in_force(app, settings)
        settings.transcription.allowed_under_redaction = False
        status, body = await refused(served, seeded)
        assert (status, body["error"]["code"]) == (403, "transcription_not_allowed_under_redaction")

    async def test_a_cost_cap_without_headroom_for_the_first_slice_refuses_the_upgrade(
        self,
        served: Served,
        seeded: Seeded,
        live: ModelDef,
        mistral: FakeMistral,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        # 60 s at 0.60 per minute is 0.60; the cap has 0.05 in it.
        async with session_factory() as db:
            db.add(
                LimitRule(
                    name="five cents",
                    scope=LimitScope.GROUP,
                    scope_id=seeded.group.id,
                    metric=LimitMetric.COST,
                    window_seconds=3600,
                    limit_value=Decimal("0.05"),
                )
            )
            await db.commit()
        status, body = await refused(served, seeded)
        assert (status, body["error"]["code"]) == (429, "quota_exceeded")
        assert mistral.connections == []
        assert await rows(session_factory) == []


class TestNoEmulation:
    async def _expect_unavailable(self, served: Served, seeded: Seeded, model: str) -> None:
        # Refused at the upgrade (a non-101 status), so a client falls back to the
        # file route without ever holding a socket.
        status, body = await refused(served, seeded, model=model)
        assert (status, body["error"]["code"]) == (409, "realtime_transcription_unavailable")
        assert "/v1/audio/transcriptions" in body["error"]["message"]

    async def test_a_file_only_provider_gets_an_error_event_and_a_close(
        self,
        served: Served,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        mistral: FakeMistral,
    ) -> None:
        await add_live_model(
            session_factory,
            seeded,
            mistral.base_url,
            name="whisper",
            upstream="whisper-large-v3",
            plugin=None,
            # Typed by hand, and not believed.
            features=["realtime_transcription"],
        )
        await self._expect_unavailable(served, seeded, "whisper")
        assert mistral.connections == []

    async def test_a_mistral_batch_model_is_not_live(
        self,
        served: Served,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        mistral: FakeMistral,
    ) -> None:
        await add_live_model(
            session_factory,
            seeded,
            mistral.base_url,
            name="voxtral",
            upstream="voxtral-mini-latest",
        )
        await self._expect_unavailable(served, seeded, "voxtral")

    async def test_a_pystino_upstream_that_did_not_say_so_is_not_live(
        self,
        served: Served,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        mistral: FakeMistral,
    ) -> None:
        await add_live_model(
            session_factory, seeded, mistral.base_url, name="far", plugin="pystino", features=[]
        )
        await self._expect_unavailable(served, seeded, "far")

    async def test_the_listing_says_which_models_are_live(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
        mistral: FakeMistral,
        live: ModelDef,
    ) -> None:
        await add_live_model(
            session_factory,
            seeded,
            mistral.base_url,
            name="voxtral",
            upstream="voxtral-mini-latest",
        )
        await add_live_model(
            session_factory,
            seeded,
            mistral.base_url,
            name="whisper",
            plugin=None,
            features=["realtime_transcription"],
        )
        await add_live_model(
            session_factory,
            seeded,
            mistral.base_url,
            name="far-live",
            plugin="pystino",
            features=["realtime_transcription"],
        )
        listing = (
            await client.get("/v1/models?include=transcription", headers=seeded.auth)
        ).json()["data"]
        features = {card["id"]: card["supported_features"] for card in listing}
        assert "realtime_transcription" in features[LIVE_MODEL]
        assert "realtime_transcription" in features["far-live"]
        assert "realtime_transcription" not in features["voxtral"]
        assert "realtime_transcription" not in features["whisper"]


# --------------------------------------------------------------------------
# the contract's edges
# --------------------------------------------------------------------------


class TestSessionUpdate:
    def test_unknown_fields_are_errors_not_silence(self) -> None:
        with pytest.raises(UpdateRefused) as caught:
            parse_session_update({"bogus": 1}, Params(), "m")
        assert caught.value.code == "unknown_parameter"

    @pytest.mark.parametrize(
        ("session", "code"),
        [
            ({"turn_detection": {"type": "server_vad"}}, "unsupported_turn_detection"),
            (
                {"audio": {"input": {"format": {"type": "audio/pcm", "rate": 8000}}}},
                "unsupported_sample_rate",
            ),
            ({"input_audio_format": "g711_ulaw"}, "unsupported_audio_format"),
            ({"input_audio_transcription": {"model": "other"}}, "model_cannot_change"),
            ({"input_audio_transcription": {"prompt": "x"}}, "unsupported_parameter"),
            (
                {"audio": {"input": {"transcription": {"languages": ["en", "fr"]}}}},
                "unsupported_parameter",
            ),
            (
                {"audio": {"input": {"noise_reduction": {"type": "near_field"}}}},
                "unsupported_parameter",
            ),
            ({"type": "realtime"}, "invalid_session_type"),
        ],
    )
    def test_what_cannot_be_honoured_is_refused(self, session: dict[str, Any], code: str) -> None:
        with pytest.raises(UpdateRefused) as caught:
            parse_session_update(session, Params(), "m")
        assert caught.value.code == code

    def test_both_spellings_are_read(self) -> None:
        flat = parse_session_update(
            {
                "input_audio_format": "pcm16",
                "input_audio_transcription": {"model": "m", "language": "FR"},
            },
            Params(),
            "m",
        )
        nested = parse_session_update(
            {
                "audio": {
                    "input": {
                        "format": {"type": "audio/pcm", "rate": 24000},
                        "transcription": {"languages": ["fr"]},
                    }
                }
            },
            Params(),
            "m",
        )
        assert (flat.rate, flat.language) == (nested.rate, nested.language) == (24000, "fr")

    async def test_the_session_is_frozen_once_audio_has_started(
        self, served: Served, seeded: Seeded, live: ModelDef
    ) -> None:
        ws = await open_session(served, seeded)
        await ws.send(append(pcm(0.1)))
        await ws.send(json.dumps({"type": "session.update", "session": {"type": "transcription"}}))
        assert (await until(ws, "error"))["error"]["code"] == "session_frozen"
        await ws.close()

    async def test_bad_input_is_an_error_event_and_the_session_survives(
        self, served: Served, seeded: Seeded, live: ModelDef
    ) -> None:
        ws = await open_session(served, seeded)
        for message, code in [
            ("not json", "invalid_json"),
            (json.dumps([1]), "invalid_event"),
            (json.dumps({"type": "nope"}), "unknown_event"),
            (json.dumps({"type": "input_audio_buffer.append", "audio": "!!"}), "invalid_audio"),
            (
                json.dumps(
                    {
                        "type": "input_audio_buffer.append",
                        "audio": base64.b64encode(b"\x01").decode(),
                    }
                ),
                "invalid_audio",
            ),
        ]:
            await ws.send(message)
            assert (await next_event(ws))["error"]["code"] == code
        await ws.send(b"\x00\x01")
        assert (await next_event(ws))["error"]["code"] == "unsupported_frame"
        await ws.close()


# --------------------------------------------------------------------------
# the limits
# --------------------------------------------------------------------------


class TestLimits:
    async def test_an_idle_session_is_closed_and_settled_for_the_audio_received(
        self,
        monkeypatch: pytest.MonkeyPatch,
        served: Served,
        seeded: Seeded,
        live: ModelDef,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        monkeypatch.setattr(session_module, "IDLE_TIMEOUT_SECONDS", 0.4)
        ws = await open_session(served, seeded)
        await ws.send(append(pcm(0.5)))
        error = await until(ws, "error")
        assert error["error"]["code"] == "idle_timeout"
        # What was buffered is committed and transcribed before the close.
        done = await until(ws, "conversation.item.input_audio_transcription.completed")
        assert done["transcript"] == "w1"
        assert await closed(ws) == 1000
        record = await one_row(session_factory, status=UsageStatus.COMPLETED)
        assert record.audio_seconds == Decimal("0.500")
        assert record.error_code == "idle_timeout"

    async def test_a_session_has_a_maximum_length(
        self,
        monkeypatch: pytest.MonkeyPatch,
        served: Served,
        seeded: Seeded,
        live: ModelDef,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        monkeypatch.setattr(session_module, "MAX_SESSION_SECONDS", 0.5)
        ws = await open_session(served, seeded)
        error = await until(ws, "error")
        assert error["error"]["code"] == "session_max_duration"
        assert await closed(ws) == 1000
        record = await one_row(session_factory, status=UsageStatus.COMPLETED)
        assert record.error_code == "session_max_duration"

    async def test_audio_faster_than_twice_real_time_is_refused(
        self,
        served: Served,
        seeded: Seeded,
        live: ModelDef,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        ws = await open_session(served, seeded)
        # A 10 s burst is allowed; 12 s in the first instants is more than 2x.
        await ws.send(append(pcm(6)))
        await ws.send(append(pcm(6)))
        error = await until(ws, "error")
        assert error["error"]["code"] == "audio_rate_exceeded"
        assert await closed(ws) == 1008
        record = await one_row(session_factory)
        assert record.audio_seconds == Decimal("6.000")  # the refused chunk is not billed

    async def test_a_message_over_a_megabyte_is_refused(
        self, served: Served, seeded: Seeded, live: ModelDef
    ) -> None:
        ws = await connect(served.url(), additional_headers=seeded.auth, max_size=None)
        await next_event(ws)
        await ws.send(json.dumps({"type": "x", "pad": "a" * (1024 * 1024 + 10)}))
        assert (await until(ws, "error"))["error"]["code"] == "message_too_large"
        assert await closed(ws) == 1009

    async def test_a_user_may_hold_only_so_many_sessions(
        self,
        monkeypatch: pytest.MonkeyPatch,
        served: Served,
        seeded: Seeded,
        live: ModelDef,
    ) -> None:
        monkeypatch.setattr(session_module, "MAX_SESSIONS_PER_USER", 1)
        first = await open_session(served, seeded)
        status, body = await refused(served, seeded)
        assert (status, body["error"]["code"]) == (429, "too_many_sessions")
        await first.close()
        for _ in range(50):  # the slot is released once the first is settled
            try:
                second = await open_session(served, seeded)
                break
            except InvalidStatus:
                await asyncio.sleep(0.05)
        else:
            raise AssertionError("the slot was never released")
        await second.close()

    async def test_a_cost_cap_that_runs_out_mid_session_ends_it_gracefully(
        self,
        monkeypatch: pytest.MonkeyPatch,
        served: Served,
        seeded: Seeded,
        live: ModelDef,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        # Slices of 4 s (0.04 at 0.60/min); the cap holds one and a half.
        for module in (meter_module, realtime_router):
            monkeypatch.setattr(module, "RESERVE_SLICE_SECONDS", 4)
        monkeypatch.setattr(meter_module, "TOP_UP_BELOW_SECONDS", 1)
        monkeypatch.setattr(session_module, "RATE_BURST_SECONDS", 1000)
        async with session_factory() as db:
            db.add(
                LimitRule(
                    name="six cents",
                    scope=LimitScope.GROUP,
                    scope_id=seeded.group.id,
                    metric=LimitMetric.COST,
                    window_seconds=3600,
                    limit_value=Decimal("0.06"),
                )
            )
            await db.commit()
        ws = await open_session(served, seeded)
        await ws.send(append(pcm(2)))  # 2 s: inside the first slice, with margin
        await ws.send(append(pcm(2)))  # 4 s: the margin is gone, a top-up is needed, refused
        error = await until(ws, "error")
        assert error["error"]["code"] == "quota_exceeded"
        done = await until(ws, "conversation.item.input_audio_transcription.completed")
        assert done["transcript"] == "w1"
        assert await closed(ws) == 1000
        record = await one_row(session_factory, status=UsageStatus.COMPLETED)
        assert record.audio_seconds == Decimal("2.000")
        assert record.error_code == "quota_exceeded"

    async def test_a_top_up_that_fits_lets_the_session_go_on(
        self,
        monkeypatch: pytest.MonkeyPatch,
        served: Served,
        seeded: Seeded,
        live: ModelDef,
        session_factory: async_sessionmaker[AsyncSession],
        app: FastAPI,
    ) -> None:
        for module in (meter_module, realtime_router):
            monkeypatch.setattr(module, "RESERVE_SLICE_SECONDS", 4)
        monkeypatch.setattr(meter_module, "TOP_UP_BELOW_SECONDS", 1)
        monkeypatch.setattr(session_module, "RATE_BURST_SECONDS", 1000)
        ws = await open_session(served, seeded)
        for _ in range(3):
            await ws.send(append(pcm(2)))
        await ws.send(COMMIT)
        done = await until(ws, "conversation.item.input_audio_transcription.completed")
        assert done["transcript"] == "w1 w2 w3"
        await ws.close()
        record = await one_row(session_factory, status=UsageStatus.COMPLETED)
        assert record.audio_seconds == Decimal("6.000")
        assert record.error_code is None
        assert record.cost == Decimal("0.06")


class _SlowAdapter:
    """An upstream that takes audio slowly: back-pressure must reach the reader."""

    taken = 0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._queue: asyncio.Queue[None] = asyncio.Queue()

    async def audio(self, pcm_bytes: bytes) -> None:
        await asyncio.sleep(3600)

    async def commit(self) -> None: ...
    async def clear(self) -> None: ...
    async def end(self) -> None:
        return None

    async def aclose(self) -> None:
        self._queue.put_nowait(None)

    async def events(self) -> AsyncIterator[Any]:
        await self._queue.get()
        return
        yield  # pragma: no cover


class TestBackPressure:
    async def test_a_stalled_upstream_warns_then_closes_instead_of_buffering(
        self,
        monkeypatch: pytest.MonkeyPatch,
        served: Served,
        seeded: Seeded,
        live: ModelDef,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        monkeypatch.setitem(ADAPTERS, "mistral", _SlowAdapter)  # type: ignore[arg-type]
        monkeypatch.setattr(session_module, "MAX_BUFFER_SECONDS", 1.0)
        monkeypatch.setattr(session_module, "LAG_WARNING_SECONDS", 0.3)
        monkeypatch.setattr(session_module, "LAG_CLOSE_SECONDS", 1.0)
        monkeypatch.setattr(session_module, "RATE_BURST_SECONDS", 1000)
        ws = await open_session(served, seeded)
        # 1 s of buffer. The first chunk is taken (it sits in the stuck adapter and
        # still counts as buffered); the second does not fit and waits.
        for _ in range(4):
            await ws.send(append(pcm(0.6)))
        warning = await until(ws, "error")
        assert warning["error"]["code"] == "transcription_lagging"
        fatal = await until(ws, "error")
        assert fatal["error"]["code"] == "transcription_lagging"
        assert await closed(ws) == 1013
        record = await one_row(session_factory)
        # Only what was accepted into the buffer is billed.
        assert record.audio_seconds == Decimal("0.600")


# --------------------------------------------------------------------------
# a Pystino in front of a Pystino (ADR 0145)
# --------------------------------------------------------------------------


@pytest_asyncio.fixture
async def upstream_gateway(
    settings: Settings, tmp_path: Path, mistral: FakeMistral
) -> AsyncIterator[tuple[Served, str, async_sessionmaker[AsyncSession]]]:
    """A second, complete gateway: its own database, user, key, and a Mistral-backed live model."""
    other = settings.model_copy(
        update={"database_url": f"sqlite+aiosqlite:///{tmp_path / 'upstream.db'}"}
    )
    application = create_app(other)
    engine = create_engine(other)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
    finally:
        await engine.dispose()
    await init_app_state(
        application, other, upstream_http=httpx.AsyncClient(), control_http=httpx.AsyncClient()
    )
    factory: async_sessionmaker[AsyncSession] = application.state.session_factory
    box = SecretBox(["test-encryption-key-not-for-production"])
    async with factory() as db:
        group = Group(name="upstream-group", api_keys_allowed=True)
        db.add(group)
        await db.flush()
        user = User(
            issuer="https://idp.test",
            subject="up-1",
            email="up@example.org",
            display_name="Up",
            default_billing_group_id=group.id,
        )
        db.add(user)
        await db.flush()
        db.add(Membership(user_id=user.id, group_id=group.id, source=MembershipSource.OIDC))
        provider = Provider(
            name="mistral",
            base_url=mistral.base_url,
            api_key_encrypted=box.encrypt(MISTRAL_KEY),
            api_key_hint=hint_for(MISTRAL_KEY),
            plugin="mistral",
        )
        db.add(provider)
        await db.flush()
        model = ModelDef(
            name="remote-live",
            upstream_model=LIVE_MODEL,
            provider_id=provider.id,
            kind=ModelKind.TRANSCRIPTION,
        )
        db.add(model)
        await db.flush()
        # The upstream's own price: 1.20 per minute.
        db.add(
            ModelPrice(
                model_id=model.id,
                input_per_mtok=Decimal(0),
                output_per_mtok=Decimal(0),
                per_minute=Decimal("1.20"),
                currency="EUR",
            )
        )
        db.add(GroupModelAccess(group_id=group.id, model_id=model.id))
        generated = generate_api_key()
        db.add(
            ApiKey(
                user_id=user.id,
                prefix=generated.prefix,
                key_hash=generated.key_hash,
                name="k",
                billing_group_id=group.id,
            )
        )
        await db.commit()
    served = Served(application)
    await served.start()
    try:
        yield served, generated.secret, factory
    finally:
        await served.stop()
        await shutdown_app_state(application)


class TestPystinoPassThrough:
    async def test_the_session_passes_through_and_the_upstreams_cost_is_billed(
        self,
        served: Served,
        seeded: Seeded,
        mistral: FakeMistral,
        upstream_gateway: tuple[Served, str, async_sessionmaker[AsyncSession]],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        up, up_key, up_factory = upstream_gateway
        # Our own price (0.10 per minute) must not be what is billed.
        await add_live_model(
            session_factory,
            seeded,
            f"http://127.0.0.1:{up.port}/v1",
            name="far-live",
            upstream="remote-live",
            plugin="pystino",
            key=up_key,
            per_minute="0.10",
            features=["realtime_transcription"],
            billing_mode=BillingMode.PROVIDER_REPORTED,
        )
        ws = await open_session(served, seeded, model="far-live")
        await ws.send(append(pcm(0.5)))
        await ws.send(append(pcm(0.5)))
        assert (await until(ws, "conversation.item.input_audio_transcription.delta"))[
            "delta"
        ] == "w1 "
        await ws.send(COMMIT)
        done = await until(ws, "conversation.item.input_audio_transcription.completed")
        assert done["transcript"] == "w1 w2"
        await ws.close()

        mine = await one_row(session_factory, status=UsageStatus.COMPLETED)
        theirs = await one_row(up_factory, status=UsageStatus.COMPLETED)
        # Both ledgers hold the same measured audio, one row each.
        assert mine.audio_seconds == theirs.audio_seconds == Decimal("1.000")
        assert theirs.api_surface is ApiSurface.TRANSCRIPTION_REALTIME
        # The upstream charged 1 s at 1.20 per minute; that is what this gateway bills.
        assert theirs.cost == Decimal("0.02")
        assert mine.cost == Decimal("0.02")
        assert mine.cost_source is not None and mine.cost_source.value == "provider_reported"
        # And the real Mistral behind the upstream got the audio, translated.
        assert len(mistral.connections[0].of("input_audio.append")) == 2

    async def test_a_client_that_vanishes_still_gets_the_upstreams_cost(
        self,
        served: Served,
        seeded: Seeded,
        upstream_gateway: tuple[Served, str, async_sessionmaker[AsyncSession]],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        up, up_key, up_factory = upstream_gateway
        await add_live_model(
            session_factory,
            seeded,
            f"http://127.0.0.1:{up.port}/v1",
            name="far-live",
            upstream="remote-live",
            plugin="pystino",
            key=up_key,
            per_minute="0.10",
            features=["realtime_transcription"],
            billing_mode=BillingMode.PROVIDER_REPORTED,
        )
        ws = await open_session(served, seeded, model="far-live")
        await ws.send(append(pcm(1.0)))
        await until(ws, "conversation.item.input_audio_transcription.delta")
        ws.transport.abort()
        mine = await one_row(session_factory, status=UsageStatus.CLIENT_DISCONNECTED)
        theirs = await one_row(up_factory)
        assert mine.audio_seconds == Decimal("1.000")
        assert theirs.cost == Decimal("0.02")
        assert mine.cost == Decimal("0.02")

    async def test_the_upstreams_refusal_reaches_the_caller_in_its_words(
        self,
        served: Served,
        seeded: Seeded,
        upstream_gateway: tuple[Served, str, async_sessionmaker[AsyncSession]],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        up, _, _ = upstream_gateway
        await add_live_model(
            session_factory,
            seeded,
            f"http://127.0.0.1:{up.port}/v1",
            name="far-live",
            upstream="remote-live",
            plugin="pystino",
            key="gwk_not-a-key-there",
            features=["realtime_transcription"],
        )
        ws = await open_session(served, seeded, model="far-live")
        await ws.send(append(pcm(0.5)))
        error = await until(ws, "error")
        assert error["error"]["code"] == "upstream_auth"
        assert await closed(ws) == 1011


@pytest.mark.skipif(
    not os.environ.get("MISTRAL_API_KEY"), reason="live check: needs MISTRAL_API_KEY"
)
class TestRealMistral:
    """Only with a real key (never in CI): checks the fake's reading of the docs."""

    async def test_one_second_of_silence_round_trips(
        self,
        served: Served,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        await add_live_model(
            session_factory,
            seeded,
            "https://api.mistral.ai/v1",
            key=os.environ["MISTRAL_API_KEY"],
        )
        ws = await open_session(served, seeded)
        await ws.send(
            json.dumps({"type": "session.update", "session": {"input_audio_format": "pcm16"}})
        )
        await until(ws, "session.updated")
        await ws.send(append(b"\x00\x00" * 24000))
        await ws.send(COMMIT)
        done = await until(ws, "conversation.item.input_audio_transcription.completed", 30)
        assert isinstance(done["transcript"], str)
        await ws.close()
