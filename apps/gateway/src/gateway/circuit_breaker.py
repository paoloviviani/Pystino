"""A target that keeps failing is skipped for a while (backlog P36).

An alias with several targets already falls back when an attempt fails. What it
did not do is *remember*: a target that was down was tried first by every
request, each paying the failure (or, for an upstream that accepts the
connection and never answers, waiting on it) before reaching one that works.
This module is that memory.

**What counts as a failure of the target** (and nothing else does):

* a connection error, reset or DNS failure, and a timeout;
* an upstream ``5xx``;
* a stream that produced no first byte within :data:`FIRST_BYTE_TIMEOUT_SECONDS`.

A ``4xx`` is the request's, or our credential's (``provider_credit`` already
handles a billing refusal), so it neither opens the breaker nor closes it. A
stream that has started is never cut by this module: the limit applies only to
the wait for the first byte, before anything reaches the client.

**States**, per target model:

* *closed*: serving. :data:`FAILURE_THRESHOLD` consecutive failures open it; a
  success resets the count.
* *open*: skipped when the request's plan is built, for :data:`COOLDOWN_SECONDS`.
* *probing*: once the cool-down has passed, exactly one request is let through
  (the others still skip the target until that one reports). A success closes
  the breaker, a failure opens it again for another cool-down. A probe whose
  request never reaches the target (an earlier target served it) is not lost:
  the lease expires after one cool-down and the next request gets it.

**Scope.** Only aliases with more than one target. A direct call, or an alias
with one target, has nowhere to go, and refusing it would turn "slow" into
"blocked". If *every* target of a routed alias is open they are all tried
anyway, in the rule's order: skipping all of them would make a recoverable
outage a certain one.

**State is in memory, per process.** Nothing is written to the database and
there is no setting. Each gateway worker learns a dead target on its own, after
a few failed requests, and forgets everything on restart; that costs a few
extra failed attempts after a deploy and avoids a table every request would
have to write to. The metrics are per process too (see ``metrics``).
"""

from __future__ import annotations

import enum
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)

#: Consecutive failures that mark a target down.
FAILURE_THRESHOLD = 3

#: How long a target stays skipped before one request is let through to test it.
COOLDOWN_SECONDS = 30.0

#: How long a streamed request may wait for its first byte before the target
#: counts as hung and the next one is tried.
#:
#: MEASURED 2026-12-19 on the self-hosted Qwen4 (RedHatAI NVFP4, vLLM, one GB10),
#: streamed, cold prefix (no cache hit), time to the first byte:
#:
#: * ~2k tokens: 2-3 s; ~20k: 5-11 s; ~80k: 21 s; ~300k: 84-94 s (the context is 409,600);
#: * under load, 8 x 20k at once: median 29 s, worst 46 s; 4 x 80k at once: median 54 s,
#:   worst 75 s.
#:
#: The cost of prefill is more than linear, so a prompt at the context limit alone takes
#: about 2 minutes, and one that arrives behind three large prompts about 3. 300 s is
#: about twice that: a slow answer must never read as a hung one (failing over a model
#: that is merely busy is the failure this limit must not cause), while a target that
#: accepts the connection and never answers still costs a request five minutes at most,
#: and only the first three.
FIRST_BYTE_TIMEOUT_SECONDS = 300.0


class BreakerState(enum.StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    PROBING = "probing"


@dataclass(slots=True)
class _Entry:
    failures: int = 0
    #: The cool-down in force when it opened, so a later change of setting does
    #: not move a target that is already down.
    cooldown: float = COOLDOWN_SECONDS
    opened_at: float | None = None
    #: While set and in the future, a probe has been handed out.
    probe_until: float | None = None


class CircuitBreaker:
    """In-memory breaker state, keyed by target model id.

    Single-threaded by design: the gateway runs one event loop per process and
    none of these methods awaits, so no lock is needed.
    """

    def __init__(
        self,
        *,
        threshold: int = FAILURE_THRESHOLD,
        cooldown: float = COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.threshold = threshold
        self.cooldown = cooldown
        self._clock = clock
        self._entries: dict[uuid.UUID, _Entry] = {}

    def reset(self) -> None:
        self._entries.clear()

    def state(self, target_id: uuid.UUID) -> BreakerState:
        """The state a console or a metric reports, without claiming a probe."""
        entry = self._entries.get(target_id)
        if entry is None or entry.opened_at is None:
            return BreakerState.CLOSED
        now = self._clock()
        if entry.probe_until is not None and now < entry.probe_until:
            return BreakerState.PROBING
        if now - entry.opened_at < entry.cooldown:
            return BreakerState.OPEN
        return BreakerState.PROBING

    def admit(self, target_id: uuid.UUID) -> bool:
        """Whether a request may be planned onto this target.

        Claims the probe when the cool-down has passed, so call it once per
        request and target, while building the plan.
        """
        entry = self._entries.get(target_id)
        if entry is None or entry.opened_at is None:
            return True
        now = self._clock()
        if now - entry.opened_at < entry.cooldown:
            return False
        if entry.probe_until is not None and now < entry.probe_until:
            return False
        entry.probe_until = now + entry.cooldown
        return True

    def success(self, target_id: uuid.UUID) -> BreakerState | None:
        """A request was served. Returns the new state if it changed."""
        entry = self._entries.pop(target_id, None)
        if entry is not None and entry.opened_at is not None:
            return BreakerState.CLOSED
        return None

    def failure(
        self,
        target_id: uuid.UUID,
        *,
        threshold: int | None = None,
        cooldown: float | None = None,
    ) -> BreakerState | None:
        """The target failed in a way that counts. Returns the new state if it changed.

        ``threshold`` and ``cooldown`` are the settings of the alias that was
        being served (``route_policy``); the defaults are this breaker's own.
        """
        entry = self._entries.setdefault(target_id, _Entry())
        now = self._clock()
        if cooldown is not None:
            entry.cooldown = cooldown
        elif entry.opened_at is None:
            entry.cooldown = self.cooldown
        if entry.opened_at is not None:
            # A failed probe (or a straggler that was already in flight): another
            # cool-down, and the probe lease is released.
            reopened = now - entry.opened_at >= entry.cooldown
            entry.opened_at = now
            entry.probe_until = None
            return BreakerState.OPEN if reopened else None
        entry.failures += 1
        if entry.failures >= (threshold if threshold is not None else self.threshold):
            entry.opened_at = now
            entry.probe_until = None
            return BreakerState.OPEN
        return None

    def forget(self, target_id: uuid.UUID) -> None:
        self._entries.pop(target_id, None)


#: The process's breaker. Module-level because a plan is built deep inside a
#: request, far from anything that owns app state; tests call ``reset()``.
BREAKER = CircuitBreaker()
