"""Live transcription through a vLLM or an OpenAI upstream (ADR 0146).

The upstreams are in-process fakes built from what each documents. vLLM's is
built from its source (``vllm/entrypoints/speech_to_text/realtime``, v0.35.0)
and checked against a real server run on 2026-12-18: ``session.update`` with the
model at the top level, a first non-final ``input_audio_buffer.commit`` that
starts generation, 16 kHz PCM, a final commit, then ``transcription.delta`` and
``transcription.done``. OpenAI's is the Realtime transcription session of its
guide (``?intent=transcription``, ``session.update`` of ``type: transcription``,
``conversation.item.input_audio_transcription.*``). Neither is a real endpoint
here: no OpenAI key was available, and the vLLM run is in the PR description.
"""

from __future__ import annotations

import array
import asyncio
import base64
import http
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import httpx
import pytest_asyncio
from conftest import Seeded
from gateway.models import ModelDef, UsageStatus
from gateway.realtime.vllm import Resampler24to16
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_realtime_transcription import (
    COMMIT,
    Served,
    add_live_model,
    append,
    next_event,
    one_row,
    open_session,
    pcm,
    refused,
    served,  # noqa: F401  (fixture)
    until,
)
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

KEY = "upstream-secret-key"
DONE = "conversation.item.input_audio_transcription.completed"
DELTA = "conversation.item.input_audio_transcription.delta"


@dataclass
class Seen:
    path: str
    authorization: str | None
    events: list[dict[str, Any]] = field(default_factory=list)

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [event for event in self.events if event["type"] == kind]


class _Fake:
    def __init__(self) -> None:
        self.connections: list[Seen] = []
        self.mode = "ok"
        self.port = 0
        self._server: Any = None

    async def _gate(self, connection: ServerConnection, request: Any) -> Any:
        if request.headers.get("Authorization") != f"Bearer {KEY}":
            return connection.respond(http.HTTPStatus.UNAUTHORIZED, "bad key\n")
        return None

    async def start(self) -> None:
        self._server = await serve(self._handle, "127.0.0.1", 0, process_request=self._gate)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self._server.close()
        await self._server.wait_closed()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    async def _handle(self, ws: ServerConnection) -> None:
        raise NotImplementedError


class FakeVllm(_Fake):
    """vLLM's ``/v1/realtime``: one continuous stream per connection."""

    async def _handle(self, ws: ServerConnection) -> None:
        seen = Seen(ws.request.path, ws.request.headers.get("Authorization"))
        self.connections.append(seen)
        await ws.send(json.dumps({"type": "session.created", "id": "sess-1", "created": 1}))
        started = False
        words: list[str] = []
        try:
            async for raw in ws:
                message = json.loads(raw)
                seen.events.append(message)
                kind = message["type"]
                if kind == "session.update":
                    # vLLM refuses a session.update without a model, and an unknown one.
                    if message.get("model") != "voxtral-mini-4b-realtime":
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "error",
                                    "error": "The model does not exist.",
                                    "code": "model_not_found",
                                }
                            )
                        )
                elif kind == "input_audio_buffer.append":
                    if self.mode == "error":
                        await ws.send(
                            json.dumps(
                                {"type": "error", "error": "bad audio", "code": "invalid_audio"}
                            )
                        )
                        await ws.close()
                        return
                    if started:
                        word = f"w{len(words) + 1}"
                        words.append(word)
                        await ws.send(
                            json.dumps({"type": "transcription.delta", "delta": word + " "})
                        )
                elif kind == "input_audio_buffer.commit":
                    if message.get("final"):
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "transcription.done",
                                    "text": " ".join(words),
                                    "usage": {"prompt_tokens": 9, "completion_tokens": 2},
                                }
                            )
                        )
                        await ws.close()
                        return
                    started = True
        except ConnectionClosed:
            pass


