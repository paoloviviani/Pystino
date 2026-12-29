"""Counter stores behind the quota engine.

Three implementations of one protocol:

* :class:`ValkeyCounterStore` — the hot path. Bucketed integer counters.
* :class:`DatabaseCounterStore` — the fallback and the source of truth. Exact
  aggregates straight off ``usage_records``.
* :class:`InMemoryCounterStore` — tests, and a reference for the bucket semantics.

Everything is stored as **integers**, never floats. ``INCRBYFLOAT`` uses long
double arithmetic and is not exact, and a monetary quota that drifts is a
monetary quota you cannot defend in an audit. Cost is therefore scaled to
integer nano-units at the boundary and scaled back when read.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import Any, Protocol

from sqlalchemy import ColumnElement, Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.models import LimitMetric, LimitScope, UsageRecord, UsageStatus
from gateway.periods import Period
from gateway.quota.windows import WindowSpec
from gateway.types import utcnow

# Requests, tokens and our own search calls are already integral. Cost is scaled
# by 1e9, giving nano-currency resolution: ample for per-token prices around
# 1e-9 and far below any amount anyone will ever invoice.
COST_SCALE = 10**9

# How long a calendar counter outlives its period, so a settlement arriving after the
# boundary still finds the key it reserved against.
_PERIOD_TTL_SLACK = 86_400

_METRIC_SCALE: dict[LimitMetric, int] = {
    LimitMetric.REQUESTS: 1,
    LimitMetric.TOKENS: 1,
    LimitMetric.COST: COST_SCALE,
    # A whole call or no call. Scaling it would let a fraction of a search
    # accumulate, and there is no such thing.
    LimitMetric.OWN_SEARCH_REQUESTS: 1,
}


def to_units(metric: LimitMetric, value: Decimal, *, round_up: bool = False) -> int:
    """Convert a metric value to integer storage units.

    Reservations round up so that an estimate is never accidentally generous;
    settlements round half-up so that repeated settling does not drift.
    """
    scale = _METRIC_SCALE[metric]
    scaled = value * scale
    rounding = ROUND_CEILING if round_up else ROUND_HALF_UP
    return int(scaled.to_integral_value(rounding=rounding))


def from_units(metric: LimitMetric, units: int) -> Decimal:
    scale = _METRIC_SCALE[metric]
    if scale == 1:
        return Decimal(units)
    return Decimal(units) / Decimal(scale)


@dataclass(frozen=True, slots=True)
class ScopeRef:
    """Who a counter belongs to.

    A per-member group budget (ADR 0098) names both the group and the member:
    ``member_id`` rides beside ``scope_id`` rather than as a new scope, so the
    group identity — and every place that matches on it — stays in one piece.
    """

    scope: LimitScope
    scope_id: uuid.UUID | None = None
    member_id: uuid.UUID | None = None
    #: A rule limited to one provider or one model counts only that traffic, so
    #: the filter is part of *which counter* it is: a provider's total is not
    #: the scope's total, and the two must never share a key.
    provider_id: uuid.UUID | None = None
    model_id: uuid.UUID | None = None
    #: True only for a user's self-imposed rule targeting their own (BYOK)
    #: provider or model. Kept in the key and ledger filter so BYOK counters
    #: never mix with deployment quotas.
    byok: bool = False

    def __post_init__(self) -> None:
        if self.scope is LimitScope.GLOBAL and self.scope_id is not None:
            raise ValueError("global scope must not carry a scope_id")
        if self.scope is not LimitScope.GLOBAL and self.scope_id is None:
            raise ValueError(f"{self.scope} scope requires a scope_id")
        if self.member_id is not None and (
            self.scope is not LimitScope.GROUP or self.scope_id is None
        ):
            raise ValueError("a member_id names a member of a group, nothing else")

    @property
    def key_part(self) -> str:
        base = f"{self.scope.value}:{self.scope_id or '-'}"
        if self.member_id is not None:
            base = f"{base}:member:{self.member_id}"
        if self.provider_id is not None:
            base = f"{base}:provider:{self.provider_id}"
        if self.model_id is not None:
            base = f"{base}:model:{self.model_id}"
        if self.byok:
            base = f"{base}:byok"
        return base


@dataclass(frozen=True, slots=True)
class WindowQuery:
    """What to read: one scope and metric over either kind of window.

    Exactly one of ``spec`` (rolling) and ``period`` (calendar) is set, mirroring
    the rule it came from.

    ``reset_epoch`` is the watermark from ADR 0025, carried in the *key namespace*
    rather than applied afterwards. A reset therefore renames the keys, the old
    values orphan and expire on their own TTL, and there is no deletion to race.
    """

    scope: ScopeRef
    metric: LimitMetric
    spec: WindowSpec | None = None
    period: Period | None = None
    reset_epoch: int = 0

    def __post_init__(self) -> None:
        if (self.spec is None) == (self.period is None):
            raise ValueError("a window is either rolling (spec) or calendar (period)")

    @property
    def window_id(self) -> str:
        if self.period is not None:
            return f"p{self.period.label}"
        assert self.spec is not None
        return f"g{self.spec.granularity_seconds}"


@dataclass(frozen=True, slots=True)
class WindowTotal:
    units: int
    # Per-bucket values, used to estimate Retry-After. Empty from stores that
    # aggregate without bucketing.
    buckets: dict[int, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CounterDelta:
    """A change to apply to one (scope, metric) at one window.

    One logical event produces several deltas, because rules with different windows
    use different keys. A settlement reuses the delta the reservation created, which
    is how a stream that crosses a period boundary settles into the period it
    started in rather than corrupting both.
    """

    scope: ScopeRef
    metric: LimitMetric
    units: int
    spec: WindowSpec | None = None
    period: Period | None = None
    reset_epoch: int = 0

    @property
    def window_id(self) -> str:
        if self.period is not None:
            return f"p{self.period.label}"
        assert self.spec is not None
        return f"g{self.spec.granularity_seconds}"


class CounterStore(Protocol):
    async def totals(self, queries: Sequence[WindowQuery], *, now: float) -> list[WindowTotal]: ...

    async def apply(self, deltas: Sequence[CounterDelta], *, now: float) -> None: ...

    async def apply_and_total(
        self,
        deltas: Sequence[CounterDelta],
        queries: Sequence[WindowQuery],
        *,
        now: float,
    ) -> list[WindowTotal]:
        """Apply *deltas*, then report the totals for *queries*, **atomically**.

        The reason quota admission is not a race. Reading a total, deciding,
        and then incrementing leaves a window in which every concurrent caller
        reads the same pre-increment figure and they all decide yes.
        Incrementing first and reading back the result closes it: each caller
        sees a total that already contains every increment that preceded its
        own, so it can tell exactly what the window held before it arrived.

        A caller that turns out not to be admitted undoes its own delta.
        Reserving before knowing is the price of atomicity, and it is a cheap
        one — the undo is another increment, and the reservation was going to
        be corrected by ``settle`` regardless.
        """
        ...

    async def replace(self, values: Sequence[CounterDelta], *, now: float) -> None:
        """Make each window hold exactly ``value.units``, whatever it held before.

        The only write a rebuild may use. ``apply`` *adds*, and a rebuild that
        adds the ledger total onto a counter that already carries live traffic
        counts that traffic twice (found in production: €0.38 against a ledger
        of €0.28). Here the ``units`` of each entry are the absolute figure, not
        a change, and a rebuild is therefore idempotent: N workers, or the same
        worker twice, write the same number.

        * calendar window: the one counter is set, with the period's own TTL;
        * rolling window: every bucket the window reads is deleted and the total
          goes into the newest one;
        * zero deletes, never writes a zero, so a scope with no history costs no
          keys.

        Not atomic with the ledger read the caller took the figure from, and
        that is the accepted trade-off: an increment that lands between that
        read and this write is overwritten, and a reservation in flight at that
        instant (counted here, invisible to the ledger until it settles) is
        dropped, so its later settle subtracts a reservation the counter no
        longer holds. Both are bounded by what was in flight for the length of
        one ledger query, err towards *under*-counting, and are repaired by the
        next reconcile; see ``QuotaEngine.reconcile``.
        """
        ...

    async def claim_once(self, key: str, *, ttl_seconds: int) -> bool:
        """Atomically claim *key*, returning True only for the first caller.

        Used to elect one worker to rebuild a cold cache, so that N workers
        starting together run one ledger query between them rather than N.
        Correctness does not depend on it, because ``replace`` is idempotent.
        """
        ...

    async def key_ttl(self, key: str) -> int | None:
        """Seconds left on *key*; ``-1`` if it never expires, ``None`` if absent."""
        ...

    async def ttls(self, queries: Sequence[WindowQuery], *, now: float) -> list[int | None]:
        """Seconds left on each window's newest counter key, ``None`` if absent."""
        ...


