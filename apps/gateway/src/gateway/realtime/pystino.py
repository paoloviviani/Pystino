"""A live session passed through to another Pystino (ADR 0145, 0146).

The upstream speaks the same public contract this gateway serves, so the
translation is the identity plus our own bookkeeping: the core allocates item
ids and runs the limits; this adapter is a client of
``GET /v1/realtime?intent=transcription&model=<model>`` on the other gateway,
with the key the provider row holds.

**Cost.** ADR 0145 says the upstream Pystino is authoritative for what it
charged. The OpenAI contract has no field for a session's cost (``completed``
carries one turn's seconds), so the upstream sends the extension event
``pystino.transcription.usage`` ``{usage: {type: "duration", seconds, cost,
cost_currency}}`` once, after it has settled and just before it closes. To make
sure it is sent even when our own caller leaves abruptly, :meth:`end` asks for
it with the extension client event ``pystino.session.end`` and waits a few
seconds. A session that ends without it (the upstream died) is billed from this
gateway's own prices, the same fallback every provider-reported cost has.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
from collections.abc import AsyncIterator
from decimal import Decimal, InvalidOperation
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
OPEN_TIMEOUT_SECONDS = 10.0
#: How long :meth:`PystinoLive.end` waits for the upstream's usage event.
USAGE_TIMEOUT_SECONDS = 5.0


class PystinoLive:
    #: What distinguishes OpenAI's own endpoint (``OpenAILive``) from another
    #: Pystino: OpenAI names the model in ``session.update`` only and has neither
    #: our ``keywords`` field nor our end-of-session usage event.
    model_in_query = True
    pystino_extensions = True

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
        self._usage: asyncio.Future[Usage | None] = asyncio.get_running_loop().create_future()
        self._closed = False

    async def audio(self, pcm: bytes) -> None:
        if self._conn is None:
            await self._open()
        await self._send(
            {"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode()}
        )

    async def commit(self) -> None:
        if self._conn is not None:
            await self._send({"type": "input_audio_buffer.commit"})

    async def clear(self) -> None:
        if self._conn is not None:
            await self._send({"type": "input_audio_buffer.clear"})

    async def end(self) -> Usage | None:
        usage: Usage | None = None
        self._closed = True  # the upstream closing after its usage event is the plan
        if self._conn is not None and self.pystino_extensions:
            with contextlib.suppress(UpstreamFailure):
                await self._send({"type": "pystino.session.end"})
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(USAGE_TIMEOUT_SECONDS):
                        usage = await asyncio.shield(self._usage)
        await self.aclose()
        return usage

    async def aclose(self) -> None:
        self._closed = True
        conn, reader = self._conn, self._reader
        self._conn = self._reader = None
        if not self._usage.done():
            self._usage.set_result(None)
        if reader is not None and reader is not asyncio.current_task():
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
        if conn is not None:
            with contextlib.suppress(Exception):
                await conn.close()
        self._events.put_nowait(None)

    async def events(self) -> AsyncIterator[Event]:
        while True:
            item = await self._events.get()
            if item is None:
                return
            if isinstance(item, UpstreamFailure):
                raise item
            yield item

    async def _open(self) -> None:
        query = {"intent": "transcription"}
        if self.model_in_query:
            query["model"] = self._model
        url, headers = self._upstream.websocket_target(PATH, query, request_id=self._request_id)
        try:
            self._conn = await connect(
                url,
                additional_headers=headers,
                open_timeout=OPEN_TIMEOUT_SECONDS,
                max_size=4 * 1024 * 1024,
            )
        except InvalidStatus as exc:
            status = exc.response.status_code
            message = _refusal_message(exc) or (
                f"the other gateway refused the live transcription session (HTTP {status})."
            )
            code = "upstream_auth" if status in (401, 403) else "upstream_refused"
            raise UpstreamFailure(code, message) from exc
        except (OSError, TimeoutError, WebSocketException) as exc:
            raise UpstreamFailure(
                "upstream_unreachable", "the other gateway could not be reached."
            ) from exc
        transcription: dict[str, Any] = {"model": self._model}
        if self._language:
            transcription["language"] = self._language
        if self._keywords and self.pystino_extensions:
            transcription["keywords"] = self._keywords
        await self._send(
            {
                "type": "session.update",
                "session": {
                    "type": "transcription",
                    "audio": {
                        "input": {
                            "format": {"type": "audio/pcm", "rate": self._rate},
                            "transcription": transcription,
                            "turn_detection": None,
                        }
                    },
                },
            }
        )
        self._reader = asyncio.create_task(self._read(self._conn))

    async def _send(self, message: dict[str, Any]) -> None:
        assert self._conn is not None
        try:
            await self._conn.send(orjson.dumps(message).decode())
        except ConnectionClosed as exc:
            raise UpstreamFailure(
                "upstream_closed", "the other gateway closed the live transcription session."
            ) from exc

    async def _read(self, conn: ClientConnection) -> None:
        try:
            async for raw in conn:
                try:
                    message = orjson.loads(raw)
                except orjson.JSONDecodeError:
                    continue
                if not isinstance(message, dict):
                    continue
                kind = message.get("type")
                if kind == "conversation.item.input_audio_transcription.delta":
                    text = message.get("delta")
                    if isinstance(text, str) and text:
                        self._events.put_nowait(Delta(text))
                elif kind == "conversation.item.input_audio_transcription.completed":
                    text = message.get("transcript")
                    self._events.put_nowait(Completed(text if isinstance(text, str) else ""))
                elif kind == "conversation.item.input_audio_transcription.failed":
                    detail = message.get("error")
                    detail = detail if isinstance(detail, dict) else {}
                    self._events.put_nowait(
                        Failed(
                            str(detail.get("message") or "the upstream could not transcribe."),
                            str(detail["code"]) if detail.get("code") is not None else None,
                        )
                    )
                elif kind == "pystino.transcription.usage":
                    usage = _usage_of(message)
                    if not self._usage.done():
                        self._usage.set_result(usage)
                elif kind == "error":
                    detail = message.get("error")
                    detail = detail if isinstance(detail, dict) else {}
                    # The other gateway refused or ended the session: its words,
                    # its code (quota_exceeded, idle_timeout...), passed on.
                    self._events.put_nowait(
                        UpstreamFailure(
                            str(detail.get("code") or "upstream_error"),
                            str(detail.get("message") or "the other gateway reported an error."),
                        )
                    )
                # session.created / updated / input_audio_buffer.*: ours already.
        except ConnectionClosed:
            pass
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("pystino live reader failed")
        finally:
            if not self._closed:
                if not self._usage.done():
                    self._usage.set_result(None)
                self._events.put_nowait(
                    UpstreamFailure(
                        "upstream_closed",
                        "the other gateway closed the live transcription session.",
                    )
                )


def _usage_of(message: dict[str, Any]) -> Usage | None:
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None
    raw, currency = usage.get("cost"), usage.get("cost_currency")
    if raw is None or isinstance(raw, bool) or not isinstance(currency, str):
        return None
    try:
        amount = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    code = currency.strip().upper()
    if not amount.is_finite() or amount < 0 or len(code) != 3 or not code.isalpha():
        return None
    return Usage(cost=amount, currency=code)


def _refusal_message(exc: InvalidStatus) -> str | None:
    """The other gateway's own refusal text, when its denial carried one."""
    try:
        body = orjson.loads(exc.response.body or b"")
        detail = body.get("error") if isinstance(body, dict) else None
        message = detail.get("message") if isinstance(detail, dict) else None
        return f"the other gateway refused the session: {message}" if message else None
    except Exception:
        return None
