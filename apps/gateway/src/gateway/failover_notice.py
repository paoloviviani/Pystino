"""Tell the administrators about upstream errors the users were not shown.

A routed alias hides an upstream failure by trying the next target
(``route_policy``). That is the point, and it has a cost: a target can be broken
for days while every user is served by the one behind it, and nobody finds out
until the spare fails too. This module closes that gap with one mail per target
and hour that says which target failed, behind which alias, how often and with
what.

What it does **not** cover: a provider that ran out of credit, which
``provider_credit.CreditNotifier`` already announces once per incident (an
attempt that fell back on a billing refusal is passed here with ``billing=True``
and ignored), and an error the user *was* shown (the last attempt, a direct call,
``passthrough``), which the user and the ledger already have.

The tally is in memory per gateway process and the mail is sent from the same
process, so with several workers an administrator can get one mail per worker
per hour. Nothing is stored and there is no setting; with mail not configured
the incident is logged and nothing is sent.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.config import Settings
from gateway.email_config import effective_smtp
from gateway.mail import send_mail_async
from gateway.models import User
from gateway.secrets import SecretBox

logger = logging.getLogger(__name__)

#: At most one mail per target in this many seconds.
MAIL_INTERVAL_SECONDS = 3600.0
#: How often the poller looks for something to send.
CHECK_SECONDS = 60.0
#: Targets tracked at once; a deployment has a handful, this only bounds a bug.
_MAX_TARGETS = 500


@dataclass(slots=True)
class _Tally:
    model: str
    aliases: set[str] = field(default_factory=set)
    count: int = 0
    last_reason: str = ""
    first_at: float = 0.0
    mailed_at: float | None = None


class FailoverTally:
    """Failures hidden from users, per target model, since each was last mailed."""

    def __init__(self) -> None:
        self._entries: dict[uuid.UUID, _Tally] = {}
        self._clock = time.monotonic

    def reset(self) -> None:
        self._entries.clear()

    def record(
        self, target_id: uuid.UUID, model: str, alias: str, reason: str, *, billing: bool = False
    ) -> None:
        if billing:
            return
        entry = self._entries.get(target_id)
        if entry is None:
            if len(self._entries) >= _MAX_TARGETS:
                return
            entry = _Tally(model=model, first_at=self._clock())
            self._entries[target_id] = entry
        entry.aliases.add(alias)
        entry.count += 1
        entry.last_reason = reason

    def due(self) -> list[tuple[uuid.UUID, _Tally]]:
        """Targets with hidden failures that have not been mailed in the last interval."""
        now = self._clock()
        return [
            (target_id, entry)
            for target_id, entry in self._entries.items()
            if entry.count
            and (entry.mailed_at is None or now - entry.mailed_at >= MAIL_INTERVAL_SECONDS)
        ]

    def mailed(self, target_id: uuid.UUID) -> None:
        entry = self._entries.get(target_id)
        if entry is not None:
            entry.count = 0
            entry.mailed_at = self._clock()


TALLY = FailoverTally()


def describe(reason: str) -> str:
    if reason == "upstream_unreachable":
        return "the connection failed or timed out"
    if reason.startswith("upstream_") and reason[9:].isdigit():
        return f"the upstream answered HTTP {reason[9:]}"
    if reason == "provider_misconfigured":
        return "the provider's credential could not be read"
    return reason


class FailoverNotifier:
    """Mails the administrators about failures that routing hid from users."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        secrets: SecretBox,
        *,
        tally: FailoverTally | None = None,
        check_seconds: float = CHECK_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._secrets = secrets
        self._tally = tally or TALLY
        self._check_seconds = check_seconds
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._check_seconds)
            try:
                await self.notify_once()
            except Exception:
                logger.exception("hidden-upstream-error notification pass failed")

    async def notify_once(self) -> int:
        """Mail what is due. Returns how many mails were sent."""
        due = self._tally.due()
        if not due:
            return 0
        async with self._session_factory() as session:
            admins = list(
                (
                    await session.scalars(
                        select(User.email).where(User.is_admin.is_(True), User.email.is_not(None))
                    )
                ).all()
            )
            effective = await effective_smtp(session, self._settings, self._secrets)
        sent = 0
        for target_id, entry in due:
            # Claimed before sending, as for credit: a slow mail server costs one
            # mail, never a flood.
            count, last, aliases = entry.count, entry.last_reason, sorted(entry.aliases)
            self._tally.mailed(target_id)
            if not effective.usable or not admins:
                logger.warning(
                    "model %r failed %d time(s) without the users seeing it; no administrator "
                    "was mailed (%s)",
                    entry.model,
                    count,
                    "email is not configured" if not effective.usable else "no administrators",
                )
                continue
            body = (
                f'The model "{entry.model}" failed {count} time(s) since it was last reported, '
                f"and the requests were served by another target, so users did not see an "
                f"error. Last failure: {describe(last)}.\n\n"
                f"Aliases affected: {', '.join(aliases)}.\n\n"
                "Check the provider and the model in the console. After repeated failures "
                "the gateway skips the model for a while and tests it again; this message "
                "repeats at most once an hour per model."
            )
            for address in filter(None, admins):
                try:
                    await send_mail_async(
                        effective.to_smtp_settings(),
                        address,
                        f"Upstream errors hidden from users: {entry.model}",
                        body,
                    )
                    sent += 1
                except Exception:
                    logger.exception("hidden-upstream-error mail to %s failed", address)
        return sent
