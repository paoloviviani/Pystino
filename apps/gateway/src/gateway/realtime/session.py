"""The live transcription session core (ADR 0146): protocol-agnostic.

One public WebSocket (OpenAI's Realtime transcription contract) on one side,
one :class:`~gateway.realtime.upstream.LiveUpstream` adapter on the other.
This module owns what must be written once: reading client events, the limits,
back-pressure, item ids, the end of the session and its metering.

Limits are module constants (no settings, owner decision 2026-12-17); tests
patch them. Every limit is an ``error`` event with a code, then a close, never
a silent drop.

======================  ===============================================  =========
limit                   what happens                                     close
======================  ===============================================  =========
30 min session          ``session_max_duration``; buffered audio is       1000
                        committed, the session settled
30 s without audio      ``idle_timeout``; same                           1000
audio faster than 2x    ``audio_rate_exceeded`` (10 s burst allowed)     1008
real time
message over 1 MB       ``message_too_large``                            1009
upstream behind 30 s    ``transcription_lagging`` warning at 2 s,        1013
                        close at 30 s
a cost cap runs out     ``quota_exceeded``; buffered audio committed     1000
upstream failure        its code (or ``upstream_error``)                 1011
======================  ===============================================  =========
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import orjson
from starlette.websockets import WebSocket

from gateway.models import UsageStatus
from gateway.realtime import meter as meter_module
from gateway.realtime.events import error_event, event, new_id
from gateway.realtime.meter import SessionMeter
from gateway.realtime.upstream import (
    Completed,
    Delta,
    Failed,
    LiveUpstream,
    UpstreamFailure,
    Usage,
)

logger = logging.getLogger(__name__)

MAX_SESSION_SECONDS = 30 * 60
IDLE_TIMEOUT_SECONDS = 30.0
#: Audio may arrive at most this many times faster than real time, after a burst.
MAX_AUDIO_RATE = 2.0
RATE_BURST_SECONDS = 10.0
MAX_MESSAGE_BYTES = 1024 * 1024
#: Audio accepted but not yet handed to the upstream. Past it the reader stops
#: reading (TCP back-pressure to the client).
MAX_BUFFER_SECONDS = 30.0
LAG_WARNING_SECONDS = 2.0
LAG_CLOSE_SECONDS = 30.0
#: How long a graceful end waits for the last transcripts.
FINAL_WAIT_SECONDS = 10.0
#: Concurrent sessions one user may hold on one worker.
MAX_SESSIONS_PER_USER = 3

SAMPLE_RATES = (24000, 16000)
DEFAULT_RATE = 24000

_SESSION_KEYS = {
    "type", "id", "object", "model", "input_audio_format", "input_audio_transcription",
    "turn_detection", "audio",
}  # fmt: skip
_TRANSCRIPTION_KEYS = {"model", "language", "languages", "prompt", "keywords", "delay"}


@dataclass(slots=True)
class Params:
    """What ``session.update`` can set, frozen once audio has started."""

    rate: int = DEFAULT_RATE
    language: str | None = None
    keywords: list[str] = field(default_factory=list)


@dataclass(slots=True)
class End:
    """Why a session is over and how to say so."""

    status: UsageStatus = UsageStatus.COMPLETED
    code: str | None = None
    message: str | None = None
    close: int = 1000
    #: Tell the client (an ``error`` event) before closing.
    notify: bool = False
    #: Commit and flush what is buffered before closing.
    flush: bool = False
    failure: bool = False


class UpdateRefused(Exception):
    def __init__(self, code: str, message: str, param: str | None = None) -> None:
        super().__init__(message)
        self.code, self.message, self.param = code, message, param


def parse_session_update(session: Any, current: Params, model_name: str) -> Params:
    """Apply a ``session.update`` body to *current*, or refuse it whole.

    Both OpenAI spellings are read: the current nested one
    (``audio.input.{format,transcription,turn_detection}``) and the beta flat one
    (``input_audio_format``, ``input_audio_transcription``). Anything this
    gateway cannot honour is an error and changes nothing, never silence.
    """
    if not isinstance(session, dict):
        raise UpdateRefused("invalid_session", "'session' must be an object.", "session")
    unknown = sorted(set(session) - _SESSION_KEYS)
    if unknown:
        raise UpdateRefused(
            "unknown_parameter", f"Unknown session field(s): {', '.join(unknown)}.", unknown[0]
        )
    if session.get("type") not in (None, "transcription"):
        raise UpdateRefused("invalid_session_type", "Only 'transcription' sessions are served.")
    audio = session.get("audio")
    audio_input: dict[str, Any] = {}
    if audio is not None:
        if not isinstance(audio, dict) or set(audio) - {"input"}:
            raise UpdateRefused("unknown_parameter", "Only 'audio.input' is accepted.", "audio")
        audio_input = audio.get("input") or {}
        if not isinstance(audio_input, dict) or set(audio_input) - {
            "format",
            "transcription",
            "turn_detection",
            "noise_reduction",
        }:
            raise UpdateRefused("unknown_parameter", "Unknown 'audio.input' field.", "audio.input")
        if audio_input.get("noise_reduction") is not None:
            raise UpdateRefused(
                "unsupported_parameter", "Noise reduction is not supported.", "noise_reduction"
            )

    result = Params(current.rate, current.language, list(current.keywords))

    fmt = audio_input.get("format", session.get("input_audio_format"))
    if fmt is not None:
        rate = DEFAULT_RATE
        if fmt == "pcm16":
            pass
        elif isinstance(fmt, dict) and fmt.get("type") == "audio/pcm":
            rate = fmt.get("rate", DEFAULT_RATE)
        else:
            raise UpdateRefused(
                "unsupported_audio_format",
                "The input audio format must be 'pcm16' or {'type': 'audio/pcm', 'rate': N}: "
                "16-bit mono PCM.",
                "input_audio_format",
            )
        if rate not in SAMPLE_RATES:
            raise UpdateRefused(
                "unsupported_sample_rate",
                f"The sample rate must be one of {', '.join(map(str, SAMPLE_RATES))} Hz.",
                "input_audio_format",
            )
        result.rate = int(rate)

    if ("turn_detection" in audio_input or "turn_detection" in session) and audio_input.get(
        "turn_detection", session.get("turn_detection")
    ) is not None:
        raise UpdateRefused(
            "unsupported_turn_detection",
            "Server-side turn detection is not supported: send input_audio_buffer.commit "
            "when a turn ends ('turn_detection' must be null).",
            "turn_detection",
        )

    transcription = audio_input.get("transcription", session.get("input_audio_transcription"))
    if transcription is not None:
        if not isinstance(transcription, dict):
            raise UpdateRefused(
                "invalid_transcription", "'transcription' must be an object.", "transcription"
            )
        unknown = sorted(set(transcription) - _TRANSCRIPTION_KEYS)
        if unknown:
            raise UpdateRefused(
                "unknown_parameter",
                f"Unknown transcription field(s): {', '.join(unknown)}.",
                unknown[0],
            )
        for name in ("prompt", "delay"):
            if transcription.get(name) is not None:
                raise UpdateRefused(
                    "unsupported_parameter",
                    f"'{name}' is not supported for live transcription on this gateway.",
                    name,
                )
        wanted = transcription.get("model", session.get("model"))
        if wanted is not None and wanted != model_name:
            raise UpdateRefused(
                "model_cannot_change",
                f"This session transcribes with {model_name!r}; the model is chosen when "
                "connecting (?model=) and cannot change.",
                "model",
            )
        if transcription.get("language") is not None and transcription.get("languages"):
            raise UpdateRefused(
                "invalid_transcription", "Send 'languages' or 'language', not both.", "languages"
            )
        language = transcription.get("language")
        languages = transcription.get("languages")
        if languages is not None:
            if not isinstance(languages, list) or len(languages) > 1:
                raise UpdateRefused(
                    "unsupported_parameter",
                    "At most one language can be given for live transcription.",
                    "languages",
                )
            language = languages[0] if languages else None
        if language is not None and (not isinstance(language, str) or not language.strip()):
            raise UpdateRefused("invalid_transcription", "The language must be a code.", "language")
        if "language" in transcription or "languages" in transcription:
            result.language = language.strip().lower() if language else None
        keywords = transcription.get("keywords")
        if keywords is not None:
            if not isinstance(keywords, list) or not all(isinstance(k, str) for k in keywords):
                raise UpdateRefused(
                    "invalid_transcription", "'keywords' must be a list of strings.", "keywords"
                )
            result.keywords = list(keywords)
    elif session.get("model") not in (None, model_name):
        raise UpdateRefused("model_cannot_change", "The model cannot change.", "model")
    return result


class LiveSession:
    def __init__(
        self,
        websocket: WebSocket,
        *,
        model_name: str,
        make_adapter: Callable[[Params], LiveUpstream],
        meter: SessionMeter,
    ) -> None:
        self._ws = websocket
        self._model = model_name
        self._make_adapter = make_adapter
        self._meter = meter
        self._id = new_id("sess")
        self.params = Params()
        self._adapter: LiveUpstream | None = None
        self._pump: asyncio.Task[None] | None = None
        self._sender: asyncio.Task[None] | None = None

        self._opened = time.monotonic()
        self._last_audio = self._opened
        self._bytes = 0  # audio received, bytes
        self._frozen = False
        self._open_item: str | None = None
        self._turn_bytes = 0
        self._committed: deque[tuple[str, Decimal]] = deque()
        self._flushed = asyncio.Event()
        self._flushed.set()

        self._ops: asyncio.Queue[tuple[str, bytes]] = asyncio.Queue()
        self._buffered = 0
        self._room = asyncio.Condition()
        self._send_lock = asyncio.Lock()
        self._client_gone = False

        self._end: End | None = None
        self._stopped = asyncio.Event()
        self._reported: Usage | None = None
        self._quote: tuple[Decimal, str] | None = None

    # -- public --------------------------------------------------------------

    @property
    def seconds(self) -> Decimal:
        """Audio received so far, exact from the PCM bytes (16-bit mono)."""
        return Decimal(self._bytes) / Decimal(2 * self.params.rate)

    async def run(self) -> None:
        tasks: list[asyncio.Task[None]] = []
        try:
            await self._send(event("session.created", session=self._session_object()))
            tasks = [
                asyncio.create_task(self._read()),
                asyncio.create_task(self._watch()),
            ]
            # The sender outlives the others: a graceful end still has queued
            # audio to hand over (see `_flush`).
            self._sender = asyncio.create_task(self._send_ops())
            tasks.append(self._sender)
            await self._stopped.wait()
        except asyncio.CancelledError:
            self._finish(
                End(UsageStatus.CLIENT_DISCONNECTED, "server_shutdown", "the server is stopping")
            )
            raise
        except BaseException:
            logger.exception("live transcription session failed")
            self._finish(End(UsageStatus.UPSTREAM_ERROR, "internal_error", close=1011, notify=True))
        finally:
            for task in tasks:
                if task is not self._sender:
                    task.cancel()
            # Shielded: a cancelled handler must still settle what was used.
            await asyncio.shield(self._wrap_up(tasks))

    # -- ending ----------------------------------------------------------------

    def _finish(self, end: End) -> None:
        if self._end is None:
            self._end = end
            self._stopped.set()

    async def _wrap_up(self, tasks: list[asyncio.Task[None]]) -> None:
        end = self._end or End(UsageStatus.CLIENT_DISCONNECTED, "client_disconnected")
        usage: Usage | None = None
        try:
            if end.notify and not self._client_gone:
                await self._send(error_event(end.code or "error", end.message or "Session ended."))
            if (
                end.flush
                and not self._client_gone
                and self._adapter is not None
                and self._sender is not None
                and not self._sender.done()
            ):
                await self._flush()
            if self._pump is not None:
                self._pump.cancel()
            if self._sender is not None:
                self._sender.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            if self._adapter is not None:
                try:
                    if end.failure:
                        await self._adapter.aclose()
                    else:
                        usage = await self._adapter.end()
                except Exception:
                    logger.exception("closing the live upstream failed")
        finally:
            self._quote = await self._meter.settle(
                seconds=self.seconds,
                status=end.status,
                error_code=end.code,
                error_message=end.message,
                reported=usage or self._reported,
            )
            with contextlib.suppress(Exception):
                if self._quote is not None and not self._client_gone:
                    await self._send(
                        event(
                            "pystino.transcription.usage",
                            usage={
                                "type": "duration",
                                "seconds": float(self.seconds),
                                "cost": float(self._quote[0]),
                                "cost_currency": self._quote[1],
                            },
                        )
                    )
                if not self._client_gone:
                    await self._ws.close(code=end.close, reason=(end.code or "")[:100])

    async def _flush(self) -> None:
        """Commit what is buffered and wait (briefly) for the transcripts still owed."""
        with contextlib.suppress(Exception):
            async with asyncio.timeout(FINAL_WAIT_SECONDS):
                await self._drain_ops()
                if self._turn_bytes:
                    await self._do_commit(send_event=True)
                    await self._drain_ops()
                await self._flushed.wait()

    async def _drain_ops(self) -> None:
        await self._ops.join()

    # -- sending to the client ---------------------------------------------------

    async def _send(self, payload: dict[str, Any]) -> None:
        if self._client_gone:
            return
        async with self._send_lock:
            try:
                await self._ws.send_text(orjson.dumps(payload).decode())
            except Exception:
                self._client_gone = True
                self._finish(End(UsageStatus.CLIENT_DISCONNECTED, "client_disconnected"))

    def _session_object(self) -> dict[str, Any]:
        transcription: dict[str, Any] = {"model": self._model}
        if self.params.language:
            transcription["language"] = self.params.language
        return {
            "id": self._id,
            "object": "realtime.transcription_session",
            "type": "transcription",
            "model": self._model,
            "input_audio_format": "pcm16",
            "input_audio_transcription": transcription,
            "turn_detection": None,
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": self.params.rate},
                    "transcription": transcription,
                    "turn_detection": None,
                }
            },
            "limits": {
                "max_session_seconds": MAX_SESSION_SECONDS,
                "idle_timeout_seconds": IDLE_TIMEOUT_SECONDS,
                "max_audio_rate": MAX_AUDIO_RATE,
                "max_message_bytes": MAX_MESSAGE_BYTES,
                "sample_rates": list(SAMPLE_RATES),
            },
        }

    # -- the client's events -------------------------------------------------------

    async def _read(self) -> None:
        while True:
            message = await self._ws.receive()
            if message["type"] == "websocket.disconnect":
                self._client_gone = True
                code = message.get("code", 1005)
                # A close with a status of 1000/1001 is the client ending its
                # session. No status (1005) is what a dropped connection looks
                # like to the server too, so it is recorded as a disconnect;
                # both bill the audio received identically.
                if code in (1000, 1001):
                    self._finish(End(UsageStatus.COMPLETED, close=code))
                else:
                    self._finish(End(UsageStatus.CLIENT_DISCONNECTED, "client_disconnected"))
                return
            text = message.get("text")
            if text is None:
                await self._refuse(
                    "unsupported_frame", "Send JSON text events; binary frames are not accepted."
                )
                continue
            if len(text) > MAX_MESSAGE_BYTES:
                self._finish(
                    End(
                        UsageStatus.COMPLETED,
                        "message_too_large",
                        f"A message may be at most {MAX_MESSAGE_BYTES} bytes.",
                        close=1009,
                        notify=True,
                    )
                )
                return
            try:
                body = orjson.loads(text)
            except orjson.JSONDecodeError:
                await self._refuse("invalid_json", "The event is not valid JSON.")
                continue
            if not isinstance(body, dict) or not isinstance(body.get("type"), str):
                await self._refuse("invalid_event", "An event is a JSON object with a 'type'.")
                continue
            await self._dispatch(body)
            if self._end is not None:
                return

    async def _refuse(self, code: str, message: str, param: str | None = None) -> None:
        await self._send(error_event(code, message, param=param))

    async def _dispatch(self, body: dict[str, Any]) -> None:
        kind = body["type"]
        if kind in ("session.update", "transcription_session.update"):
            await self._on_update(body, beta=kind == "transcription_session.update")
        elif kind == "input_audio_buffer.append":
            await self._on_append(body)
        elif kind == "input_audio_buffer.commit":
            if not self._turn_bytes:
                await self._refuse(
                    "input_audio_buffer_commit_empty",
                    "The audio buffer is empty; nothing to commit.",
                )
            else:
                await self._do_commit(send_event=True)
        elif kind == "input_audio_buffer.clear":
            await self._on_clear()
        elif kind == "pystino.session.end":
            self._finish(End(UsageStatus.COMPLETED))
        else:
            await self._refuse("unknown_event", f"Unknown event type {kind!r}.", "type")

    async def _on_update(self, body: dict[str, Any], *, beta: bool) -> None:
        if self._frozen:
            await self._refuse(
                "session_frozen", "The session cannot change after audio has been sent.", "session"
            )
            return
        try:
            self.params = parse_session_update(body.get("session"), self.params, self._model)
        except UpdateRefused as exc:
            await self._refuse(exc.code, exc.message, exc.param)
            return
        await self._send(
            event(
                "transcription_session.updated" if beta else "session.updated",
                session=self._session_object(),
            )
        )

    async def _on_append(self, body: dict[str, Any]) -> None:
        raw = body.get("audio")
        if not isinstance(raw, str) or not raw:
            await self._refuse("invalid_audio", "'audio' must be base64 PCM16.", "audio")
            return
        try:
            pcm = base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError):
            await self._refuse("invalid_audio", "'audio' is not valid base64.", "audio")
            return
        if not pcm or len(pcm) % 2:
            await self._refuse("invalid_audio", "'audio' must be whole 16-bit samples.", "audio")
            return
        now = time.monotonic()
        total = self._bytes + len(pcm)
        seconds = Decimal(total) / Decimal(2 * self.params.rate)
        if float(seconds) > (now - self._opened) * MAX_AUDIO_RATE + RATE_BURST_SECONDS:
            self._finish(
                End(
                    UsageStatus.COMPLETED,
                    "audio_rate_exceeded",
                    f"Audio arrived faster than {MAX_AUDIO_RATE:g}x real time.",
                    close=1008,
                    notify=True,
                )
            )
            return
        if float(seconds) > MAX_SESSION_SECONDS:
            self._finish(self._duration_end())
            return
        if not await self._meter.ensure(seconds):
            self._finish(
                End(
                    UsageStatus.COMPLETED,
                    "quota_exceeded",
                    "A usage limit has been reached; this session is ending.",
                    notify=True,
                    flush=True,
                )
            )
            return
        await self._wait_for_room(len(pcm))
        if self._end is not None:
            return
        self._frozen = True
        self._last_audio = now
        self._bytes = total
        if self._open_item is None:
            self._open_item = new_id("item")
        self._turn_bytes += len(pcm)
        self._ops.put_nowait(("audio", pcm))

    @staticmethod
    def _duration_end() -> End:
        return End(
            UsageStatus.COMPLETED,
            "session_max_duration",
            f"A session may last {MAX_SESSION_SECONDS // 60} minutes at most; open a new one.",
            notify=True,
            flush=True,
        )

    async def _wait_for_room(self, size: int) -> None:
        """Back-pressure: do not read on while the upstream is too far behind."""
        limit = int(MAX_BUFFER_SECONDS * 2 * self.params.rate)
        started = time.monotonic()
        warned = False

        def has_room() -> bool:
            return self._buffered == 0 or self._buffered + size <= limit

        async with self._room:
            while not has_room():
                waited = time.monotonic() - started
                if waited >= LAG_CLOSE_SECONDS:
                    self._finish(
                        End(
                            UsageStatus.COMPLETED,
                            "transcription_lagging",
                            "The transcription upstream cannot keep up with the audio.",
                            close=1013,
                            notify=True,
                        )
                    )
                    return
                if not warned and waited >= LAG_WARNING_SECONDS:
                    warned = True
                    await self._refuse(
                        "transcription_lagging",
                        "The transcription is falling behind the audio; slow down.",
                    )
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(min(0.25, LAG_CLOSE_SECONDS)):
                        await self._room.wait()
            self._buffered += size

    async def _do_commit(self, *, send_event: bool) -> None:
        item = self._open_item or new_id("item")
        seconds = Decimal(self._turn_bytes) / Decimal(2 * self.params.rate)
        previous = self._committed[-1][0] if self._committed else None
        self._committed.append((item, seconds))
        self._flushed.clear()
        self._open_item = None
        self._turn_bytes = 0
        if send_event:
            await self._send(
                event("input_audio_buffer.committed", item_id=item, previous_item_id=previous)
            )
        self._ops.put_nowait(("commit", b""))

    async def _on_clear(self) -> None:
        self._open_item = None
        self._turn_bytes = 0
        self._ops.put_nowait(("clear", b""))
        await self._send(event("input_audio_buffer.cleared"))

    # -- toward the upstream ----------------------------------------------------------

    async def _send_ops(self) -> None:
        while True:
            op, data = await self._ops.get()
            try:
                if op == "audio":
                    adapter = self._adapter_ready()
                    await adapter.audio(data)
                    async with self._room:
                        self._buffered -= len(data)
                        self._room.notify_all()
                elif self._adapter is not None:
                    await getattr(self._adapter, op)()
            except UpstreamFailure as exc:
                self._on_failure(exc)
                return
            except Exception:
                logger.exception("sending to the live upstream failed")
                self._on_failure(UpstreamFailure("upstream_error", "The upstream failed."))
                return
            finally:
                self._ops.task_done()

    def _adapter_ready(self) -> LiveUpstream:
        if self._adapter is None:
            self._adapter = self._make_adapter(self.params)
            self._pump = asyncio.create_task(self._pump_events(self._adapter))
        return self._adapter

    def _on_failure(self, exc: UpstreamFailure) -> None:
        self._finish(
            End(
                UsageStatus.UPSTREAM_ERROR,
                exc.code,
                exc.message,
                close=1011,
                notify=True,
                failure=True,
            )
        )

    # -- from the upstream ----------------------------------------------------------------

    async def _pump_events(self, adapter: LiveUpstream) -> None:
        try:
            async for item in adapter.events():
                if isinstance(item, Delta):
                    target = self._committed[0][0] if self._committed else self._open_item
                    if target is not None:
                        await self._send(
                            event(
                                "conversation.item.input_audio_transcription.delta",
                                item_id=target,
                                content_index=0,
                                delta=item.text,
                            )
                        )
                elif isinstance(item, Completed) and self._committed:
                    item_id, seconds = self._committed.popleft()
                    await self._send(
                        event(
                            "conversation.item.input_audio_transcription.completed",
                            item_id=item_id,
                            content_index=0,
                            transcript=item.text,
                            usage={"type": "duration", "seconds": float(seconds)},
                        )
                    )
                elif isinstance(item, Failed) and self._committed:
                    item_id, _ = self._committed.popleft()
                    await self._send(
                        event(
                            "conversation.item.input_audio_transcription.failed",
                            item_id=item_id,
                            content_index=0,
                            error={
                                "type": "server_error",
                                "code": item.code,
                                "message": item.message,
                            },
                        )
                    )
                elif isinstance(item, Usage):
                    self._reported = item
                if not self._committed:
                    self._flushed.set()
        except UpstreamFailure as exc:
            self._on_failure(exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("the live upstream's events failed")
            self._on_failure(UpstreamFailure("upstream_error", "The upstream failed."))

    # -- the clock ---------------------------------------------------------------------------

    async def _watch(self) -> None:
        while True:
            poll = max(0.02, min(1.0, IDLE_TIMEOUT_SECONDS / 4, MAX_SESSION_SECONDS / 4))
            await asyncio.sleep(poll)
            now = time.monotonic()
            if now - self._opened >= MAX_SESSION_SECONDS:
                self._finish(self._duration_end())
                return
            if now - self._last_audio >= IDLE_TIMEOUT_SECONDS:
                self._finish(
                    End(
                        UsageStatus.COMPLETED,
                        "idle_timeout",
                        f"No audio for {IDLE_TIMEOUT_SECONDS:g} seconds; the session is closed.",
                        notify=True,
                        flush=True,
                    )
                )
                return


__all__ = ["LiveSession", "Params", "meter_module"]