class ValkeyCounterStore:
    """Bucketed counters in Valkey (or any Redis-protocol server).

    Reads are a single MGET across every bucket of every rule being evaluated, so
    checking a request against ten rules is one round trip.
    """

    def __init__(self, client: object, *, namespace: str = "q") -> None:
        # Typed as object to avoid importing redis at module import time; the
        # client only needs `pipeline` and `mget`.
        self._client = client
        self._namespace = namespace

    def _key(
        self,
        scope: ScopeRef,
        metric: LimitMetric,
        window_id: str,
        reset_epoch: int,
        bucket: int | None = None,
    ) -> str:
        """Build a counter key.

        Two things live in the namespace rather than being applied afterwards, and
        both make invalidation free:

        * the **granularity or period label**, so changing max_buckets_per_window
          cannot make new reads land on buckets written under the old grid, and a
          calendar period resets simply by rolling its label over;
        * the **reset watermark**, so a reset renames the keys and the old values
          orphan and expire rather than needing a delete.
        """
        suffix = f":{bucket}" if bucket is not None else ""
        return (
            f"{self._namespace}:{scope.key_part}:{metric.value}:{window_id}:r{reset_epoch}{suffix}"
        )

    def _plan(
        self, queries: Sequence[WindowQuery], *, now: float
    ) -> tuple[list[str], list[tuple[int, list[int]]]]:
        """The keys to read, and where each query's slice of them begins."""
        keys: list[str] = []
        spans: list[tuple[int, list[int]]] = []
        for query in queries:
            if query.period is not None:
                # A calendar period is a single exact counter, not a bucket grid.
                spans.append((len(keys), []))
                keys.append(
                    self._key(query.scope, query.metric, query.window_id, query.reset_epoch)
                )
                continue
            assert query.spec is not None
            indices = query.spec.indices_for(now)
            spans.append((len(keys), indices))
            keys.extend(
                self._key(query.scope, query.metric, query.window_id, query.reset_epoch, index)
                for index in indices
            )
        return keys, spans

    def _delta_key(self, delta: CounterDelta, *, now: float) -> tuple[str, int]:
        """The key a delta lands on, and how long it should outlive its window."""
        if delta.period is not None:
            key = self._key(delta.scope, delta.metric, delta.window_id, delta.reset_epoch)
            # Outlive the period so a late settle still lands, then expire on
            # their own rather than needing a sweep.
            ttl = max(60, int(delta.period.end.timestamp() - now) + _PERIOD_TTL_SLACK)
            return key, ttl
        assert delta.spec is not None
        key = self._key(
            delta.scope,
            delta.metric,
            delta.window_id,
            delta.reset_epoch,
            delta.spec.bucket_index(now),
        )
        # Refreshing the TTL on every write only ever extends a bucket's life,
        # never shortens it below what a reader needs.
        return key, delta.spec.ttl_seconds()

    def _totals_from(
        self, raw: Sequence[Any], spans: Sequence[tuple[int, list[int]]]
    ) -> list[WindowTotal]:
        results: list[WindowTotal] = []
        for start, indices in spans:
            if not indices:
                # Calendar: one key, no per-bucket detail (and none is needed —
                # Retry-After comes from the period's own end, exactly).
                value = raw[start]
                results.append(WindowTotal(units=max(0, int(value)) if value else 0))
                continue
            buckets: dict[int, int] = {}
            for offset, index in enumerate(indices):
                value = raw[start + offset]
                if value is None:
                    continue
                buckets[index] = int(value)
            # Clamp at zero: a settle that lands after its bucket expired can
            # leave a stray negative, and a negative total is meaningless.
            results.append(WindowTotal(units=max(0, sum(buckets.values())), buckets=buckets))
        return results

    async def totals(self, queries: Sequence[WindowQuery], *, now: float) -> list[WindowTotal]:
        if not queries:
            return []
        keys, spans = self._plan(queries, now=now)
        raw = await self._client.mget(keys)  # type: ignore[attr-defined]
        return self._totals_from(raw, spans)

    async def apply_and_total(
        self,
        deltas: Sequence[CounterDelta],
        queries: Sequence[WindowQuery],
        *,
        now: float,
    ) -> list[WindowTotal]:
        """One MULTI/EXEC, so the increments and the read cannot interleave.

        ``transaction=True`` is load-bearing here. A plain pipeline is only a
        batching optimisation — another client's INCRBY can land between our
        writes and our read, which is precisely the interleaving this exists to
        prevent.
        """
        keys, spans = self._plan(queries, now=now)
        pipe = self._client.pipeline(transaction=True)  # type: ignore[attr-defined]
        for delta in deltas:
            if delta.units == 0:
                continue
            key, ttl = self._delta_key(delta, now=now)
            pipe.incrby(key, delta.units)
            pipe.expire(key, ttl)
        if keys:
            pipe.mget(keys)
        results = await pipe.execute()
        return self._totals_from(results[-1] if keys else [], spans)

    async def claim_once(self, key: str, *, ttl_seconds: int) -> bool:
        # SET NX is atomic across processes, which is the whole point: two workers
        # starting together must not both decide to rebuild.
        claimed = await self._client.set(  # type: ignore[attr-defined]
            key, "1", nx=True, ex=ttl_seconds
        )
        return bool(claimed)

    async def key_ttl(self, key: str) -> int | None:
        raw = int(await self._client.ttl(key))  # type: ignore[attr-defined]
        return None if raw == -2 else raw

    async def ttls(self, queries: Sequence[WindowQuery], *, now: float) -> list[int | None]:
        if not queries:
            return []
        pipe = self._client.pipeline(transaction=False)  # type: ignore[attr-defined]
        for query in queries:
            if query.period is not None:
                key = self._key(query.scope, query.metric, query.window_id, query.reset_epoch)
            else:
                assert query.spec is not None
                key = self._key(
                    query.scope,
                    query.metric,
                    query.window_id,
                    query.reset_epoch,
                    query.spec.bucket_index(now),
                )
            pipe.ttl(key)
        return [None if int(raw) == -2 else int(raw) for raw in await pipe.execute()]

    async def replace(self, values: Sequence[CounterDelta], *, now: float) -> None:
        if not values:
            return
        # MULTI/EXEC, so a concurrent reader sees the window before or after the
        # replacement and never half of it (buckets deleted, total not yet
        # written), which would read as an empty window and admit a request.
        pipe = self._client.pipeline(transaction=True)  # type: ignore[attr-defined]
        for value in values:
            if value.period is not None:
                key, ttl = self._delta_key(value, now=now)
                if value.units > 0:
                    pipe.set(key, value.units, ex=ttl)
                else:
                    pipe.delete(key)
                continue
            assert value.spec is not None
            stale = [
                self._key(value.scope, value.metric, value.window_id, value.reset_epoch, index)
                for index in value.spec.indices_for(now)
            ]
            pipe.delete(*stale)
            if value.units > 0:
                key, ttl = self._delta_key(value, now=now)
                pipe.set(key, value.units, ex=ttl)
        await pipe.execute()

    async def apply(self, deltas: Sequence[CounterDelta], *, now: float) -> None:
        if not deltas:
            return
        # No transaction: a settle or a release is a blind increment that reads
        # nothing back, so there is nothing for another client to interleave
        # with and MULTI would only cost a round trip.
        pipe = self._client.pipeline(transaction=False)  # type: ignore[attr-defined]
        for delta in deltas:
            if delta.units == 0:
                continue
            key, ttl = self._delta_key(delta, now=now)
            pipe.incrby(key, delta.units)
            pipe.expire(key, ttl)
        await pipe.execute()


