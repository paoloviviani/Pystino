"""The request id on /v1: what a caller may send, what it gets back, what is logged.

Two ids can meet on one request:

* the **ledger id**, `usage_records.request_id`, which the metered routes
  choose (`routers._metered.request_id_for`: the caller's `x-request-id` when
  it fits the column, else a fresh one) and which the gateway forwards upstream
  and quotes in the console, the CSV export and the redaction summary;
* the **client id**: the caller's own `x-request-id`, accepted only when well
  formed. It is for the caller's tracing, so it is logged beside the ledger id
  and never stored: there is no column for it (ADR 0157).

`RequestIdMiddleware` returns the ledger id as `x-pystino-request-id` on every
/v1 response that has one, set on the response start so a streamed body carries
it too, and writes the one line per request that names both ids.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

from gateway.config import Settings

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

logger = logging.getLogger("gateway.request")

#: The response header carrying the gateway's own (ledger) request id.
RESPONSE_HEADER = "x-pystino-request-id"
#: Where the metered routes leave the ledger id for this middleware (`scope["state"]`).
STATE_KEY = "ledger_request_id"

MAX_CLIENT_REQUEST_ID_LENGTH = 128
_CLIENT_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")


def clean_client_request_id(raw: str | None) -> str | None:
    """The caller's id when well formed, else None (it is ignored, never refused).

    A tracing header must never turn into an error, so a malformed id is
    dropped. The accepted alphabet is strict (letters, digits and ``._:-``), so
    spaces, control characters, newlines and quotes never get through this
    function. What this does not cover: the ledger id, which follows
    `request_id_for`'s rule (printable ASCII, at most 64 characters, so it can
    hold spaces or quotes), and the structured formatter, which JSON-escapes
    every field it writes; a text formatter prints the ledger id as given.
    """
    if raw is None or not _CLIENT_ID.fullmatch(raw):
        return None
    return raw


class RequestIdMiddleware:
    def __init__(self, app: ASGIApp, *, settings: Settings) -> None:
        self.app = app
        self._header = settings.request_id_header.lower().encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope.get("path", "").startswith("/v1/"):
            await self.app(scope, receive, send)
            return
        started = time.monotonic()
        status: int | None = None

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                ledger_id = scope.get("state", {}).get(STATE_KEY)
                if ledger_id:
                    headers = list(message.get("headers", []))
                    headers = [(n, v) for n, v in headers if n.lower() != RESPONSE_HEADER.encode()]
                    headers.append((RESPONSE_HEADER.encode(), str(ledger_id).encode()))
                    message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except BaseException:
            # An unhandled error: the server answers 500 (or the response had
            # already started), so the log line says so rather than null.
            status = status or 500
            raise
        finally:
            ledger_id = scope.get("state", {}).get(STATE_KEY)
            if ledger_id:
                supplied = dict(scope.get("headers", [])).get(self._header)
                client_id = clean_client_request_id(
                    supplied.decode("latin-1") if supplied is not None else None
                )
                logger.info(
                    "request completed request_id=%s client_request_id=%s",
                    ledger_id,
                    client_id or "-",
                    extra={
                        "request_id": ledger_id,
                        "client_request_id": client_id,
                        "method": scope.get("method"),
                        "path": scope.get("path"),
                        "status": status,
                        "duration_ms": int((time.monotonic() - started) * 1000),
                    },
                )
