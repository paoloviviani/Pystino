"""vLLM's ``/v1/realtime``, as an OpenAI-contract session (ADR 0146).

vLLM serves live transcription for models with a streaming architecture (Voxtral
Mini 4B Realtime) on ``WebSocket /v1/realtime``. Despite the path it is **not**
OpenAI's Realtime protocol but a small dialect of its own, read from vLLM's
source (``vllm/entrypoints/speech_to_text/realtime``, v0.35.0) and run against a
real server:

======================  ==========================================  ================
public (OpenAI)         vLLM                                        note
======================  ==========================================  ================
(open)                  ``session.update`` ``{model}``              model at top level
(first audio)           ``input_audio_buffer.commit``               starts generation
append (base64 PCM16)   ``input_audio_buffer.append`` ``{audio}``   **16 kHz**, resampled
commit                  ``input_audio_buffer.commit`` ``{final}``   ends the audio
delta                   ``transcription.delta`` ``{delta}``         append-only
completed               ``transcription.done`` ``{text, usage}``    full text
failed / error          ``error`` ``{error: str, code}``            the turn fails
======================  ==========================================  ================

**A turn is a connection**, as for Mistral: vLLM transcribes one continuous
audio stream per connection and cannot be told "this utterance is over, start
another" on the same one. The first append of a turn opens a connection, a
commit sends ``final``, and the next append opens another once the previous
turn's ``done`` arrived (which keeps events in the order the core attributes
them).

**Sample rate.** vLLM takes 16 kHz PCM16 only. A 16 kHz session passes through;
a 24 kHz one (OpenAI's default) is resampled here, 3 samples to 2, with a
two-tap average on the in-between sample (a mild low-pass, enough for speech).
The odd samples of a chunk are carried to the next, so chunk sizes do not matter.

**Metering.** vLLM's ``usage`` on ``done`` counts tokens, not audio, and is not
read: the session is billed on the audio received (ADR 0146), at a price per
minute or zero on a self-hosted server.
"""

from __future__ import annotations

import array
import asyncio
import base64
import contextlib
import logging
import sys
from collections.abc import AsyncIterator
from typing import Any

import orjson
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

from gateway.realtime.upstream import (
    Completed,
    Delta,
    Event,
    Failed,
    UpstreamFailure,
    Usage,
)
from gateway.upstream import OpenAICompatibleUpstream

logger = logging.getLogger(__name__)

PATH = "/realtime"
UPSTREAM_RATE = 16000
OPEN_TIMEOUT_SECONDS = 10.0
DONE_TIMEOUT_SECONDS = 60.0