def _row_in_scope(
    scope: ScopeRef,
    user_id: uuid.UUID | None,
    group_id: uuid.UUID | None,
    api_key_id: uuid.UUID | None,
    model_id: uuid.UUID | None,
    provider_id: uuid.UUID | None,
    *,
    byok: bool = False,
) -> bool:
    """Whether a ledger row is counted by *scope*: ``_scoped`` for one row in memory."""
    if scope.byok != byok:
        return False
    match scope.scope:
        case LimitScope.GROUP:
            if group_id != scope.scope_id:
                return False
            if scope.member_id is not None and user_id != scope.member_id:
                return False
        case LimitScope.USER:
            if user_id != scope.scope_id:
                return False
        case LimitScope.API_KEY:
            if api_key_id != scope.scope_id:
                return False
        case LimitScope.GLOBAL:
            pass
    if scope.model_id is not None:
        return model_id == scope.model_id
    if scope.provider_id is not None:
        return provider_id == scope.provider_id
    return True


_IN_CHUNK = 500


def _chunks(items: list[uuid.UUID]) -> list[list[uuid.UUID]]:
    """Slices small enough for an IN list on every dialect's parameter limit."""
    return [items[start : start + _IN_CHUNK] for start in range(0, len(items), _IN_CHUNK)]