class FakeOpenAI(_Fake):
    """OpenAI's Realtime transcription session, as its guide documents it."""

    async def _handle(self, ws: ServerConnection) -> None:
        seen = Seen(ws.request.path, ws.request.headers.get("Authorization"))
        self.connections.append(seen)
        await ws.send(json.dumps({"type": "session.created", "session": {}}))
        words: list[str] = []
        try:
            async for raw in ws:
                message = json.loads(raw)
                seen.events.append(message)
                kind = message["type"]
                if kind == "input_audio_buffer.append":
                    word = f"w{len(words) + 1}"
                    words.append(word)
                    await ws.send(json.dumps({"type": DELTA, "item_id": "x", "delta": word + " "}))
                elif kind == "input_audio_buffer.commit":
                    await ws.send(
                        json.dumps({"type": "input_audio_buffer.committed", "item_id": "x"})
                    )
                    await ws.send(
                        json.dumps(
                            {"type": DONE, "item_id": "x", "transcript": " ".join(words).strip()}
                        )
                    )
                    words.clear()
        except ConnectionClosed:
            pass


@pytest_asyncio.fixture
async def vllm() -> AsyncIterator[FakeVllm]:
    fake = FakeVllm()
    await fake.start()
    try:
        yield fake
    finally:
        await fake.stop()


@pytest_asyncio.fixture
async def openai() -> AsyncIterator[FakeOpenAI]:
    fake = FakeOpenAI()
    await fake.start()
    try:
        yield fake
    finally:
        await fake.stop()


VLLM_MODEL = "voxtral-mini-4b-realtime"


async def add_vllm(
    factory: async_sessionmaker[AsyncSession],
    seeded: Seeded,
    fake: _Fake,
    *,
    name: str = VLLM_MODEL,
    plugin: str | None = "vllm",
    features: list[str] | None = None,
    per_minute: str | None = None,
) -> ModelDef:
    return await add_live_model(
        factory,
        seeded,
        fake.base_url,
        name=name,
        upstream=VLLM_MODEL,
        plugin=plugin,
        key=KEY,
        # A self-hosted server needs no price; a nominal one is set where a test bills.
        per_minute=per_minute,
        features=["realtime_transcription"] if features is None else features,
    )


# --------------------------------------------------------------------------
# vLLM
# --------------------------------------------------------------------------