class Resampler24to16:
    """PCM16 mono 24 kHz in, 16 kHz out, a chunk at a time."""

    def __init__(self) -> None:
        self._rest = array.array("h")

    def feed(self, pcm: bytes) -> bytes:
        samples = array.array("h", self._rest)
        # An odd trailing byte cannot be a sample; the core only sends whole ones.
        samples.frombytes(pcm[: len(pcm) - len(pcm) % 2])
        if sys.byteorder == "big":  # PCM16 on the wire is little-endian
            samples.byteswap()
        whole = len(samples) - len(samples) % 3
        self._rest = samples[whole:]
        out = array.array("h")
        for i in range(0, whole, 3):
            out.append(samples[i])
            out.append((samples[i + 1] + samples[i + 2]) // 2)
        if sys.byteorder == "big":
            out.byteswap()
        return out.tobytes()


class VllmLive:
    def __init__(
        self,
        upstream: OpenAICompatibleUpstream,
        *,
        upstream_model: str,
        rate: int,
        language: str | None,
        keywords: list[str],
        request_id: str | None = None,
    ) -> None:
        # ``language`` and ``keywords`` have no counterpart: vLLM's Voxtral
        # detects the language, and takes no context bias on this route.
        self._upstream = upstream
        self._model = upstream_model
        self._resample = Resampler24to16() if rate == 24000 else None
        self._request_id = request_id
        self._events: asyncio.Queue[Event | UpstreamFailure | None] = asyncio.Queue()
        self._conn: ClientConnection | None = None
        self._reader: asyncio.Task[None] | None = None
        #: Set while a committed turn is waiting for its ``done``.
        self._finishing: asyncio.Event | None = None
        self._closed = False

    # -- the core's side -----------------------------------------------------

    async def audio(self, pcm: bytes) -> None:
        if self._finishing is not None:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(DONE_TIMEOUT_SECONDS):
                    await self._finishing.wait()
        if self._conn is None:
            await self._open()
        assert self._conn is not None
        data = self._resample.feed(pcm) if self._resample is not None else pcm
        if data:
            await self._send(
                {"type": "input_audio_buffer.append", "audio": base64.b64encode(data).decode()}
            )

    async def commit(self) -> None:
        if self._conn is None:
            return
        self._finishing = asyncio.Event()
        await self._send({"type": "input_audio_buffer.commit", "final": True})

    async def clear(self) -> None:
        await self._drop_connection()

    async def end(self) -> Usage | None:
        await self.aclose()
        return None

    async def aclose(self) -> None:
        self._closed = True
        await self._drop_connection()
        self._events.put_nowait(None)

    async def events(self) -> AsyncIterator[Event]:
        while True:
            item = await self._events.get()
            if item is None:
                return
            if isinstance(item, UpstreamFailure):
                raise item
            yield item

    # -- the upstream's side -------------------------------------------------

    async def _open(self) -> None:
        url, headers = self._upstream.websocket_target(PATH, {}, request_id=self._request_id)
        # No query: the model goes in session.update.
        url = url.removesuffix("?")
        if self._resample is not None:
            self._resample = Resampler24to16()  # a new turn starts on a clean carry
        try:
            self._conn = await connect(
                url,
                additional_headers=headers,
                open_timeout=OPEN_TIMEOUT_SECONDS,
                max_size=4 * 1024 * 1024,
            )
        except InvalidStatus as exc:
            status = exc.response.status_code
            code = "upstream_auth" if status in (401, 403) else "upstream_refused"
            raise UpstreamFailure(
                code, f"the upstream refused the live transcription session (HTTP {status})."
            ) from exc
        except (OSError, TimeoutError, WebSocketException) as exc:
            raise UpstreamFailure(
                "upstream_unreachable", "the upstream could not be reached."
            ) from exc
        self._reader = asyncio.create_task(self._read(self._conn))
        await self._send({"type": "session.update", "model": self._model})
        # vLLM starts generating on the first commit and then consumes the
        # audio as it arrives; the final commit ends it.
        await self._send({"type": "input_audio_buffer.commit"})

    async def _send(self, message: dict[str, Any]) -> None:
        assert self._conn is not None
        try:
            await self._conn.send(orjson.dumps(message).decode())
        except ConnectionClosed as exc:
            raise UpstreamFailure(
                "upstream_closed", "the upstream closed the live transcription session."
            ) from exc

    async def _drop_connection(self) -> None:
        conn, reader = self._conn, self._reader
        self._conn = self._reader = None
        if self._finishing is not None:
            self._finishing.set()
            self._finishing = None
        if reader is not None and reader is not asyncio.current_task():
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
        if conn is not None:
            with contextlib.suppress(Exception):
                await conn.close()

    async def _read(self, conn: ClientConnection) -> None:
        finished = False
        try:
            async for raw in conn:
                try:
                    message = orjson.loads(raw)
                except orjson.JSONDecodeError:
                    continue
                kind = message.get("type") if isinstance(message, dict) else None
                if kind == "transcription.delta":
                    text = message.get("delta")
                    if isinstance(text, str) and text:
                        self._events.put_nowait(Delta(text))
                elif kind == "transcription.done":
                    text = message.get("text")
                    self._events.put_nowait(Completed(text if isinstance(text, str) else ""))
                    finished = True
                    break
                elif kind == "error":
                    # vLLM's error is a string, with the code beside it.
                    detail = message.get("error")
                    self._events.put_nowait(
                        Failed(
                            str(detail.get("message") if isinstance(detail, dict) else detail)
                            or "the upstream reported an error.",
                            str(message["code"]) if message.get("code") is not None else None,
                        )
                    )
                    finished = True
                    break
                # session.created: nothing in the OpenAI contract to map it to.
        except ConnectionClosed:
            pass
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("vllm live reader failed")
        finally:
            if not finished and not self._closed and self._conn is conn:
                # Dropped mid-turn: the upstream broke, not the client.
                self._events.put_nowait(
                    UpstreamFailure(
                        "upstream_closed", "the upstream closed the live transcription session."
                    )
                )
            elif finished and self._conn is conn:
                self._conn = None
                self._reader = None
                if self._finishing is not None:
                    self._finishing.set()
                    self._finishing = None
                with contextlib.suppress(Exception):
                    await conn.close()
