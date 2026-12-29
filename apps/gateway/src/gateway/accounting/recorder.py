"""Per-request accounting: accumulate while streaming, persist as we go.

The row is created **before** the upstream call and finalised after it, because
the alternative — build everything in memory and insert once at the end — loses
the whole request whenever the client vanishes mid-generation. Mobile clients get
suspended by the OS routinely, so "the client went away" is a normal event, not an
error path.

Two writes therefore matter:

* periodic flushes of the partial assistant text, so a suspended client can
  recover the answer that was already generated and paid for;
* one finalising write with token counts, cost and terminal status.

Each is its own short transaction. A single transaction spanning the life of a
stream would pin a connection for the whole generation and hold back autovacuum
on the busiest table in the schema.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import orjson
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway import metrics
from gateway.accounting.cost import (
    CostBreakdown,
    TokenCounts,
    compute_cost,
    select_price,
)
from gateway.accounting.search_price import SearchQuote, quote_search
from gateway.accounting.tokens import TokenEstimator
from gateway.config import Settings
from gateway.models import (
    ApiSurface,
    BillingMode,
    CostSource,
    ModelDef,
    UsageRecord,
    UsageSource,
    UsageStatus,
)
from gateway.protocols import REASONING_FIELDS, reader_for
from gateway.quota import QuotaAmounts
from gateway.sse.events import SSEEvent
from gateway.types import utcnow

if TYPE_CHECKING:
    from gateway.plugins.base import ProviderPlugin, ServedBy

logger = logging.getLogger(__name__)


def _plugins() -> Any:
    """The plugin registry, imported on first use.

    Deferred because the dependency runs both ways: a plugin returns
    `TokenCounts`, which lives in this package, so importing the registry at
    module scope closes a cycle through `gateway.accounting.__init__`. One
    function call on construction is cheaper than restructuring two packages to
    avoid it.
    """
    from gateway.plugins import registry

    return registry


@dataclass(slots=True)
class ChoiceAccumulator:
    """Reassembles one choice's output from its deltas."""

    content: list[str] = field(default_factory=list)
    # Tool call arguments arrive as fragments keyed by index, exactly like text.
    tool_calls: dict[int, dict[str, Any]] = field(default_factory=dict)
    finish_reason: str | None = None
    # Reasoning the model streamed. Kept apart from `content` because it is not
    # transcript text, but it is output the provider bills, so an estimate that
    # leaves it out under-counts an abandoned stream of a reasoning model.
    reasoning: list[str] = field(default_factory=list)

    def text(self) -> str:
        return "".join(self.content)

    def observe_delta(self, delta: dict[str, Any]) -> None:
        if (piece := delta.get("content")) and isinstance(piece, str):
            self.content.append(piece)
        for reasoning_field in REASONING_FIELDS:
            if (thought := delta.get(reasoning_field)) and isinstance(thought, str):
                self.reasoning.append(thought)
        # Some providers use `refusal` for safety declines; it is still output.
        if (refusal := delta.get("refusal")) and isinstance(refusal, str):
            self.content.append(refusal)

        for call in delta.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            index = call.get("index")
            if not isinstance(index, int):
                continue
            slot = self.tool_calls.setdefault(index, {"id": None, "name": None, "arguments": ""})
            if call_id := call.get("id"):
                slot["id"] = call_id
            function = call.get("function") or {}
            if isinstance(function, dict):
                if name := function.get("name"):
                    slot["name"] = name
                if (arguments := function.get("arguments")) and isinstance(arguments, str):
                    slot["arguments"] = str(slot["arguments"]) + arguments

    def as_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"content": self.text()}
        if self.tool_calls:
            payload["tool_calls"] = [self.tool_calls[k] for k in sorted(self.tool_calls)]
        if self.finish_reason:
            payload["finish_reason"] = self.finish_reason
        return payload


@dataclass(slots=True)
class RequestContext:
    """Immutable facts about the request being accounted for."""

    request_id: str
    model_name: str
    currency: str
    streamed: bool
    user_id: uuid.UUID | None = None
    group_id: uuid.UUID | None = None
    api_key_id: uuid.UUID | None = None
    model_id: uuid.UUID | None = None
    #: The provider that serves this request, recorded on the row so a provider's
    #: quota keeps its history when a model is repointed or deleted.
    provider_id: uuid.UUID | None = None
    #: The alias the caller named, when they named one (ADR 0101). `model_name`
    #: is always the model that served the request, because billing follows the
    #: target; this is the name they typed, kept so a report can say "via fast"
    #: and so the row still reads correctly after the alias is retargeted.
    requested_model: str | None = None
    #: Which try this is, for an alias with several targets (issue P1); null for
    #: a direct call and for an alias with one target.
    route_attempt: int | None = None
    # Locally counted prompt size, used for the pre-call reservation and as the
    # fallback when the upstream never reports usage.
    estimated_prompt_tokens: int = 0
    #: Characters sent to be spoken (speech only): a billed quantity known
    #: before the call, since the reply is audio and reports nothing.
    characters: int = 0
    #: What admission reserved in the quota counters for this request, or None
    #: when it reserved nothing. Written to the row so the reservation is a
    #: recorded fact: it is what quota health separates from drift, and what the
    #: stale-row sweep releases.
    reserved: QuotaAmounts | None = None
    redaction_engine: str | None = None
    redacted_entity_count: int = 0
    #: Which scoped rule tightened this request (ADR 0038). Recorded per request
    #: because the rules table is mutable: an edited rule cannot answer "why was
    #: this one redacted" six weeks later, and that is the question asked.
    redaction_scope: str | None = None
    redaction_rule_id: uuid.UUID | None = None
    #: The redaction log entry (no values, no offsets), written with the row.
    redaction_detail: dict[str, Any] | None = None
    #: Which endpoint served the request. Selects how response frames are read
    #: — the surfaces disagree about where usage lives and what its keys mean.
    surface: ApiSurface = ApiSurface.CHAT_COMPLETIONS
    #: Which plugin carries this counterparty's quirks (ADR 0032), from
    #: `providers.plugin`. Passed as a plain string rather than read off
    #: `model.provider` here: finalisation runs in its own session, where
    #: touching a relationship on a model loaded elsewhere is a lazy load on a
    #: detached instance. Null resolves to the generic OpenAI-compatible
    #: behaviour, which reports no cost of its own.
    plugin: str | None = None
    #: Whose figure is the charge, from `providers.billing_mode` (ADR 0032).
    billing_mode: str = "own_prices"
    #: Served by the caller's own provider and key (BYOK). Written to the row
    #: and nothing else: no quota counts it except one the caller put on that
    #: provider or model, and no group or administrator report adds it up (see
    #: `UsageRecord.byok`).
    byok: bool = False
    #: The caller's own label for the request (`x-pystino-tag`), already
    #: validated by `clean_tag`.
    tag: str | None = None
    #: The provider's name, for the metrics label only (never written to the
    #: row, which has `model_id`). A plain string for the same reason as
    #: `plugin`: finalisation runs in its own session.
    provider_name: str = ""


