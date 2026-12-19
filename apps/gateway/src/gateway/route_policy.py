"""What a routed alias does when an upstream fails, and how that is configured.

Three questions, each with a deployment-wide default that an alias can override:

* **Error mode**: does an upstream *error answer* move the request on to the next
  target, or reach the caller?
* **Attempts**: how many targets are tried for one request.
* **The circuit breaker** (``circuit_breaker``): how many consecutive failures
  mark a target down, how long it is skipped, and how long a stream may wait for
  its first byte.

**Error modes**

``standard`` (the default, and what the gateway always did)
    Falls back on a connection error, a timeout, ``5xx``, ``408``, ``429``,
    ``401``/``402`` (our credential or balance at that provider) and a ``403``
    that says so. Every other ``4xx`` is the request's and is relayed.
``passthrough``
    Every answer the upstream gives is relayed to the caller, whatever the
    status. Only a failure with *no* answer (the connection never completed, a
    timeout, an unreadable credential) still moves on, because there is nothing
    to relay.
``all``
    Every upstream error status moves on, including the ``4xx`` that standard
    relays. A request the upstream calls invalid is therefore asked of up to
    the attempt limit's targets before the caller hears about it.

**Precedence**, first that is set: the alias, then the target model, then the
deployment default. The three breaker numbers and the attempt limit have no
model level: the alias, then the deployment default.

**A direct call, or an alias with one target, always relays every error.** There
is nothing to move on to, and none of these settings is consulted.

The deployment defaults are one row (``routing_settings``) that every worker
reads from memory and refreshes on a ten-second poll, so a request adds no
query (``test_query_counts.py``); an administrator's own write refreshes the
worker that served it at once. A deployment that never edits them behaves
exactly as before: the defaults below are the old constants.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, replace
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.circuit_breaker import COOLDOWN_SECONDS, FAILURE_THRESHOLD, FIRST_BYTE_TIMEOUT_SECONDS
from gateway.models import ModelDef, RoutingSettings

logger = logging.getLogger(__name__)

STANDARD: Final = "standard"
PASSTHROUGH: Final = "passthrough"
ALL: Final = "all"
ERROR_MODES: Final = (STANDARD, PASSTHROUGH, ALL)

#: Bounds an administrator may set. Wide enough to be useful, narrow enough that
#: a typo cannot turn a request into hundreds of attempts or a cool-down of years.
MAX_ATTEMPTS_RANGE: Final = (1, 8)
BREAKER_FAILURES_RANGE: Final = (1, 100)
BREAKER_COOLDOWN_RANGE: Final = (1, 86_400)
BREAKER_FIRST_BYTE_RANGE: Final = (1, 3_600)

REFRESH_SECONDS = 10.0


@dataclass(frozen=True, slots=True)
class RoutePolicy:
    """The settings one request's attempts run under."""

    error_mode: str = STANDARD
    max_attempts: int = 3
    breaker_failures: int = FAILURE_THRESHOLD
    breaker_cooldown_seconds: float = COOLDOWN_SECONDS
    breaker_first_byte_seconds: float = FIRST_BYTE_TIMEOUT_SECONDS


DEFAULT = RoutePolicy()


class RouteDefaults:
    """The deployment defaults on this worker, and how they are kept fresh."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession] | None = None) -> None:
        self._session_factory = session_factory
        self.current: RoutePolicy = DEFAULT
        self._task: asyncio.Task[None] | None = None

    def reset(self) -> None:
        self.current = DEFAULT

    def apply(self, row: RoutingSettings | None) -> None:
        """Take the row's values; no row means the built-in defaults."""
        if row is None:
            self.current = DEFAULT
            return
        mode = row.error_mode if row.error_mode in ERROR_MODES else STANDARD
        self.current = RoutePolicy(
            error_mode=mode,
            max_attempts=row.max_attempts,
            breaker_failures=row.breaker_failures,
            breaker_cooldown_seconds=float(row.breaker_cooldown_seconds),
            breaker_first_byte_seconds=float(row.breaker_first_byte_seconds),
        )

    async def refresh(self) -> None:
        if self._session_factory is None:
            return
        try:
            async with self._session_factory() as session:
                self.apply(await session.get(RoutingSettings, 1))
        except Exception:
            # A failed poll changes nothing: the last good values stay in force.
            logger.warning("could not refresh the routing defaults", exc_info=True)

    def start(self) -> None:
        if self._session_factory is not None and self._task is None:
            self._task = asyncio.create_task(self._poll())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _poll(self) -> None:
        while True:
            await asyncio.sleep(REFRESH_SECONDS)
            await self.refresh()


#: The process's defaults. Module-level for the reason `circuit_breaker.BREAKER`
#: is: a plan is built deep inside a request, far from anything that owns app
#: state. Tests call ``DEFAULTS.reset()``.
DEFAULTS = RouteDefaults()


def policy_for(alias: ModelDef, target: ModelDef, base: RoutePolicy | None = None) -> RoutePolicy:
    """The policy for one attempt: the alias's settings over the target's over the default."""
    policy = base or DEFAULTS.current
    mode = alias.route_error_mode or target.route_error_mode
    if mode in ERROR_MODES:
        policy = replace(policy, error_mode=mode)
    if alias.route_max_attempts is not None:
        policy = replace(policy, max_attempts=alias.route_max_attempts)
    if alias.route_breaker_failures is not None:
        policy = replace(policy, breaker_failures=alias.route_breaker_failures)
    if alias.route_breaker_cooldown_seconds is not None:
        policy = replace(
            policy, breaker_cooldown_seconds=float(alias.route_breaker_cooldown_seconds)
        )
    if alias.route_breaker_first_byte_seconds is not None:
        policy = replace(
            policy, breaker_first_byte_seconds=float(alias.route_breaker_first_byte_seconds)
        )
    return policy