class DatabaseCounterStore:
    """Exact aggregates over the ledger.

    This is what makes Valkey disposable: if the counter cache is lost or
    unreachable, quotas still evaluate correctly, just with a database query per
    rule instead of one batched cache read.

    One documented limitation: it sees only *settled* usage. Rows still
    ``in_progress`` have zero tokens, so concurrent in-flight requests are
    invisible here in a way they are not in Valkey. Overshoot while running on
    the fallback is therefore bounded by
    ``concurrent_requests * default_max_output_tokens`` rather than by a single
    request. See ADR 0009
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def totals(self, queries: Sequence[WindowQuery], *, now: float) -> list[WindowTotal]:
        if not queries:
            return []
        async with self._session_factory() as session:
            results: list[WindowTotal | None] = [None] * len(queries)
            for positions in self._batches(queries, now):
                for position, total in await self._batch_totals(session, queries, positions, now):
                    results[position] = total
            return [
                result if result is not None else await self._one(session, query, now)
                for result, query in zip(results, queries, strict=True)
            ]

    @staticmethod
    def _person_of(query: WindowQuery) -> uuid.UUID | None:
        """Whom a per-person query is about, or None if it is not one.

        A user's own counter and a group member's are both "one person's
        total under a fixed filter", which is what lets many of them share one
        grouped ledger query.
        """
        scope = query.scope
        if scope.scope is LimitScope.USER:
            return scope.scope_id
        if scope.scope is LimitScope.GROUP and scope.member_id is not None:
            return scope.member_id
        return None

    def _batches(self, queries: Sequence[WindowQuery], now: float) -> list[list[int]]:
        """Positions of the queries that can share one ``GROUP BY user_id``.

        Seeding, rebuilding, reconciling and the health view of a per-user rule
        ask for one window per user, and one ledger query each would be a
        query per person per pass: thousands on a deployment that has them.
        Queries are batchable together when everything but the person is
        equal — the filter (all users, or one group's), the metric and the
        window's bounds — and a lone query is left to the plain path.
        """
        groups: dict[tuple[object, ...], list[int]] = {}
        for position, query in enumerate(queries):
            if self._person_of(query) is None:
                continue
            since, until = self._bounds(query, now)
            group = query.scope.scope_id if query.scope.scope is LimitScope.GROUP else None
            groups.setdefault(
                (
                    query.scope.scope,
                    group,
                    query.scope.provider_id,
                    query.scope.model_id,
                    query.scope.byok,
                    query.metric,
                    since,
                    until,
                ),
                [],
            ).append(position)
        return [positions for positions in groups.values() if len(positions) > 1]

    async def _batch_totals(
        self,
        session: AsyncSession,
        queries: Sequence[WindowQuery],
        positions: list[int],
        now: float,
    ) -> list[tuple[int, WindowTotal]]:
        first = queries[positions[0]]
        since, until = self._bounds(first, now)
        # The aggregate is built by _select_for, so the batch cannot drift from
        # the single-query definition of any metric.
        column = self._select_for(first, since, until).selected_columns[0]
        people = {
            person for position in positions if (person := self._person_of(queries[position]))
        }
        found: dict[uuid.UUID, int] = {}
        for chunk in _chunks(sorted(people, key=str)):
            stmt = (
                select(UsageRecord.user_id, column)
                .where(
                    UsageRecord.created_at >= since,
                    UsageRecord.status != UsageStatus.IN_PROGRESS,
                    UsageRecord.user_id.in_(chunk),
                    # BYOK rows feed only self-imposed BYOK rules, never deployment quotas.
                    UsageRecord.byok.is_(first.scope.byok),
                )
                .group_by(UsageRecord.user_id)
            )
            if until is not None:
                stmt = stmt.where(UsageRecord.created_at < until)
            if first.scope.scope is LimitScope.GROUP:
                stmt = stmt.where(UsageRecord.group_id == first.scope.scope_id)
            stmt = self._served_by(stmt, first.scope)
            for user_id, value in (await session.execute(stmt)).all():
                if user_id is not None and value is not None:
                    found[user_id] = to_units(first.metric, Decimal(str(value)))
        return [
            (position, WindowTotal(units=found.get(self._person_of(queries[position]), 0)))  # type: ignore[arg-type]
            for position in positions
        ]

    @staticmethod
    def _bounds(query: WindowQuery, now: float) -> tuple[datetime, datetime | None]:
        if query.period is not None:
            since, until = query.period.start, query.period.end
        else:
            assert query.spec is not None
            since = datetime.fromtimestamp(now - query.spec.window_seconds, tz=UTC)
            until = None

        # The reset watermark (ADR 0025). Applying it here is what makes a reset
        # survive a counter-cache rebuild: this store is the rebuild source, so a
        # reset it ignored would be undone the moment the cache went cold.
        if query.reset_epoch:
            watermark = datetime.fromtimestamp(query.reset_epoch, tz=UTC)
            since = max(since, watermark)
        return since, until

    async def _one(self, session: AsyncSession, query: WindowQuery, now: float) -> WindowTotal:
        since, until = self._bounds(query, now)
        stmt = self._select_for(query, since, until)
        value = (await session.execute(stmt)).scalar_one_or_none()
        if value is None:
            return WindowTotal(units=0)
        # str() first: going through float would defeat the point of Numeric.
        return WindowTotal(units=to_units(query.metric, Decimal(str(value))))

    def _select_for(
        self, query: WindowQuery, since: datetime, until: datetime | None = None
    ) -> Select[tuple[Any]]:
        columns: dict[LimitMetric, ColumnElement[Any]] = {
            LimitMetric.REQUESTS: func.count(UsageRecord.id),
            LimitMetric.TOKENS: func.coalesce(func.sum(UsageRecord.total_tokens), 0),
            LimitMetric.COST: func.coalesce(func.sum(UsageRecord.cost), 0),
            # `own_search_requests`, never `search_count`: this metric limits the
            # searches *we* ran, and rebuilding it from the counterparty's
            # server-side searches would refill a cold cache with somebody
            # else's number — silently, and only after a Valkey restart, which
            # is the worst moment to discover a counter means something new.
            LimitMetric.OWN_SEARCH_REQUESTS: func.coalesce(
                func.sum(UsageRecord.own_search_requests), 0
            ),
        }
        column = columns[query.metric]

        stmt = select(column).where(
            UsageRecord.created_at >= since,
            # Refused requests never reach the ledger, but a row that is still
            # in progress has nothing to contribute yet.
            UsageRecord.status != UsageStatus.IN_PROGRESS,
            # Deployment rules never read BYOK rows; self-imposed BYOK rules
            # read only BYOK rows. The counters rebuild from this ledger, so the
            # split holds here as well as at admission.
            UsageRecord.byok.is_(query.scope.byok),
        )
        if until is not None:
            # Half-open, so consecutive periods neither overlap nor leave a gap.
            stmt = stmt.where(UsageRecord.created_at < until)

        return self._scoped(stmt, query)

    @staticmethod
    def _scoped(stmt: Select[tuple[Any]], query: WindowQuery) -> Select[tuple[Any]]:
        match query.scope.scope:
            case LimitScope.GROUP:
                stmt = stmt.where(UsageRecord.group_id == query.scope.scope_id)
                # A per-member budget counts only what the member had billed
                # to the group (ADR 0098): the group filter above stays, and
                # the member filter narrows it. An aggregate group key carries
                # no member_id and reads the whole group, as before.
                if query.scope.member_id is not None:
                    stmt = stmt.where(UsageRecord.user_id == query.scope.member_id)
            case LimitScope.USER:
                stmt = stmt.where(UsageRecord.user_id == query.scope.scope_id)
            case LimitScope.API_KEY:
                stmt = stmt.where(UsageRecord.api_key_id == query.scope.scope_id)
            case LimitScope.GLOBAL:
                pass
        return DatabaseCounterStore._served_by(stmt, query.scope)

    @staticmethod
    def _served_by[S: Select[Any]](stmt: S, scope: ScopeRef) -> S:
        """Narrow to the model, or the provider, that served the request.

        The ledger's ``model_id`` is the model that *served* (an alias's target)
        and ``provider_id`` the provider it belonged to when the row was written,
        so a request that arrived as an alias counts for the target's provider,
        and neither a model's deletion nor its repointing moves a provider's
        history. A model rule never carries a provider (the model decides).
        """
        if scope.model_id is not None:
            return stmt.where(UsageRecord.model_id == scope.model_id)
        if scope.provider_id is not None:
            return stmt.where(UsageRecord.provider_id == scope.provider_id)
        return stmt

    async def apply(self, deltas: Sequence[CounterDelta], *, now: float) -> None:
        # Nothing to do: this store is derived from usage_records, which the
        # accounting path writes anyway.
        return None

    async def apply_and_total(
        self,
        deltas: Sequence[CounterDelta],
        queries: Sequence[WindowQuery],
        *,
        now: float,
    ) -> list[WindowTotal]:
        """Read the ledger, then add the caller's own deltas arithmetically.

        There is nothing here to increment — this store counts settled ledger
        rows, and an in-flight request contributes nothing until it finishes.
        But the contract is "the totals as they will be once your deltas are
        applied", and the engine subtracts its own contribution back out to
        decide. Returning the raw ledger figure would make that subtraction go
        negative and admit a request that should have been refused.

        What this cannot do is make the reservation visible to *other*
        concurrent requests, which is the wider overshoot bound already
        documented on this class. That is a property of running degraded, not
        something atomicity here could fix.
        """
        totals = await self.totals(queries, now=now)
        if not deltas:
            return totals

        added: dict[tuple[str, str, str, int], int] = defaultdict(int)
        for delta in deltas:
            added[
                (delta.scope.key_part, delta.metric.value, delta.window_id, delta.reset_epoch)
            ] += delta.units

        return [
            WindowTotal(
                units=max(
                    0,
                    total.units
                    + added.get(
                        (
                            query.scope.key_part,
                            query.metric.value,
                            query.window_id,
                            query.reset_epoch,
                        ),
                        0,
                    ),
                ),
                buckets=total.buckets,
            )
            for query, total in zip(queries, totals, strict=True)
        ]

    async def claim_once(self, key: str, *, ttl_seconds: int) -> bool:
        # This store *is* the source of truth, so it is never cold and never needs
        # rebuilding into.
        return False

    async def replace(self, values: Sequence[CounterDelta], *, now: float) -> None:
        # Derived from usage_records: there is nothing to overwrite.
        return None

    async def key_ttl(self, key: str) -> int | None:
        return None

    async def ttls(self, queries: Sequence[WindowQuery], *, now: float) -> list[int | None]:
        return [None for _ in queries]

    async def reserved(self, queries: Sequence[WindowQuery], *, now: float) -> list[int]:
        """Per window, what running requests have reserved, in storage units.

        The counter holds each running request's reservation and the ledger
        total excludes its ``in_progress`` row, so this is exactly the part of
        ``counter - ledger`` that is not drift: summed from what admission
        recorded on those rows (:attr:`UsageRecord.reserved_tokens` and the
        other reserved columns) rather than inferred from the difference, which
        would hide real drift inside it. A request counts one against a
        ``requests`` window. A row from before the columns existed reserved an
        unknown amount: it adds its request and nothing else.

        Matching is done here, in Python, over the ``in_progress`` rows: those
        are few (a request is in that state for seconds; the sweep removes the
        stuck ones), and one read serves every window asked about, where one
        grouped query per window would cost a page of users a query each.
        """
        if not queries:
            return []
        since = min(self._bounds(query, now)[0] for query in queries)
        any_byok = any(q.scope.byok for q in queries)
        async with self._session_factory() as session:
            stmt = select(
                UsageRecord.created_at,
                UsageRecord.user_id,
                UsageRecord.group_id,
                UsageRecord.api_key_id,
                UsageRecord.model_id,
                UsageRecord.provider_id,
                UsageRecord.byok,
                UsageRecord.reserved_tokens,
                UsageRecord.reserved_cost,
                UsageRecord.reserved_own_searches,
            ).where(
                UsageRecord.status == UsageStatus.IN_PROGRESS,
                UsageRecord.created_at >= since,
            )
            if not any_byok:
                stmt = stmt.where(UsageRecord.byok.is_(False))
            rows = (await session.execute(stmt)).all()
        if not rows:
            return [0] * len(queries)
        totals: list[int] = []
        for query in queries:
            lower, upper = self._bounds(query, now)
            total = 0
            for (
                created,
                user,
                group,
                key,
                model,
                provider,
                byok,
                tokens,
                cost,
                searches,
            ) in rows:
                if created < lower or (upper is not None and created >= upper):
                    continue
                if not _row_in_scope(
                    query.scope, user, group, key, model, provider, byok=bool(byok)
                ):
                    continue
                match query.metric:
                    case LimitMetric.REQUESTS:
                        total += 1
                    case LimitMetric.TOKENS:
                        total += int(tokens or 0)
                    case LimitMetric.COST:
                        total += to_units(LimitMetric.COST, Decimal(str(cost or 0)), round_up=True)
                    case LimitMetric.OWN_SEARCH_REQUESTS:
                        total += int(searches or 0)
            totals.append(total)
        return totals

    async def stale_in_progress(
        self, queries: Sequence[WindowQuery], *, now: float, older_than_seconds: int
    ) -> list[int]:
        """Per window, rows still ``in_progress`` after *older_than_seconds*.

        These are the rows the ledger total excludes and a counter may still
        carry (a reservation whose settle never landed), so they are the first
        thing to look at when the two disagree.
        """
        cutoff = datetime.fromtimestamp(now - older_than_seconds, tz=UTC)
        counts: list[int | None] = [None] * len(queries)
        async with self._session_factory() as session:
            # Per-person windows share one grouped query, as in totals().
            for positions in self._batches(queries, now):
                first = queries[positions[0]]
                since, until = self._bounds(first, now)
                people = {
                    person
                    for position in positions
                    if (person := self._person_of(queries[position]))
                }
                found: dict[uuid.UUID, int] = {}
                for chunk in _chunks(sorted(people, key=str)):
                    grouped = (
                        select(UsageRecord.user_id, func.count(UsageRecord.id))
                        .where(
                            UsageRecord.created_at >= since,
                            UsageRecord.created_at < cutoff,
                            UsageRecord.status == UsageStatus.IN_PROGRESS,
                            UsageRecord.user_id.in_(chunk),
                            UsageRecord.byok.is_(first.scope.byok),
                        )
                        .group_by(UsageRecord.user_id)
                    )
                    if until is not None:
                        grouped = grouped.where(UsageRecord.created_at < until)
                    if first.scope.scope is LimitScope.GROUP:
                        grouped = grouped.where(UsageRecord.group_id == first.scope.scope_id)
                    grouped = self._served_by(grouped, first.scope)
                    for user_id, count in (await session.execute(grouped)).all():
                        if user_id is not None:
                            found[user_id] = int(count)
                for position in positions:
                    counts[position] = found.get(self._person_of(queries[position]), 0)  # type: ignore[arg-type]
            for position, query in enumerate(queries):
                if counts[position] is not None:
                    continue
                since, until = self._bounds(query, now)
                stmt = select(func.count(UsageRecord.id)).where(
                    UsageRecord.created_at >= since,
                    UsageRecord.created_at < cutoff,
                    UsageRecord.status == UsageStatus.IN_PROGRESS,
                    UsageRecord.byok.is_(query.scope.byok),
                )
                if until is not None:
                    stmt = stmt.where(UsageRecord.created_at < until)
                counts[position] = int(
                    (await session.execute(self._scoped(stmt, query))).scalar_one()
                )
        return [count or 0 for count in counts]

    async def rebuild_into(
        self,
        target: CounterStore,
        queries: Sequence[WindowQuery],
        *,
        now: float | None = None,
    ) -> list[WindowTotal]:
        """Make *target* hold exactly what the ledger says for each window.

        Replaces, never adds. The first version of this called ``apply``, which
        is an INCRBY: run against a counter that already carried live traffic it
        counted that traffic twice. A rebuild is meant to be repeatable, and
        only an overwrite is.

        The total goes into the newest bucket rather than being spread over
        history bucket by bucket: it is then correct now, and self-corrects as
        the artificially-placed traffic ages out of the window.

        Returns the totals it wrote, so a caller can report them.
        """
        moment = now if now is not None else utcnow().timestamp()
        totals = await self.totals(queries, now=moment)
        values = [
            # Every field of the window travels with the value. Dropping `period`
            # made it look rolling-with-no-spec, which failed for calendar rules;
            # dropping `reset_epoch` would have written the total under the
            # pre-reset key and quietly restored consumption a reset had cleared.
            # Both are the kind of failure that only shows up in the hour after
            # losing the cache.
            CounterDelta(
                scope=query.scope,
                metric=query.metric,
                units=total.units,
                spec=query.spec,
                period=query.period,
                reset_epoch=query.reset_epoch,
            )
            for query, total in zip(queries, totals, strict=True)
        ]
        await target.replace(values, now=moment)
        return totals


class UnavailableCounterStore:
    """A counter store that is known to be down: every call raises.

    Stands in when Valkey is configured but unreachable at startup. The
    process-local store it replaced answered every read with a confident
    figure that counted only this process, so quotas under-counted silently,
    per worker. Raising instead sends the quota engine down its own ladder:
    the database fallback (exact against the ledger), then ``fail_open`` (the
    operator's explicit choice), else a refusal. It never recovers by itself,
    on purpose: a Valkey that comes back empty would answer zero, and the
    counters are only rebuilt from the ledger at startup, so the way back is a
    restart.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason

    def _down(self) -> Exception:
        return ConnectionError(f"counter store unavailable: {self.reason}")

    async def totals(self, queries: Sequence[WindowQuery], *, now: float) -> list[WindowTotal]:
        raise self._down()

    async def apply(self, deltas: Sequence[CounterDelta], *, now: float) -> None:
        raise self._down()

    async def apply_and_total(
        self,
        deltas: Sequence[CounterDelta],
        queries: Sequence[WindowQuery],
        *,
        now: float,
    ) -> list[WindowTotal]:
        raise self._down()

    async def replace(self, values: Sequence[CounterDelta], *, now: float) -> None:
        raise self._down()

    async def claim_once(self, key: str, *, ttl_seconds: int) -> bool:
        raise self._down()

    async def key_ttl(self, key: str) -> int | None:
        raise self._down()

    async def ttls(self, queries: Sequence[WindowQuery], *, now: float) -> list[int | None]:
        raise self._down()


class InMemoryCounterStore:
    """Reference implementation with the same bucket semantics as Valkey.

    Used by the tests, and by ``GATEWAY_QUOTA__...`` single-process deployments
    where a shared counter store would be pointless. Not suitable for more than
    one worker process, since nothing is shared between them.
    """

    def __init__(self) -> None:
        self._buckets: dict[tuple[str, str, str], dict[int, int]] = defaultdict(dict)
        self._claims: set[str] = set()

    async def claim_once(self, key: str, *, ttl_seconds: int) -> bool:
        if key in self._claims:
            return False
        self._claims.add(key)
        return True

    async def key_ttl(self, key: str) -> int | None:
        return -1 if key in self._claims else None

    async def ttls(self, queries: Sequence[WindowQuery], *, now: float) -> list[int | None]:
        # No expiry clock here; ``expire_before`` stands in for it in tests.
        return [-1 if self._totals([q], now=now)[0].units else None for q in queries]

    async def replace(self, values: Sequence[CounterDelta], *, now: float) -> None:
        for value in values:
            slot = self._slot(value.scope, value.metric, value.window_id, value.reset_epoch)
            if value.period is not None:
                slot.clear()
                if value.units > 0:
                    slot[0] = value.units
                continue
            assert value.spec is not None
            for index in value.spec.indices_for(now):
                slot.pop(index, None)
            if value.units > 0:
                slot[value.spec.bucket_index(now)] = value.units

    def _slot(
        self, scope: ScopeRef, metric: LimitMetric, window_id: str, reset: int
    ) -> dict[int, int]:
        return self._buckets[(scope.key_part, metric.value, f"{window_id}:r{reset}")]

    async def totals(self, queries: Sequence[WindowQuery], *, now: float) -> list[WindowTotal]:
        return self._totals(queries, now=now)

    def _totals(self, queries: Sequence[WindowQuery], *, now: float) -> list[WindowTotal]:
        results: list[WindowTotal] = []
        for query in queries:
            slot = self._slot(query.scope, query.metric, query.window_id, query.reset_epoch)
            if query.period is not None:
                results.append(WindowTotal(units=max(0, slot.get(0, 0))))
                continue
            assert query.spec is not None
            indices = query.spec.indices_for(now)
            buckets = {index: slot[index] for index in indices if index in slot}
            results.append(WindowTotal(units=max(0, sum(buckets.values())), buckets=buckets))
        return results

    async def apply(self, deltas: Sequence[CounterDelta], *, now: float) -> None:
        self._apply(deltas, now=now)

    def _apply(self, deltas: Sequence[CounterDelta], *, now: float) -> None:
        for delta in deltas:
            if delta.units == 0:
                continue
            slot = self._slot(delta.scope, delta.metric, delta.window_id, delta.reset_epoch)
            # A calendar period is one counter; slot 0 stands in for "the period".
            bucket = 0 if delta.period is not None else delta.spec.bucket_index(now)  # type: ignore[union-attr]
            slot[bucket] = slot.get(bucket, 0) + delta.units

    async def apply_and_total(
        self,
        deltas: Sequence[CounterDelta],
        queries: Sequence[WindowQuery],
        *,
        now: float,
    ) -> list[WindowTotal]:
        """Atomic by construction: neither half awaits anything.

        Written against the synchronous helpers rather than by awaiting
        ``apply`` and ``totals`` in turn. Both happen to be await-free today, so
        the loop would not interleave between them — but that is a property of
        their current bodies, not of the interface, and this method's whole
        purpose is to not depend on it.
        """
        self._apply(deltas, now=now)
        return self._totals(queries, now=now)

    def expire_before(self, cutoff: float) -> None:
        """Drop rolling buckets that ended before *cutoff*, emulating TTL expiry."""
        for (_, _, window), slot in self._buckets.items():
            if not window.startswith("g"):
                continue
            granularity = int(window.split(":")[0][1:])
            for index in list(slot):
                if (index + 1) * granularity < cutoff:
                    del slot[index]