class TestVllm:
    async def test_a_turn_is_translated_and_the_audio_arrives_at_sixteen_kilohertz(
        self,
        served: Served,  # noqa: F811
        seeded: Seeded,
        vllm: FakeVllm,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        await add_vllm(session_factory, seeded, vllm, per_minute="0.60")
        ws = await open_session(served, seeded, model=VLLM_MODEL)
        await ws.send(append(pcm(0.5)))
        await ws.send(append(pcm(0.5)))
        first = await until(ws, DELTA)
        second = await until(ws, DELTA)
        assert (first["delta"], second["delta"]) == ("w1 ", "w2 ")
        await ws.send(COMMIT)
        committed = await until(ws, "input_audio_buffer.committed")
        done = await until(ws, DONE)
        assert done["item_id"] == first["item_id"] == committed["item_id"]
        assert done["transcript"] == "w1 w2"
        await ws.close()

        (conn,) = vllm.connections
        # No query: the model is in session.update, as vLLM wants.
        assert conn.path == "/v1/realtime"
        assert conn.authorization == f"Bearer {KEY}"
        kinds = [event["type"] for event in conn.events]
        assert kinds[:2] == ["session.update", "input_audio_buffer.commit"]
        assert conn.events[0] == {"type": "session.update", "model": VLLM_MODEL}
        assert "final" not in conn.events[1]
        assert kinds[2:4] == ["input_audio_buffer.append"] * 2
        assert conn.events[-1] == {"type": "input_audio_buffer.commit", "final": True}
        # 0.5 s of 24 kHz in, 0.5 s of 16 kHz out: 2/3 of the samples.
        sent = base64.b64decode(conn.of("input_audio_buffer.append")[0]["audio"])
        assert len(sent) == 2 * 8000

        record = await one_row(session_factory, status=UsageStatus.COMPLETED)
        # Billed on the audio received (1 s at 0.60 per minute), not vLLM's tokens.
        assert record.audio_seconds == Decimal("1.000")
        assert record.cost == Decimal("0.01")

    async def test_a_sixteen_kilohertz_session_is_sent_as_it_is(
        self,
        served: Served,  # noqa: F811
        seeded: Seeded,
        vllm: FakeVllm,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        await add_vllm(session_factory, seeded, vllm)
        ws = await open_session(served, seeded, model=VLLM_MODEL)
        await ws.send(
            json.dumps(
                {
                    "type": "session.update",
                    "session": {
                        "type": "transcription",
                        "audio": {"input": {"format": {"type": "audio/pcm", "rate": 16000}}},
                    },
                }
            )
        )
        await next_event(ws)
        data = pcm(0.25, 16000)
        await ws.send(append(data))
        await ws.send(COMMIT)
        await until(ws, DONE)
        (conn,) = vllm.connections
        assert base64.b64decode(conn.of("input_audio_buffer.append")[0]["audio"]) == data
        await ws.close()

    async def test_each_turn_is_its_own_connection(
        self,
        served: Served,  # noqa: F811
        seeded: Seeded,
        vllm: FakeVllm,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        await add_vllm(session_factory, seeded, vllm)
        ws = await open_session(served, seeded, model=VLLM_MODEL)
        for _ in range(2):
            await ws.send(append(pcm(0.2)))
            await ws.send(COMMIT)
            assert (await until(ws, DONE))["transcript"] == "w1"
        assert len(vllm.connections) == 2
        await ws.close()

    async def test_vllms_error_fails_the_turn_in_its_words(
        self,
        served: Served,  # noqa: F811
        seeded: Seeded,
        vllm: FakeVllm,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        await add_vllm(session_factory, seeded, vllm)
        vllm.mode = "error"
        ws = await open_session(served, seeded, model=VLLM_MODEL)
        await ws.send(append(pcm(0.2)))
        await ws.send(COMMIT)
        failed = await until(ws, "conversation.item.input_audio_transcription.failed")
        assert failed["error"]["message"] == "bad audio"
        assert failed["error"]["code"] == "invalid_audio"
        await ws.close()

    async def test_a_wrong_key_is_an_upstream_auth_error(
        self,
        served: Served,  # noqa: F811
        seeded: Seeded,
        vllm: FakeVllm,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        await add_live_model(
            session_factory,
            seeded,
            vllm.base_url,
            name=VLLM_MODEL,
            upstream=VLLM_MODEL,
            plugin="vllm",
            key="wrong",
            per_minute=None,
            features=["realtime_transcription"],
        )
        ws = await open_session(served, seeded, model=VLLM_MODEL)
        await ws.send(append(pcm(0.2)))
        error = await until(ws, "error")
        assert error["error"]["code"] == "upstream_auth"
        assert await asyncio.wait_for(ws.wait_closed(), 5) is None


class TestHowAModelOptsIn:
    """No global setting: the model's own feature, on a provider type that can use it."""

    async def test_a_vllm_model_without_the_feature_is_not_live(
        self,
        served: Served,  # noqa: F811
        seeded: Seeded,
        vllm: FakeVllm,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        await add_vllm(session_factory, seeded, vllm, features=[])
        status, body = await refused(served, seeded, model=VLLM_MODEL)
        assert (status, body["error"]["code"]) == (409, "realtime_transcription_unavailable")
        assert vllm.connections == []

    async def test_the_feature_on_a_generic_openai_compatible_provider_is_not_believed(
        self,
        served: Served,  # noqa: F811
        seeded: Seeded,
        vllm: FakeVllm,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        # Which dialect a generic endpoint speaks is unknowable; the vLLM type says it.
        await add_vllm(session_factory, seeded, vllm, plugin=None)
        status, body = await refused(served, seeded, model=VLLM_MODEL)
        assert (status, body["error"]["code"]) == (409, "realtime_transcription_unavailable")

    async def test_the_listing_shows_the_flag_only_where_it_is_true(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        vllm: FakeVllm,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        await add_vllm(session_factory, seeded, vllm)
        await add_vllm(session_factory, seeded, vllm, name="whisper-vllm", features=[])
        await add_vllm(session_factory, seeded, vllm, name="whisper-generic", plugin=None)
        listing = (
            await client.get("/v1/models?include=transcription", headers=seeded.auth)
        ).json()["data"]
        features = {card["id"]: card["supported_features"] for card in listing}
        assert "realtime_transcription" in features[VLLM_MODEL]
        assert "realtime_transcription" not in features["whisper-vllm"]
        assert "realtime_transcription" not in features["whisper-generic"]


class TestResampler:
    @staticmethod
    def _ramp(n: int) -> bytes:
        return array.array("h", [(i * 7) % 3000 - 1500 for i in range(n)]).tobytes()

    def test_two_thirds_of_the_samples_come_out(self) -> None:
        out = Resampler24to16().feed(self._ramp(2400))
        assert len(out) == 2 * 1600

    def test_chunk_boundaries_do_not_change_the_result(self) -> None:
        data = self._ramp(2400)
        whole = Resampler24to16().feed(data)
        chunked = Resampler24to16()
        pieces = b"".join(
            chunked.feed(data[i : i + size])
            for i, size in zip(range(0, len(data), 1000), [1000] * 100, strict=False)
        )
        assert pieces == whole

    def test_the_samples_are_taken_and_averaged_as_documented(self) -> None:
        samples = array.array("h", [10, 20, 40, 100, 200, 400])
        out = array.array("h")
        out.frombytes(Resampler24to16().feed(samples.tobytes()))
        assert list(out) == [10, 30, 100, 300]


# --------------------------------------------------------------------------
# OpenAI
# --------------------------------------------------------------------------


class TestOpenAI:
    async def test_the_session_passes_through_in_openais_shape(
        self,
        served: Served,  # noqa: F811
        seeded: Seeded,
        openai: FakeOpenAI,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        await add_live_model(
            session_factory,
            seeded,
            openai.base_url,
            name="live",
            upstream="gpt-live-transcribe",
            plugin="openai",
            key=KEY,
            per_minute="0.60",
            features=["realtime_transcription"],
        )
        ws = await open_session(served, seeded, model="live")
        await ws.send(append(pcm(0.5)))
        assert (await until(ws, DELTA))["delta"] == "w1 "
        await ws.send(COMMIT)
        assert (await until(ws, DONE))["transcript"] == "w1"
        await ws.close()

        (conn,) = openai.connections
        # OpenAI names no model in the URL, and gets no Pystino extensions.
        assert conn.path == "/v1/realtime?intent=transcription"
        assert conn.authorization == f"Bearer {KEY}"
        update = conn.of("session.update")[0]["session"]
        assert update["type"] == "transcription"
        assert update["audio"]["input"]["transcription"] == {"model": "gpt-live-transcribe"}
        assert update["audio"]["input"]["format"] == {"type": "audio/pcm", "rate": 24000}
        assert update["audio"]["input"]["turn_detection"] is None
        assert conn.of("pystino.session.end") == []
        assert (await one_row(session_factory, status=UsageStatus.COMPLETED)).audio_seconds == (
            Decimal("0.500")
        )

    async def test_an_openai_model_without_the_feature_is_not_live(
        self,
        served: Served,  # noqa: F811
        seeded: Seeded,
        openai: FakeOpenAI,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        await add_live_model(
            session_factory,
            seeded,
            openai.base_url,
            name="whisper-1",
            plugin="openai",
            key=KEY,
            per_minute="0.60",
        )
        status, body = await refused(served, seeded, model="whisper-1")
        assert (status, body["error"]["code"]) == (409, "realtime_transcription_unavailable")
