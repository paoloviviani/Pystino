"""Mistral's live transcription WebSocket, as an OpenAI-contract session.

Source, read 2026-12-17: docs.mistral.ai/studio/audio/speech-to-text/transcribe-in-realtime.

======================  ==========================================  ================
public (OpenAI)         Mistral                                     note
======================  ==========================================  ================
append (base64 PCM16)   ``input_audio.append`` ``{audio}``          sent as received
commit                  ``input_audio.end``                         ends that turn
clear                   connection closed without ``end``           audio dropped
delta                   ``transcription.text.delta`` ``{text}``     append-only
completed               ``transcription.done`` ``{text}``           full text
failed / error          ``error`` ``{error:{message,code}}``        the turn fails
(session.update)        ``session.update`` ``{session:{...}}``      format, language
======================  ==========================================  ================

**A turn is a connection.** Mistral has no "commit and keep going": its only
end-of-audio is ``input_audio.end``, after which it sends ``transcription.done``
and the connection is finished ("close the connection after receiving
transcription.done"). So the first append of a turn opens a connection, a commit
ends it, and the next append opens another. The OpenAI contract's one-session,
many-commits shape rides on that; the reconnect costs one handshake per turn.
A new turn's connection is not opened until the previous one's ``done`` arrived,
which keeps the events in the order the core attributes them (oldest committed
turn first).

Audio format: the session's rate goes in ``audio_format`` (``pcm_s16le``,
mono); Mistral documents 16 kHz as the default and shows a 24 kHz example, so
the client's 24 kHz (OpenAI's) is passed through, not resampled. Mistral's
``usage`` on ``done`` is undocumented and is not read: the session is billed on
the audio received (ADR 0146).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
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

PATH = "/audio/transcriptions/realtime"
#: How long a handshake may take, and how long a committed turn may wait for its
#: ``transcription.done`` before the session gives up on the upstream.
OPEN_TIMEOUT_SECONDS = 10.0
DONE_TIMEOUT_SECONDS = 60.0


class MistralLive:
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
        self._upstream = upstream
        self._model = upstream_model
        self._rate = rate
        self._language = language
        self._keywords = keywords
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
        await self._send({"type": "input_audio.append", "audio": base64.b64encode(pcm).decode()})

    async def commit(self) -> None:
        if self._conn is None:
            return
        self._finishing = asyncio.Event()
        await self._send({"type": "input_audio.end"})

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
        url, headers = self._upstream.websocket_target(
            PATH, {"model": self._model}, request_id=self._request_id
        )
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
        session: dict[str, Any] = {
            "audio_format": {"encoding": "pcm_s16le", "sample_rate": self._rate}
        }
        if self._language:
            session["language"] = self._language
        if self._keywords:
            session["context_bias"] = self._keywords
        await self._send({"type": "session.update", "session": session})
        self._reader = asyncio.create_task(self._read(self._conn))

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
                if kind == "transcription.text.delta":
                    text = message.get("text")
                    if isinstance(text, str) and text:
                        self._events.put_nowait(Delta(text))
                elif kind == "transcription.done":
                    text = message.get("text")
                    self._events.put_nowait(Completed(text if isinstance(text, str) else ""))
                    finished = True
                    break
                elif kind == "error":
                    detail = message.get("error")
                    detail = detail if isinstance(detail, dict) else {}
                    self._events.put_nowait(
                        Failed(
                            str(detail.get("message") or "the upstream reported an error."),
                            str(detail["code"]) if detail.get("code") is not None else None,
                        )
                    )
                    finished = True
                    break
                # session.created / session.updated / transcription.segment /
                # turn.*: nothing in the OpenAI contract to map them to.
        except ConnectionClosed:
            pass
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("mistral live reader failed")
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
