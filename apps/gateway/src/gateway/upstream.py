"""The upstream provider client.

One configurable OpenAI-compatible endpoint in Phase 1, behind a small protocol
so that multi-provider routing (and a different HTTP library, should httpx's
release cadence stay as slow as it has been) is a contained change.

The timeout configuration is the part that bites people. httpx's default read
timeout is five seconds, and it applies to the gap between *reads on a stream*,
not to the request as a whole. A model that thinks for six seconds before its
first token, or that pauses mid-generation, therefore has its stream killed by
the client library — intermittently, under load, in a way that looks like a
provider fault. Read must be ``None``.

Connect, write and pool timeouts stay finite: without them an unreachable
provider would hang a request forever instead of failing fast.
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlencode

import anyio
import httpx
import orjson

from gateway.config import UpstreamSettings
from gateway.plugins.base import ProbeResult, ProviderPlugin, bearer_headers

#: Anthropic requires an API version on every request and rejects one without
#: it. Harmless on providers that proxy the shape and ignore the header, so it
#: is sent unconditionally rather than made configurable; a provider's own
#: `extra_headers` still wins, since those are applied after.
ANTHROPIC_HEADERS = {"anthropic-version": "2023-06-01"}

logger = logging.getLogger(__name__)


class UpstreamError(Exception):
    """Transport-level failure reaching the provider (not an HTTP error status)."""

    def __init__(self, message: str, *, cause: Exception | None = None) -> None:
        super().__init__(message)
        self.cause = cause


@dataclass(slots=True)
class UpstreamResponse:
    """A complete, non-streamed upstream response."""

    status_code: int
    payload: dict[str, Any] | None
    raw: bytes
    #: Response headers, because a counterparty may name the endpoint that
    #: actually served the request there rather than in the body — the reference
    #: router names it *only* there. Defaulted so the places that construct one
    #: for a test need not care.
    headers: Mapping[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300


class UpstreamStream(Protocol):
    """A live streaming response."""

    status_code: int

    def aiter_bytes(self) -> AsyncIterator[bytes]: ...

    async def aread(self) -> bytes: ...


def build_http_client(settings: UpstreamSettings) -> httpx.AsyncClient:
    """Construct the shared client.

    One client for the process, so connections are pooled and TLS handshakes are
    not repeated per request.
    """
    timeout = httpx.Timeout(
        connect=settings.connect_timeout_seconds,
        # Explicitly unbounded: streams legitimately idle between tokens.
        read=None,
        write=settings.write_timeout_seconds,
        pool=settings.pool_timeout_seconds,
    )
    limits = httpx.Limits(
        max_connections=settings.max_connections,
        max_keepalive_connections=settings.max_keepalive_connections,
    )
    return httpx.AsyncClient(timeout=timeout, limits=limits, follow_redirects=False)


class OpenAICompatibleUpstream:
    """Talks to a provider endpoint.

    Named for the shape most of it speaks; it also carries the Anthropic
    Messages route, which the reference provider serves from the same base URL
    with the same credentials (ADR 0030). Splitting it in two would mean two
    connection pools to the same host.
    """

    def __init__(
        self,
        settings: UpstreamSettings,
        client: httpx.AsyncClient,
        *,
        plugin: ProviderPlugin | None = None,
    ) -> None:
        self._settings = settings
        self._client = client
        # How this counterparty wants its credential presented, which used to be
        # `providers.auth_scheme` (ADR 0032). None means bearer, which is what
        # every OpenAI-compatible endpoint wants and what the column defaulted
        # to — so a caller that has no provider row, such as a test or a probe
        # built from settings alone, behaves as before.
        self._plugin = plugin

    @property
    def plugin(self) -> ProviderPlugin | None:
        """The counterparty plugin, for the one question a route asks of it
        before calling: whether chat completions are served by another API
        (``protocol == "anthropic"``)."""
        return self._plugin

    @property
    def base_url(self) -> str:
        """The address this client sends to. Read by a probe that needs to
        name it in a failure message, or reach a route ``post_json`` does not
        know (the local extractor's ``/healthz``)."""
        return self._settings.base_url

    def _headers(self, *, request_id: str | None = None) -> dict[str, str]:
        headers = {
            "content-type": "application/json",
            "accept": "application/json",
        }
        if api_key := self._settings.api_key.get_secret_value():
            # The plugin decides. Anthropic's own API authenticates with
            # `x-api-key` and rejects a bearer token; the reference router uses
            # bearer for every route including /v1/messages, which is why this is
            # per counterparty rather than per route (ADR 0030, ADR 0032).
            if self._plugin is not None:
                headers.update(self._plugin.auth_headers(api_key))
            else:
                headers.update(bearer_headers(api_key))
        # After the plugin, so a deployment can still override a header the
        # plugin sets — Anthropic's `anthropic-version` is the case that matters,
        # and pinning a newer one should not need a release.
        headers.update(self._settings.extra_headers)
        if request_id:
            # Helps correlate our ledger with a provider's own logs when
            # reconciling a disputed bill.
            headers["x-request-id"] = request_id
        return headers

    def websocket_target(
        self, path: str, query: Mapping[str, str], *, request_id: str | None = None
    ) -> tuple[str, dict[str, str]]:
        """The ``ws(s)://`` URL of one of the provider's WebSocket routes and the
        headers to open it with.

        Same address, same credential presentation and same extra headers as
        every HTTP call (``_headers``), so a socket cannot authenticate
        differently from the route beside it. ``http`` becomes ``ws`` and
        ``https`` becomes ``wss``; the JSON content negotiation headers are
        dropped, which mean nothing on an upgrade.
        """
        base = self._settings.base_url
        if base.startswith("https://"):
            base = "wss://" + base[len("https://") :]
        elif base.startswith("http://"):
            base = "ws://" + base[len("http://") :]
        headers = self._headers(request_id=request_id)
        headers.pop("content-type", None)
        headers.pop("accept", None)
        return f"{base}{path}?{urlencode(query)}", headers

    async def post_json(
        self,
        path: str,
        payload: Mapping[str, Any],
        *,
        request_id: str | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> UpstreamResponse:
        """POST a JSON body to one of the provider's routes and parse the reply.

        Every non-streaming route goes through here, so they cannot drift on
        auth, timeouts, or what a non-JSON error body does (it becomes a null
        payload with the raw bytes kept, rather than an exception that would
        lose the provider's own diagnostics).
        """
        headers = self._headers(request_id=request_id)
        if extra_headers:
            headers.update(extra_headers)
        try:
            response = await self._client.post(
                f"{self._settings.base_url}{path}",
                content=orjson.dumps(payload),
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise UpstreamError(f"upstream request failed: {exc}", cause=exc) from exc

        raw = response.content
        parsed: dict[str, Any] | None
        try:
            candidate = orjson.loads(raw) if raw else None
            parsed = candidate if isinstance(candidate, dict) else None
        except orjson.JSONDecodeError:
            parsed = None
        return UpstreamResponse(
            status_code=response.status_code,
            payload=parsed,
            raw=raw,
            headers=dict(response.headers),
        )

    async def post_form(
        self,
        path: str,
        form: Mapping[str, str],
        *,
        request_id: str | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> UpstreamResponse:
        """POST a form-encoded body to one of the provider's routes.

        The one non-JSON POST in the gateway, for the one counterparty whose
        search endpoint speaks ``application/x-www-form-urlencoded`` and
        answers HTML (DuckDuckGo's ``/html/``). Same client and therefore the
        same ``follow_redirects=False`` as every JSON call — a vendor
        answering 302 to a link-local address does not make this gateway
        fetch it — and the same auth/timeout shape, so the search route's
        invariants hold on this path exactly as they do on the JSON one.

        The reply is kept whole in ``raw`` with ``payload`` left ``None``: an
        HTML page is not JSON, and parsing it into a dict-shaped absence
        would lose the vendor's own diagnostics. The plugin reads ``raw``.
        """
        headers = self._headers(request_id=request_id)
        headers["content-type"] = "application/x-www-form-urlencoded"
        headers["accept"] = "text/html"
        if extra_headers:
            headers.update(extra_headers)
        try:
            response = await self._client.post(
                f"{self._settings.base_url}{path}",
                content=urlencode(dict(form)).encode(),
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise UpstreamError(f"upstream request failed: {exc}", cause=exc) from exc

        raw = response.content
        return UpstreamResponse(
            status_code=response.status_code,
            payload=None,
            raw=raw,
            headers=dict(response.headers),
        )

    async def embeddings(
        self, payload: Mapping[str, Any], *, request_id: str | None = None
    ) -> UpstreamResponse:
        """Create embeddings. Never streams — the response is one JSON body."""
        return await self.post_json("/embeddings", payload, request_id=request_id)

    async def rerank(
        self, payload: Mapping[str, Any], *, request_id: str | None = None
    ) -> UpstreamResponse:
        """Score documents against a query. Never streams: one JSON body."""
        return await self.post_json("/rerank", payload, request_id=request_id)

    async def images(
        self, payload: Mapping[str, Any], *, request_id: str | None = None
    ) -> UpstreamResponse:
        """Generate images. Never streams here, whatever the provider offers.

        Partial-image streaming exists upstream and is not forwarded: a partial
        image is not billable output, and the route would gain a streaming
        pipeline for no accounting benefit.
        """
        return await self.post_json("/images/generations", payload, request_id=request_id)

    async def ocr(
        self, payload: Mapping[str, Any], *, request_id: str | None = None
    ) -> UpstreamResponse:
        """Extract a document. Never streams: the response is one JSON body.

        The path is `/ocr`, which is what Cortecs and Mistral both serve. A
        provider that puts it elsewhere needs a plugin, not a branch here — the
        rule ADR 0032 exists for.

        A plugin whose counterparty serves OCR in its own shape says so with an
        ``ocr(upstream, payload, *, request_id)`` coroutine, read with
        ``getattr`` like ``decisions``: it takes the request in Pystino's shape
        (ADR 0083) and answers in it, so the route is the same for every
        backend. Eden AI is the case (``plugins/edenai.py``).
        """
        hook = getattr(self._plugin, "ocr", None)
        if callable(hook):
            result: UpstreamResponse = await hook(self, payload, request_id=request_id)
            return result
        return await self.post_json("/ocr", payload, request_id=request_id)

    async def get_json(self, path: str, *, request_id: str | None = None) -> UpstreamResponse:
        """GET one of the provider's routes and parse the reply, as ``post_json``
        does for a POST: a non-JSON body becomes a null payload with the raw bytes
        kept. For a plugin that polls a job (Eden AI's async OCR)."""
        try:
            response = await self._client.get(
                f"{self._settings.base_url}{path}", headers=self._headers(request_id=request_id)
            )
        except httpx.HTTPError as exc:
            raise UpstreamError(f"upstream request failed: {exc}", cause=exc) from exc
        raw = response.content
        try:
            candidate = orjson.loads(raw) if raw else None
            parsed = candidate if isinstance(candidate, dict) else None
        except orjson.JSONDecodeError:
            parsed = None
        return UpstreamResponse(
            status_code=response.status_code,
            payload=parsed,
            raw=raw,
            headers=dict(response.headers),
        )

    async def transcribe(
        self,
        path: str,
        fields: Sequence[tuple[str, str]],
        *,
        filename: str,
        content: bytes,
        content_type: str,
        timeout_seconds: float,
        request_id: str | None = None,
    ) -> UpstreamResponse:
        """Send an audio file to ``/audio/transcriptions`` (or ``/translations``).

        The one multipart POST in the gateway. The reply is JSON for the
        ``json`` formats and plain text for ``text``/``srt``/``vtt``, so the
        body is kept whole in ``raw`` and ``payload`` is set only when it parsed
        as a JSON object. Never streamed. The read timeout is the caller's: the
        shared client has none (streams idle), and a transcription is one long
        silent request.
        """
        headers = self._headers(request_id=request_id)
        # httpx writes the multipart content type with its boundary.
        headers.pop("content-type", None)
        headers["accept"] = "*/*"
        timeout = httpx.Timeout(
            connect=self._client.timeout.connect,
            read=timeout_seconds,
            write=self._client.timeout.write,
            pool=self._client.timeout.pool,
        )
        form: dict[str, list[str]] = {}
        for name, value in fields:
            form.setdefault(name, []).append(value)
        try:
            # httpx's read timeout restarts with every chunk received, so a
            # provider that trickles bytes would hold the request for as long as
            # it likes; this is the total.
            with anyio.fail_after(timeout_seconds):
                response = await self._client.post(
                    f"{self._settings.base_url}{path}",
                    data=form,
                    files={"file": (filename, content, content_type)},
                    headers=headers,
                    timeout=timeout,
                )
        except TimeoutError as exc:
            raise UpstreamError(
                f"upstream took longer than {timeout_seconds:.0f}s to transcribe", cause=exc
            ) from exc
        except httpx.HTTPError as exc:
            raise UpstreamError(f"upstream request failed: {exc}", cause=exc) from exc

        raw = response.content
        parsed: dict[str, Any] | None
        try:
            candidate = orjson.loads(raw) if raw else None
            parsed = candidate if isinstance(candidate, dict) else None
        except orjson.JSONDecodeError:
            parsed = None
        return UpstreamResponse(
            status_code=response.status_code,
            payload=parsed,
            raw=raw,
            headers=dict(response.headers),
        )

    async def speech(
        self,
        payload: Mapping[str, Any],
        *,
        timeout_seconds: float,
        request_id: str | None = None,
    ) -> UpstreamResponse:
        """Synthesize one non-streamed audio file.

        OpenAI-shaped speech servers answer ``/audio/speech`` with
        bytes, not JSON. The response is kept whole so the route can return it
        unchanged; JSON is parsed only to preserve a provider's error detail.
        A total deadline is necessary because the shared client deliberately
        has no read timeout for long-lived streams.
        """
        headers = self._headers(request_id=request_id)
        headers["accept"] = "audio/*"
        timeout = httpx.Timeout(
            connect=self._client.timeout.connect,
            read=timeout_seconds,
            write=self._client.timeout.write,
            pool=self._client.timeout.pool,
        )
        try:
            with anyio.fail_after(timeout_seconds):
                response = await self._client.post(
                    f"{self._settings.base_url}/audio/speech",
                    content=orjson.dumps(payload),
                    headers=headers,
                    timeout=timeout,
                )
        except TimeoutError as exc:
            raise UpstreamError(
                f"upstream took longer than {timeout_seconds:.0f}s to synthesize speech",
                cause=exc,
            ) from exc
        except httpx.HTTPError as exc:
            raise UpstreamError(f"upstream request failed: {exc}", cause=exc) from exc

        raw = response.content
        parsed: dict[str, Any] | None
        try:
            candidate = orjson.loads(raw) if raw else None
            parsed = candidate if isinstance(candidate, dict) else None
        except orjson.JSONDecodeError:
            parsed = None
        return UpstreamResponse(
            status_code=response.status_code,
            payload=parsed,
            raw=raw,
            headers=dict(response.headers),
        )

    async def decisions(
        self, payload: Mapping[str, Any], *, path: str, request_id: str | None = None
    ) -> UpstreamResponse:
        """Ask a decision model typed questions. Never streams.

        The *path* is the plugin's to name (``DecisionSupport.paths``): the
        reference router serves ``/decisions`` and ``/systemone``, and another
        counterparty may put them elsewhere, which is a plugin's knowledge and
        not a branch here (ADR 0032).
        """
        return await self.post_json(path, payload, request_id=request_id)

    async def get(self, url: str) -> httpx.Response:
        """``GET`` an address of this counterparty's outside its base URL, with
        the row's credential and headers. The caller derives it from
        ``base_url``; the key must not be sent anywhere else.
        """
        return await self._client.get(url, headers=self._headers())

    async def list_models(self) -> UpstreamResponse:
        """Ask the provider what it offers.

        Used by catalogue discovery and by the provider connection test. Kept on
        the client rather than written inline at both call sites so the auth
        header, the base URL and the error shape are the same ones a real
        completion would use — a test that builds its own request can pass while
        the thing it is testing does not work.
        """
        try:
            response = await self._client.get(
                f"{self._settings.base_url}/models", headers=self._headers()
            )
        except httpx.HTTPError as exc:
            raise UpstreamError(f"upstream request failed: {exc}", cause=exc) from exc

        raw = response.content
        try:
            candidate = orjson.loads(raw) if raw else None
            parsed = candidate if isinstance(candidate, dict) else None
        except orjson.JSONDecodeError:
            parsed = None
        return UpstreamResponse(
            status_code=response.status_code,
            payload=parsed,
            raw=raw,
            headers=dict(response.headers),
        )

    async def _answers_without_a_model_list(self) -> bool:
        """Whether a server that 404s on ``/models`` is up all the same.

        Some OpenAI-compatible servers serve ``/v1/embeddings`` or
        ``/v1/chat/completions`` but no model list: Hugging Face's
        text-embeddings-inference and infinity answer ``GET /models`` with 404
        and report themselves at ``/health`` or ``/info`` beside the version
        path. A 404 is also what a base URL missing its ``/v1`` gets, which the
        hint is for, so this only says "reachable" when one of those health
        routes answers 200; anything else keeps the hint.
        """
        base = self._settings.base_url.rstrip("/")
        root = re.sub(r"/v\d+[a-z0-9]*$", "", base)
        for path in ("/health", "/info"):
            try:
                response = await self._client.get(f"{root}{path}", headers=self._headers())
            except httpx.HTTPError:
                continue
            if response.status_code == 200:
                return True
        return False

    async def _lists_without_the_key(self) -> bool:
        """Whether ``/models`` answers with models to a request carrying no key.

        Many hosted services publish their list, and then a successful test says
        nothing about the stored key. Asked only when there is a key; any
        failure means "not shown to be public" and changes nothing.
        """
        key = self._settings.api_key.get_secret_value()
        if not key:
            return False
        headers = {
            name: value
            for name, value in self._headers().items()
            if name.lower() not in ("authorization", "x-api-key", "api-key", "cookie")
            and key not in value
        }
        try:
            request = self._client.build_request(
                "GET", f"{self._settings.base_url}/models", headers=headers
            )
            # A cookie set by the keyed answer would authenticate this one.
            request.headers.pop("cookie", None)
            response = await self._client.send(request)
            if response.status_code >= 400:
                return False
            body = orjson.loads(response.content)
        except Exception:
            return False
        return isinstance(body, dict) and isinstance(body.get("data"), list) and bool(body["data"])

    async def default_probe(self) -> ProbeResult:
        """The original connection test: does ``GET /models`` answer.

        Right for an OpenAI-compatible counterparty, which is what every
        provider used to be assumed to be — and the fallback for a plugin
        that says nothing about how to test itself, so a third-party plugin
        written before ``probe()`` existed keeps testing exactly as before.
        """
        try:
            result = await self.list_models()
        except Exception as exc:
            return ProbeResult(ok=False, detail=f"could not reach {self.base_url}: {exc}")

        if result.status_code >= 400:
            hint = ""
            if result.status_code in (401, 403):
                hint = " — check the API key"
            elif result.status_code == 404:
                if await self._answers_without_a_model_list():
                    return ProbeResult(
                        ok=True,
                        status_code=result.status_code,
                        detail=(
                            "reachable, but this server does not list its models at "
                            "/models: add its models by hand"
                        ),
                    )
                hint = " — check the base URL includes the version path, e.g. /v1"
            return ProbeResult(
                ok=False,
                status_code=result.status_code,
                detail=f"the provider answered {result.status_code}{hint}",
            )

        ids = [
            entry.get("id")
            for entry in (result.payload or {}).get("data", [])
            if isinstance(entry, dict) and isinstance(entry.get("id"), str)
        ]
        detail = f"reachable; the provider offers {len(ids)} model(s)"
        if await self._lists_without_the_key():
            detail += ". The list is public, so the key was not checked"
        return ProbeResult(
            ok=True,
            status_code=result.status_code,
            detail=detail,
            model_count=len(ids),
            sample=tuple(entry for entry in ids[:5] if entry),
        )

    async def probe(self, client: httpx.AsyncClient) -> ProbeResult:
        """Check the row works, deferring to the plugin's own idea of how.

        ``client`` is the same throwaway client this ``OpenAICompatibleUpstream``
        was built with (``ProviderRegistry.build_probe``) — handed through
        rather than reached via a private attribute, for a plugin whose probe
        is not one of the JSON calls this class already knows how to make.
        """
        probe_fn = getattr(self._plugin, "probe", None)
        if callable(probe_fn):
            result: ProbeResult = await probe_fn(self, client)
            return result
        return await self.default_probe()

    async def chat_completion(
        self, payload: Mapping[str, Any], *, request_id: str | None = None
    ) -> UpstreamResponse:
        """Non-streaming completion."""
        return await self.post_json("/chat/completions", payload, request_id=request_id)

    async def responses(
        self, payload: Mapping[str, Any], *, request_id: str | None = None
    ) -> UpstreamResponse:
        """Non-streaming Responses call."""
        return await self.post_json("/responses", payload, request_id=request_id)

    async def messages(
        self, payload: Mapping[str, Any], *, request_id: str | None = None
    ) -> UpstreamResponse:
        """Non-streaming Anthropic Messages call."""
        return await self.post_json(
            "/messages", payload, request_id=request_id, extra_headers=ANTHROPIC_HEADERS
        )

    @asynccontextmanager
    async def stream(
        self,
        path: str,
        payload: Mapping[str, Any],
        *,
        request_id: str | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> AsyncIterator[httpx.Response]:
        """Open a streaming POST against one of the provider's routes.

        A context manager so that the upstream connection is closed on every exit
        path — including the one that matters, where the *client* disconnects and
        the generator consuming this is thrown a CancelledError. Without that, an
        abandoned client leaks a provider connection and keeps paying for tokens
        nobody will read.
        """
        headers = self._headers(request_id=request_id)
        headers["accept"] = "text/event-stream"
        if extra_headers:
            headers.update(extra_headers)
        request = self._client.build_request(
            "POST",
            f"{self._settings.base_url}{path}",
            content=orjson.dumps(payload),
            headers=headers,
        )
        try:
            response = await self._client.send(request, stream=True)
        except httpx.HTTPError as exc:
            raise UpstreamError(f"upstream stream failed to start: {exc}", cause=exc) from exc

        try:
            yield response
        finally:
            await response.aclose()

    def stream_chat_completion(
        self, payload: Mapping[str, Any], *, request_id: str | None = None
    ) -> AbstractAsyncContextManager[httpx.Response]:
        return self.stream("/chat/completions", payload, request_id=request_id)

    def stream_responses(
        self, payload: Mapping[str, Any], *, request_id: str | None = None
    ) -> AbstractAsyncContextManager[httpx.Response]:
        return self.stream("/responses", payload, request_id=request_id)

    def stream_messages(
        self, payload: Mapping[str, Any], *, request_id: str | None = None
    ) -> AbstractAsyncContextManager[httpx.Response]:
        return self.stream(
            "/messages", payload, request_id=request_id, extra_headers=ANTHROPIC_HEADERS
        )