if TYPE_CHECKING:
    from gateway.fx import FXService


@dataclass(frozen=True, slots=True)
class _Charge:
    """One request's cost, as `RequestAccounting._charge_for` worked it out."""

    price: Any
    breakdown: CostBreakdown
    native_total: Decimal | None
    native_currency: str | None
    fx_rate_used: Decimal | None
    reported: Any
    computed: Decimal
    charged: Decimal
    charged_currency: str
    cost_source: CostSource
    search: SearchQuote


def _clean_id(value: Any) -> str | None:
    """A provider's id as a short non-empty string, or None."""
    if isinstance(value, str) and (value := value.strip()):
        return value[:255]
    return None


class RequestAccounting:
    """Owns one usage row from creation to finalisation."""

    def __init__(
        self,
        *,
        context: RequestContext,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        estimator: TokenEstimator,
        model: ModelDef | None = None,
        fx: FXService | None = None,
        started_at: datetime | None = None,
    ) -> None:
        # The FX service (ADR 0054), when the deployment has one wired: a price
        # in a foreign currency is converted to the billing currency at settle
        # time, and the native figure rides beside it on the usage row.
        self._fx = fx
        self._ctx = context
        self._reader = reader_for(context.surface)
        self._session_factory = session_factory
        self._settings = settings
        self._estimator = estimator
        self._model = model
        # Resolved once, not per frame. An unknown name is a configuration error
        # that should have been caught when the provider was saved; here it must
        # not lose a usage row, so it degrades to generic and says so loudly.
        try:
            self._plugin = _plugins().resolve(context.plugin)
        except _plugins().UnknownPluginError:
            logger.error(
                "provider plugin %r is not installed; recording this request with the "
                "generic reader, which reports no cost and no serving endpoint",
                context.plugin,
            )
            self._plugin = _plugins().resolve(None)

        self.record_id: uuid.UUID | None = None
        self._choices: dict[int, ChoiceAccumulator] = {}
        self._upstream_usage: dict[str, Any] | None = None
        #: A counterparty's charge when it sits beside `usage` rather than in it
        #: (Melious's `billing_cost`). Kept apart because a stream can send it
        #: on a different frame, and handed to the plugin merged under that key.
        self._upstream_billing_cost: dict[str, Any] | None = None
        #: A counterparty's charge as a bare number beside `usage` (Eden AI's
        #: top-level `cost`), for a plugin that says it does that. It can arrive
        #: on the last stream chunk or the whole body; the latest figure wins.
        self._upstream_cost_beside_usage: Any = None
        # llama.cpp's own count of prompt tokens it did not re-evaluate, from the
        # `timings` object it sends beside `usage` (see `_with_timings`).
        self._timings_cache_n = 0
        # What the provider says actually served this request. A router with
        # model fallback can substitute a different model, and the request no
        # longer describes the answer (ADR 0028).
        self._upstream_model: str | None = None
        self._upstream_provider: str | None = None
        #: The provider's own id for the call (see `UsageRecord.provider_request_id`).
        self._provider_request_id: str | None = None
        # The sweep finalises a row long after it began: the latency and the
        # price in force are the request's own, not the sweeper's.
        self._started_at = started_at or utcnow()
        self._first_token_at: datetime | None = None
        #: Set by the image route, which counts pictures rather than tokens.
        self._images = 0
        # Set by `observe_redaction` when the *response* was the redacted half.
        self._redaction_observed = False
        self._image_size: str | None = None
        self._image_megapixels: Decimal | None = None
        #: Seconds of audio and where the figure came from; set by the
        #: transcription route, which meters time rather than tokens.
        self._audio_seconds = Decimal(0)
        self._audio_source: str | None = None
        #: Calls this gateway made to a search backend of its own, and the
        #: labels for them. Held here rather than on ``TokenCounts`` on
        #: purpose: that structure is multiplied by a per-token rate, and a
        #: search is priced per request from its backend's own `SearchPrice`
        #: (`_price_own_searches`), not from the model's price row.
        self._own_searches = 0
        self._own_search_backend: str | None = None
        self._own_search_tier: str | None = None

        self._flushed_chars = 0
        self._last_flush_at = self._started_at
        self._finalised = False
        self._last_actuals = QuotaAmounts()
        self._charge_cache: tuple[TokenCounts, _Charge] | None = None

    @property
    def byok(self) -> bool:
        """Whether the caller's own provider serves this request (billed to nobody)."""
        return self._ctx.byok

    async def note_upstream_refusal(
        self, status_code: int, content: Any, message: str | None
    ) -> None:
        """Mark the provider out of credit if this refusal says so (see provider_credit).

        Observation only: never raises and never changes the answer. Skipped for a
        caller's own provider, which no alias can name and whose owner pays it.
        """
        provider_id = self._ctx.provider_id
        if provider_id is None or self._ctx.byok:
            return
        from gateway import provider_credit

        if not provider_credit.is_billing_refusal(
            status_code, content, message, plugin=self._ctx.plugin
        ):
            return
        try:
            await provider_credit.mark(self._session_factory, provider_id)
        except Exception:
            logger.exception("could not mark provider %s out of credit", provider_id)

    @property
    def request_id(self) -> str:
        """The id this request is logged and traced under."""
        return self._ctx.request_id

    # -- lifecycle ---------------------------------------------------------

    async def begin(self) -> uuid.UUID | None:
        """Insert the in-progress row. Call before touching the upstream.

        Returns ``None`` on an unmetered deployment
        (``GATEWAY_ACCOUNTING__ENABLED=false``), which is the one place that
        switch is read on the request path. Everything downstream already
        tolerates a missing ``record_id`` because a row can fail to insert;
        here it is simply never attempted.
        """
        if not self._settings.accounting.enabled:
            return None

        record = UsageRecord(
            request_id=self._ctx.request_id,
            status=UsageStatus.IN_PROGRESS,
            user_id=self._ctx.user_id,
            group_id=self._ctx.group_id,
            api_key_id=self._ctx.api_key_id,
            model_id=self._ctx.model_id,
            provider_id=self._ctx.provider_id,
            model_name=self._ctx.model_name,
            requested_model=self._ctx.requested_model,
            route_attempt=self._ctx.route_attempt,
            byok=self._ctx.byok,
            tag=self._ctx.tag,
            streamed=self._ctx.streamed,
            api_surface=self._ctx.surface,
            currency=self._ctx.currency,
            usage_source=UsageSource.UNAVAILABLE,
            cost=Decimal(0),
            redaction_engine=self._ctx.redaction_engine,
            redacted_entity_count=self._ctx.redacted_entity_count,
            redaction_scope=self._ctx.redaction_scope,
            redaction_rule_id=self._ctx.redaction_rule_id,
            redaction_detail=self._ctx.redaction_detail,
            estimated_prompt_tokens=self._ctx.estimated_prompt_tokens,
            **self._reserved_columns(),
        )
        async with self._session_factory() as session:
            session.add(record)
            await session.commit()
        self.record_id = record.id
        return record.id

    def _reserved_columns(self) -> dict[str, Any]:
        held = self._ctx.reserved
        if held is None:
            return {}
        return {
            "reserved_tokens": int(held.tokens),
            "reserved_cost": held.cost,
            "reserved_own_searches": int(held.own_search_requests),
        }

    # -- observation (synchronous, runs inline between tokens) -------------

    def observe_event(self, event: SSEEvent) -> None:
        """Accumulate one streamed event. Must stay cheap and non-blocking."""
        if event.is_done() or event.is_comment_only():
            return
        payload = event.json()
        if not isinstance(payload, dict):
            return
        self.observe_payload(payload)

    @property
    def plugin(self) -> ProviderPlugin:
        """The counterparty's plugin, for a caller holding facts we cannot see.

        A streaming route has the response headers and the recorder does not:
        frames carry no headers, so the route asks the plugin and hands back the
        answer rather than the recorder growing a second way in.
        """
        plugin: ProviderPlugin = self._plugin
        return plugin

    def observe_served_by(self, served: ServedBy | None) -> None:
        """Record the endpoint that ran the request, first answer wins.

        First wins because a stream repeats it, and the first is the one nothing
        downstream can have rewritten.
        """
        if served is None:
            return
        if self._upstream_provider is None and served.endpoint:
            self._upstream_provider = served.endpoint[:128]
        # Only as a fallback: the body's `model` is the better source where it
        # exists, and is already read above.
        if self._upstream_model is None and served.model:
            self._upstream_model = served.model[:255]

    def observe_payload(
        self, payload: dict[str, Any], *, headers: Mapping[str, str] | None = None
    ) -> None:
        """Accumulate one response frame, in whatever shape this surface uses.

        ``headers`` is optional because streamed frames arrive without them; the
        route passes the response's headers on the first call it makes.
        """
        if self._first_token_at is None:
            self._first_token_at = utcnow()

        if (frame := self._reader.frame(payload)) is not None:
            if isinstance(usage := frame.get("usage"), dict):
                if self._reader.accumulates_usage:
                    # Anthropic sends the input count on one frame and the
                    # output count on another. Merged key by key, later
                    # non-null wins — replacing would discard whichever half
                    # arrived first.
                    merged = dict(self._upstream_usage or {})
                    merged.update({k: v for k, v in usage.items() if v is not None})
                    self._upstream_usage = merged
                else:
                    # One terminal usage frame carrying complete totals; a
                    # provider that sends running totals is believed at its
                    # final word.
                    # A copy: the response body this came from is scrubbed of
                    # the counterparty's cost before it is sent, and the ledger
                    # still has to read it.
                    self._upstream_usage = dict(usage)

            # First wins, as for the model: a stream repeats the id on every chunk.
            if self._provider_request_id is None:
                self._provider_request_id = _clean_id(frame.get("id"))

            if getattr(self._plugin, "cost_beside_usage", False):
                beside = frame.get("cost")
                if isinstance(beside, int | float | str) and not isinstance(beside, bool):
                    self._upstream_cost_beside_usage = beside

            if isinstance(billing_cost := frame.get("billing_cost"), dict):
                self._upstream_billing_cost = dict(billing_cost)

            if isinstance(timings := frame.get("timings"), dict):
                cache_n = timings.get("cache_n")
                if isinstance(cache_n, int) and not isinstance(cache_n, bool) and cache_n > 0:
                    self._timings_cache_n = cache_n

            # Captured before the rename stage rewrites `model` to our
            # client-facing name on the way out. First frame wins: a stream
            # repeats it, and the first is the one nothing downstream can have
            # touched.
            if self._upstream_model is None and isinstance(served := frame.get("model"), str):
                self._upstream_model = served

        # Which endpoint actually ran this. Asked of the plugin rather than
        # guessed at, because counterparties disagree about where they put it:
        # one names it in the body, and the reference router names it *only* in a
        # response header — which is why this column was null for every request
        # through it until ADR 0032.
        self.observe_served_by(self._plugin.read_served_by(payload, headers or {}))

        # Speech answers with audio, so what a counterparty says about the
        # request is in headers only. Optional on a plugin, as
        # `cost_beside_usage` is.
        read_speech = getattr(self._plugin, "read_speech_headers", None)
        if headers and read_speech and self._ctx.surface is ApiSurface.SPEECH:
            cost, endpoint = read_speech(headers)
            if cost is not None:
                self._upstream_cost_beside_usage = cost
            if endpoint:
                from gateway.plugins.base import ServedBy

                self.observe_served_by(ServedBy(endpoint=endpoint))

        # A body with no id (embeddings on some providers, a stream whose first
        # frame is a keepalive) may still carry one in a header. `x-request-id`
        # is skipped when it is only our own id echoed back: that would "match"
        # every row and prove nothing against a bill.
        if self._provider_request_id is None and headers:
            lowered = {k.lower(): v for k, v in headers.items()}
            for name in ("request-id", "x-request-id"):
                found = _clean_id(lowered.get(name))
                if found and found != self.request_id:
                    self._provider_request_id = found
                    break

        for index, delta in self._reader.deltas(payload):
            slot = self._choices.setdefault(index, ChoiceAccumulator())
            if reason := delta.get("__finish_reason__"):
                slot.finish_reason = str(reason)
                continue
            slot.observe_delta(delta)

    def observe_redaction(
        self,
        *,
        engine: str | None,
        entity_count: int = 0,
        scope: str | None = None,
        rule_id: uuid.UUID | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Redaction facts discovered *after* the row was created.

        Every other surface redacts the request, so the engine, the count and
        the rule are known before `begin` writes the row. The OCR surface
        redacts the **response** — the document as text is where a scanned
        identity card becomes searchable — and that only happens once the
        document has been read. Recorded here and written by `finalise`,
        because a row reporting "0 entities redacted" for a request that had
        forty replaced is worse than one reporting nothing at all.
        """
        self._ctx.redaction_engine = engine
        self._ctx.redacted_entity_count = max(0, entity_count)
        self._ctx.redaction_scope = scope
        self._ctx.redaction_rule_id = rule_id
        self._ctx.redaction_detail = detail
        self._redaction_observed = True

    def observe_images(
        self, count: int, size: str | None, megapixels: Decimal | None = None
    ) -> None:
        """How many pictures came back, and at what size.

        ``megapixels`` is the size of one picture as the provider *measured* it,
        where it says (Cortecs ``usage.out_images_mpx``). It outranks the size,
        which Cortecs echoes from the request while delivering a smaller image.

        Separate from usage because the models that charge per image are
        exactly the ones that report no usage at all.
        """
        self._images = max(0, count)
        self._image_size = size
        self._image_megapixels = megapixels

    def observe_audio(self, seconds: Decimal | float, source: str) -> None:
        """How many seconds of audio were transcribed, and who said so.

        ``source`` is ``upstream`` (the provider reported a duration),
        ``measured`` (read from the file's own header) or ``estimated`` (only
        its size was known). Recorded with the figure so a report can tell an
        exact duration from a guess.
        """
        self._audio_seconds = max(Decimal(0), Decimal(str(seconds)))
        self._audio_source = source

    def observe_own_search(
        self, count: int = 1, *, backend: str | None = None, tier: str | None = None
    ) -> None:
        """One or more calls we made to our own search backend.

        Accumulates, because a request may search more than once, and is
        recorded on **every** outcome — including one where the upstream then
        failed. The searches were spent whether or not the completion arrived,
        and a ceiling that forgave them would be raisable by making the model
        fail.

        The labels are facts about the backend, not about the money: first
        answer wins, and a *different* backend arriving later is logged rather
        than overwritten. One row carries one backend; a request that genuinely
        fanned out across two needs a child table, and the day that happens
        should be findable in a log rather than inferred from a column that
        quietly names only the first of them.
        """
        if count > 0:
            self._own_searches += count
        if backend is not None:
            if self._own_search_backend is None:
                self._own_search_backend = backend[:32]
            elif self._own_search_backend != backend[:32]:
                logger.warning(
                    "request %s searched two backends (%s then %s); the row records "
                    "only the first, so its label is now incomplete",
                    self._ctx.request_id,
                    self._own_search_backend,
                    backend,
                )
        if tier is not None and self._own_search_tier is None:
            self._own_search_tier = tier[:64]

    async def _price_own_searches(self) -> SearchQuote:
        """The searches this request ran, priced; unpriced when nothing says otherwise.

        A failure to read the price must not lose the usage record, so it is
        logged and the searches are recorded unpriced, which reports show.
        """
        backend = self._own_search_backend
        if self._own_searches <= 0 or backend is None:
            return SearchQuote.unpriced()
        try:
            async with self._session_factory() as session:
                return await quote_search(
                    session,
                    fx=self._fx,
                    backend=backend,
                    tier=self._own_search_tier,
                    count=self._own_searches,
                    billing_currency=self._ctx.currency,
                    at=self._started_at,
                )
        except Exception:
            logger.error("pricing the %s searches failed", backend, exc_info=True)
            return SearchQuote.unpriced()

    # -- persistence -------------------------------------------------------

    def assistant_text(self) -> str | None:
        """The accumulated output, as text when there is one plain choice.

        Anything richer — several choices, or tool calls — is stored as JSON so
        that nothing is lost. A transcript that silently keeps only the first
        choice would be worse than one that is occasionally a JSON blob.
        """
        if not self._choices:
            return None
        if len(self._choices) == 1:
            only = next(iter(self._choices.values()))
            if not only.tool_calls:
                return only.text() or None
        payload = {str(index): slot.as_payload() for index, slot in sorted(self._choices.items())}
        return orjson.dumps(payload).decode()

    def _pending_chars(self) -> int:
        return sum(len(part) for slot in self._choices.values() for part in slot.content)

    async def maybe_flush(self) -> None:
        """Persist partial output if enough has accrued since the last flush."""
        if not self._settings.persist_transcripts or self.record_id is None:
            return
        pending = self._pending_chars()
        if pending == self._flushed_chars:
            return
        elapsed = (utcnow() - self._last_flush_at).total_seconds()
        if (
            pending - self._flushed_chars < self._settings.transcript_flush_chars
            and elapsed < self._settings.transcript_flush_seconds
        ):
            return
        await self.flush()

    async def flush(self) -> None:
        if self.record_id is None:
            return
        text = self.assistant_text()
        try:
            async with self._session_factory() as session:
                await session.execute(
                    update(UsageRecord)
                    .where(UsageRecord.id == self.record_id)
                    .values(assistant_text=text, updated_at=utcnow())
                )
                await session.commit()
        except Exception:
            # A failed transcript flush must never break the stream the user is
            # reading. The finalising write will try again.
            logger.warning("transcript flush failed", exc_info=True)
            return
        self._flushed_chars = self._pending_chars()
        self._last_flush_at = utcnow()

    # -- finalisation ------------------------------------------------------

    def _with_timings(self, counts: TokenCounts) -> TokenCounts:
        """Read llama.cpp's ``timings.cache_n`` as the cached prompt tokens.

        llama.cpp reports how much of the prompt it reused from its slot cache
        only in ``timings`` (beside ``usage``), never in ``usage``. Used only
        when ``usage`` itself reports no cache read, so a server that does
        report one (vLLM, SGLang with ``--enable-cache-report``) is never
        overridden, and clamped to the prompt like every other cache slice.
        Reused tokens are part of llama.cpp's ``prompt_tokens``, the OpenAI
        convention, so nothing is added to the prompt.
        """
        if self._timings_cache_n and not counts.cached_prompt and counts.prompt:
            cached = min(self._timings_cache_n, counts.prompt - counts.cache_write)
            return replace(counts, cached_prompt=max(0, cached))
        return counts

    def resolve_counts(self, *, failed: bool = False) -> tuple[TokenCounts, UsageSource]:
        """Best available token counts, and an honest label for their provenance."""
        if self._audio_seconds:
            # Transcription: the billable quantity is the duration the route
            # observed. A model priced per token instead (gpt-4o-transcribe
            # reports token usage) is billed on those, and `compute_cost` charges
            # each unit only where the price has a rate for it, so a reply that
            # carries both is not charged twice for one rate. Only a duration the
            # *provider* reported is exact: one read from the file's header or
            # guessed from its size came from the caller's bytes, and the row
            # says so (`audio_seconds_source` has which).
            counts = self._reader.counts(self._upstream_usage) if self._upstream_usage else None
            label = (
                UsageSource.UPSTREAM_EXACT
                if self._audio_source == "upstream"
                else UsageSource.ESTIMATED
            )
            return self._with_units(counts or TokenCounts()), label

        if self._upstream_usage:
            counts = self._with_timings(self._reader.counts(self._upstream_usage))
            # `total` is tokens, and on the OCR surface there are none: the
            # counterparty reports `pages_processed` and charges by it. Testing
            # tokens alone sent a perfectly exact page count down the estimation
            # path, where `_with_units` then dropped it and the request recorded
            # a cost of zero — found by the first ocr surface test.
            if counts.total or counts.pages or counts.searches:
                return self._with_units(counts), UsageSource.UPSTREAM_EXACT

        # No usable usage frame. Estimate rather than record zero.
        completion_text = "".join(part for slot in self._choices.values() for part in slot.content)
        completion = self._estimator.count_text(completion_text)
        for slot in self._choices.values():
            completion += self._estimator.count_text("".join(slot.reasoning))
        for slot in self._choices.values():
            for call in slot.tool_calls.values():
                completion += self._estimator.count_text(str(call.get("arguments") or ""))
                completion += self._estimator.count_text(str(call.get("name") or ""))

        if self._images and not completion:
            # An image request that reported no usage. The picture count came
            # from the response and is exact, and it is what the model is
            # billed on — so the row is `upstream_exact`, with zero tokens
            # rather than an estimate of a quantity nobody charges for.
            return self._with_units(TokenCounts()), UsageSource.UPSTREAM_EXACT

        if failed and not completion:
            # The upstream refused before generating anything, and reported no
            # usage. Nothing was consumed, so nothing is charged — estimating the
            # prompt here would bill a caller for the provider's failure, and
            # Cortecs is explicit that you pay only for a successful request.
            # A failure *after* partial output still estimates: those tokens were
            # really generated.
            return TokenCounts(), UsageSource.UNAVAILABLE

        if not completion and not self._ctx.estimated_prompt_tokens and not self._ctx.characters:
            return TokenCounts(), UsageSource.UNAVAILABLE

        return (
            self._with_units(
                TokenCounts(prompt=self._ctx.estimated_prompt_tokens, completion=completion)
            ),
            UsageSource.ESTIMATED,
        )

    def _with_units(self, counts: TokenCounts) -> TokenCounts:
        """Add the picture count, which only this object knows.

        Every other billable unit — pages, searches — arrives inside the
        counterparty's own usage frame and is already on *counts*. Images are
        the exception: they are counted from the response by the recorder.

        ``replace`` rather than a field-by-field rebuild, and that is the whole
        change. This function used to list the fields it knew about, so every
        new unit added to ``TokenCounts`` was silently dropped here — which is
        exactly how a page-counted request first recorded a cost of zero, and
        would have been how a searched request recorded one too. A copy that
        cannot forget a field is worth more than a fast path that can.
        """
        return replace(
            counts,
            images=self._images or counts.images,
            image_size=self._image_size or counts.image_size,
            image_megapixels=self._image_megapixels or counts.image_megapixels,
            audio_seconds=self._audio_seconds or counts.audio_seconds,
            characters=self._ctx.characters,
        )

    def _was_substituted(self) -> bool:
        """Whether the provider served a model other than the one we asked for.

        Compared against the *upstream* name we sent, which is the only
        meaningful comparison: our client-facing name differs from the
        provider's by design on every single request.
        """
        if self._upstream_model is None or self._model is None:
            return False
        return self._upstream_model != self._model.upstream_model

    def finish_reason(self) -> str | None:
        for slot in self._choices.values():
            if slot.finish_reason:
                return slot.finish_reason
        return None

    def _observe_metrics(
        self,
        status: UsageStatus,
        counts: TokenCounts | None,
        charged: Decimal | None,
        currency: str | None,
        ttfb_ms: int | None,
    ) -> None:
        """Say what this request came to, to /metrics (gateway/metrics.py).

        Here because every route, streamed or not, and every outcome ends in
        ``finalise``: one place sees the status, the tokens and the charge.
        Never raises: a monitoring fault must not lose a ledger row.
        """
        try:
            metrics.finished_request(
                surface=str(self._ctx.surface),
                provider=self._ctx.provider_name,
                model=self._ctx.model_name,
                status=str(status),
                duration_seconds=(utcnow() - self._started_at).total_seconds(),
                # Only a stream has a first token: a non-streamed route observes its
                # whole body once, which would put full latencies in the histogram.
                ttfb_seconds=(
                    ttfb_ms / 1000 if ttfb_ms is not None and self._ctx.streamed else None
                ),
                byok=self._ctx.byok,
                prompt=counts.prompt if counts else 0,
                completion=counts.completion if counts else 0,
                cached_read=counts.cached_prompt if counts else 0,
                cache_write=counts.cache_write if counts else 0,
                pages=counts.pages if counts else 0,
                cost=float(charged) if charged is not None else None,
                currency=currency or "",
                searches=self._own_searches,
                search_backend=self._own_search_backend,
            )
        except Exception:
            logger.debug("could not record request metrics", exc_info=True)

    async def _charge_for(self, counts: TokenCounts) -> _Charge:
        """What this request costs, from the counts and the prices in force.

        One computation for both readers: the ledger row written at settle time
        and the figure reported to the caller on the response (`quote`). Cached
        per counts, so a stream's final frame and its settle agree to the digit
        even when the FX rate moves between them.
        """
        if self._charge_cache is not None and self._charge_cache[0] == counts:
            return self._charge_cache[1]
        price = None
        breakdown = CostBreakdown.zero(self._ctx.currency)
        native_total: Decimal | None = None
        native_currency: str | None = None
        fx_rate_used: Decimal | None = None
        if self._model is not None:
            price = select_price(list(self._model.prices), at=self._started_at)
            try:
                # Native arithmetic: the price's own currency decides the
                # breakdown (ADR 0054). USD-priced models compute in USD.
                breakdown = compute_cost(counts, price, fallback_currency=self._ctx.currency)
                native_total = breakdown.total
                native_currency = breakdown.currency
                if breakdown.currency.upper() != self._ctx.currency.upper():
                    # A decision and an aggregate in the billing currency need
                    # the day's rate. No rate (API down and nothing stored)
                    # leaves the request unbilled rather than billed at a
                    # guessed rate — visible in reporting as zero-cost, which
                    # is at least an honest zero.
                    rate = (
                        await self._fx.rate(native_currency, self._ctx.currency)
                        if self._fx is not None
                        else None
                    )
                    if rate is None:
                        logger.error(
                            "model %s is priced in %s but no %s->%s rate is available; "
                            "recording the usage unbilled",
                            self._ctx.model_name,
                            native_currency,
                            native_currency,
                            self._ctx.currency,
                        )
                        price = None
                        breakdown = CostBreakdown.zero(self._ctx.currency)
                        native_total = None
                        native_currency = None
                    else:
                        fx_rate_used = rate.rate
                        breakdown = breakdown.scaled(rate.rate, self._ctx.currency)
            except Exception:
                # A misconfigured price must not lose the usage record. Cost stays
                # zero, price_id stays null, and the anomaly is visible in
                # reporting rather than swallowed.
                logger.error(
                    "cost computation failed for model %s", self._ctx.model_name, exc_info=True
                )
                price = None

        # What the counterparty said it cost. Deliberately outside the try above:
        # a failure to price locally must not also discard their figure, which is
        # the one number still available when our own price row is the thing that
        # is broken.
        reported_source = self._upstream_usage
        if self._upstream_billing_cost is not None:
            reported_source = {
                **(reported_source or {}),
                "billing_cost": self._upstream_billing_cost,
            }
        if self._upstream_cost_beside_usage is not None:
            reported_source = {
                **(reported_source or {}),
                "cost_beside_usage": self._upstream_cost_beside_usage,
            }
        reported = self._plugin.read_reported_cost(reported_source)

        # Both figures are recorded in either mode, so a divergence is always
        # reconstructable (ADR 0032 decision 6). Only which one becomes `cost`
        # depends on the mode.
        computed = breakdown.total
        charged, charged_currency, cost_source = computed, breakdown.currency, CostSource.OWN_PRICES
        if self._ctx.billing_mode == BillingMode.PROVIDER_REPORTED:
            # A reported charge in a foreign currency converts at the day's rate
            # (ADR 0054), whatever currency our own price is in: at the rate
            # already read when that is the same one.
            reported_native_currency = reported.currency if reported else None
            same_as_ours = (
                reported_native_currency is not None
                and native_currency is not None
                and reported_native_currency.upper() == native_currency.upper()
            )
            rate_for_reported = fx_rate_used if same_as_ours else None
            if (
                reported is not None
                and reported.authoritative
                and reported_native_currency is not None
                and reported_native_currency.upper() != self._ctx.currency.upper()
                and rate_for_reported is None
            ):
                fx = (
                    await self._fx.rate(reported_native_currency, self._ctx.currency)
                    if self._fx is not None
                    else None
                )
                rate_for_reported = fx.rate if fx else None
            billable = (
                reported is not None
                and reported.authoritative
                and (
                    reported_native_currency is None
                    or rate_for_reported is not None
                    or reported_native_currency.upper() == self._ctx.currency.upper()
                )
            )
            if billable and reported is not None:
                charged = reported.amount
                charged_currency = reported_native_currency or breakdown.currency
                if (
                    charged_currency.upper() != self._ctx.currency.upper()
                    and rate_for_reported is not None
                ):
                    charged = reported.amount * rate_for_reported
                    charged_currency = self._ctx.currency
                    if native_total is None or same_as_ours:
                        # The reported figure is the native one, so that native
                        # times rate is the charge.
                        native_total = reported.amount
                        native_currency = reported_native_currency
                        fx_rate_used = rate_for_reported
                if (
                    native_currency is not None
                    and native_currency.upper() == charged_currency.upper()
                ):
                    # Ours is in the billing currency, or there is no price: the
                    # charge is the native figure, in the one currency the model's
                    # other requests are summed in. A price in a third currency
                    # keeps its own figure, for the same reason.
                    native_total = charged
                cost_source = CostSource.PROVIDER_REPORTED
            else:
                if reported is not None and reported.authoritative:
                    logger.warning(
                        "provider reported %s %s but no %s->%s rate is available; charging "
                        "our own price instead. Recorded as a fallback, named in reports.",
                        reported.amount if reported else None,
                        reported.currency if reported else None,
                        reported.currency if reported else None,
                        self._ctx.currency,
                    )
                # Named rather than silent. A pass-through deployment quietly
                # billing from a price table nobody maintains is exactly the
                # failure this distinction exists to surface, and reports
                # disclose the count.
                cost_source = CostSource.OWN_PRICES_FALLBACK

        # What the searches this gateway ran cost, from the backend's own price
        # (`SearchPrice`). Priced here, at the moment the request started, so a
        # price changed while it ran does not split one request across two rows
        # of the history. Added to whichever figure was billed above: a search
        # is a surcharge on the request, in either billing mode.
        search = await self._price_own_searches()
        if search.price is not None:
            computed += search.billed
            charged += search.billed
            if native_total is None or native_total == 0:
                native_total = search.native
                native_currency = search.native_currency
                fx_rate_used = search.fx_rate
            elif native_currency == search.native_currency:
                native_total += search.native
            else:
                logger.warning(
                    "request %s has a model priced in %s and searches priced in %s; "
                    "the native figure records the model's part only",
                    self._ctx.request_id,
                    native_currency,
                    search.native_currency,
                )

        charge = _Charge(
            price=price,
            breakdown=breakdown,
            native_total=native_total,
            native_currency=native_currency,
            fx_rate_used=fx_rate_used,
            reported=reported,
            computed=computed,
            charged=charged,
            charged_currency=charged_currency,
            cost_source=cost_source,
            search=search,
        )
        self._charge_cache = (counts, charge)
        return charge

    async def quote(self) -> tuple[Decimal, str] | None:
        """What this gateway charges the caller for the request so far, or nothing.

        ``(amount, currency)`` in the billing currency, exactly what the ledger
        row will hold, for the response to report (ADR 0145 amendment). Nothing
        for a request that is not billed to the caller (their own provider key,
        an unmetered deployment) and for one with no price in force and no
        provider-reported charge: "absent" must not read as a free request.
        Only the caller's charge: never the provider's cost, never a margin.
        """
        if not self._settings.accounting.enabled or self._ctx.byok:
            return None
        counts, _ = self.resolve_counts()
        charge = await self._charge_for(counts)
        unpriced = charge.price is None and charge.search.price is None
        if unpriced and charge.cost_source != CostSource.PROVIDER_REPORTED:
            return None
        return charge.charged, charge.charged_currency

    async def finalise(
        self,
        *,
        status: UsageStatus,
        upstream_status: int | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> QuotaAmounts:
        """Write the final row and return the actuals for quota settlement.

        Idempotent: called from both the success path and the disconnect/error
        handlers, and those can overlap.
        """
        if self._finalised:
            return self._last_actuals
        self._finalised = True

        if not self._settings.accounting.enabled:
            # Before `resolve_counts` and the price arithmetic, not after: with
            # no row to write and no reservation to settle — quotas cannot be
            # on, the settings refuse that combination — every figure computed
            # here would be discarded. This is the point of running unmetered.
            self._last_actuals = QuotaAmounts(tokens=Decimal(0), cost=Decimal(0))
            self._observe_metrics(status, None, None, None, None)
            return self._last_actuals

        counts, source = self.resolve_counts(failed=status in (UsageStatus.UPSTREAM_ERROR,))

        charge = await self._charge_for(counts)
        price = charge.price
        native_total, native_currency = charge.native_total, charge.native_currency
        fx_rate_used, reported, computed = charge.fx_rate_used, charge.reported, charge.computed
        charged, charged_currency = charge.charged, charge.charged_currency
        cost_source, search = charge.cost_source, charge.search

        now = utcnow()
        latency_ms = int((now - self._started_at).total_seconds() * 1000)
        ttfb_ms = (
            int((self._first_token_at - self._started_at).total_seconds() * 1000)
            if self._first_token_at is not None
            else None
        )

        actuals = QuotaAmounts(
            requests=Decimal(1),
            tokens=Decimal(counts.total),
            # What the row is charged (ADR 0032), searches included, and not our
            # own arithmetic: the counters are rebuilt from `cost`, and on a
            # provider billed at its reported figure the two differ.
            cost=charged,
            # Straight from the recorder's own tally, not from `counts`: a
            # search we ran is not in any counterparty's usage frame, and the
            # estimation paths above return a bare `TokenCounts()` on failure,
            # which would silently forgive every search the request had already
            # made.
            own_search_requests=Decimal(self._own_searches),
        )
        self._last_actuals = actuals
        self._observe_metrics(status, counts, charged, charged_currency, ttfb_ms)

        if self.record_id is None:
            logger.error("finalise called before begin; usage not persisted")
            return actuals

        values: dict[str, Any] = {
            "status": status,
            "prompt_tokens": counts.prompt,
            "completion_tokens": counts.completion,
            "total_tokens": counts.total,
            "cached_prompt_tokens": counts.cached_prompt,
            "cache_write_tokens": counts.cache_write,
            "reasoning_tokens": counts.reasoning,
            "image_count": counts.images,
            "audio_seconds": counts.audio_seconds or None,
            "audio_seconds_source": self._audio_source if counts.audio_seconds else None,
            # Recorded whether or not a `per_search` rate existed to price
            # them: the count is what the provider will itemise its invoice
            # by, and an unpriced search that leaves no trace is exactly the
            # charge nobody finds until the invoice arrives (ADR 0058).
            "search_count": counts.searches,
            # Ours, and deliberately a different column from the line above.
            # See `UsageRecord.own_search_requests` for why conflating them
            # would cost a report the ability to say who searched.
            "own_search_requests": self._own_searches,
            "own_search_backend": self._own_search_backend,
            "own_search_tier": self._own_search_tier,
            "image_size": self._image_size,
            "image_megapixels": counts.image_megapixels,
            "usage_source": source,
            "upstream_model": self._upstream_model,
            "upstream_provider": self._upstream_provider,
            "provider_request_id": self._provider_request_id,
            "model_substituted": self._was_substituted(),
            # Only when the response was what got redacted. On every other
            # surface these were written with the row, and rewriting them here
            # would overwrite the request's facts with defaults.
            **(
                {
                    "redaction_engine": self._ctx.redaction_engine,
                    "redacted_entity_count": self._ctx.redacted_entity_count,
                    "redaction_scope": self._ctx.redaction_scope,
                    "redaction_rule_id": self._ctx.redaction_rule_id,
                    "redaction_detail": self._ctx.redaction_detail,
                }
                if self._redaction_observed
                else {}
            ),
            "cost": charged,
            "currency": charged_currency,
            # The native figure rides beside the billing one (ADR 0054): the
            # per-provider and per-model breakdowns report what the
            # counterparty charges, and the rate reconstructs the conversion.
            "cost_native": native_total,
            "cost_currency": native_currency,
            "cost_fx_rate": fx_rate_used,
            "computed_cost": computed,
            "cost_source": cost_source,
            "upstream_cost": reported.amount if reported else None,
            "upstream_cost_currency": reported.currency if reported else None,
            "upstream_cost_details": dict(reported.details)
            if reported and reported.details
            else None,
            "price_id": price.id if price is not None else None,
            "search_price_id": search.price.id if search.price is not None else None,
            "finish_reason": self.finish_reason(),
            "upstream_status": upstream_status,
            "latency_ms": latency_ms,
            "ttfb_ms": ttfb_ms,
            "assistant_text": self.assistant_text(),
            "error_code": error_code,
            "error_message": error_message,
            "updated_at": now,
            "finalised_at": now,
        }

        try:
            async with self._session_factory() as session:
                await session.execute(
                    update(UsageRecord).where(UsageRecord.id == self.record_id).values(**values)
                )
                await session.commit()
        except Exception:
            # Losing the ledger write is the worst outcome here, so it is logged
            # loudly. Quota settlement still proceeds with the correct actuals.
            logger.exception("failed to finalise usage record %s", self.record_id)

        return actuals
