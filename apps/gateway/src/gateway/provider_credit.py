"""An upstream that has run out of credit for this deployment.

A provider answers a billing refusal ("Insufficient Balance", HTTP 402,
``insufficient_quota``, "credit balance is too low") when the **account here** is
empty. It says nothing about the request, so retrying it against the same
provider fails the same way until somebody tops up. What this module does:

* **Detects** such an answer conservatively (:func:`is_billing_refusal`). The
  status alone is not trusted, because providers disagree about it: one answers
  "Insufficient Balance." with a 401, OpenAI answers ``insufficient_quota`` with
  a 429, Anthropic answers "credit balance is too low" with a 400. A bare 429 or
  403 is a rate limit or a policy, so those count only when the body says
  billing. 402 is "Payment Required" and counts on its own.
* **Marks** the deployment provider (``providers.out_of_credit_at``).
  Bring-your-own-key providers are not marked: no alias can name them, and their
  owner pays them.
* **Skips** a marked provider as an alias target (:func:`filter_marked`), except
  that one real request per :data:`PROBE_SECONDS` is let through; a success
  clears the mark (:func:`clear`). A direct call to the provider is never
  blocked, so it is also a probe.
* **Announces** each incident once, by mail to the administrators
  (:class:`CreditNotifier`), through the mail configuration every other message
  here uses. A poller sends it, off the request path, from the durable
  ``credit_notified_at`` mark, so a restart neither loses nor repeats it.

The error the caller receives is untouched: this only observes it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Sequence
from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import CursorResult, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.config import Settings
from gateway.email_config import effective_smtp
from gateway.mail import send_mail_async
from gateway.models import Provider, UsageRecord, UsageStatus, User
from gateway.secrets import SecretBox
from gateway.types import utcnow

if TYPE_CHECKING:
    from gateway.routing import Candidate

logger = logging.getLogger(__name__)

#: While a provider is marked, one real request in this many seconds is let
#: through to find out whether it has been topped up.
PROBE_SECONDS = 600

#: Statuses a billing refusal arrives with, across providers. 402 is trusted on
#: its own; the rest need the words below.
_STATUSES = frozenset({400, 401, 402, 403, 429})

#: Phrases (lower case) that say "no credit", in any provider's words. Matched
#: against the error's ``code``, ``type`` and ``message`` only, never the whole
#: body, so a prompt echoed back in a message cannot trip it.
_PHRASES = (
    "insufficient balance",
    "insufficient_quota",
    "insufficient quota",
    "insufficient credit",
    "insufficient funds",
    "exceeded your current quota",
    "out of credits",
    "credit balance is too low",
    "billing_hard_limit_reached",
)

#: Phrases only one plugin's counterparty uses, where the generic list would be
#: too loose to carry them.
_PLUGIN_PHRASES: dict[str, tuple[str, ...]] = {
    "anthropic": ("purchase credits", "plans & billing"),
}


def _rows(result: Any) -> int:
    return cast(CursorResult[Any], result).rowcount or 0


def _error_text(content: Any, message: str | None) -> str:
    parts: list[str] = [message or ""]
    if isinstance(content, dict):
        error = content.get("error", content)
        if isinstance(error, dict):
            parts += [str(error.get(k) or "") for k in ("code", "type", "message")]
        elif isinstance(error, str):
            parts.append(error)
        elif isinstance(content.get("message"), str):
            parts.append(content["message"])
    return " ".join(parts).lower()


def is_billing_refusal(
    status_code: int, content: Any = None, message: str | None = None, *, plugin: str | None = None
) -> bool:
    """Whether an upstream error says the account here has no credit."""
    if status_code == 402:
        return True
    if status_code not in _STATUSES:
        return False
    text = _error_text(content, message)
    phrases = _PHRASES + _PLUGIN_PHRASES.get(plugin or "", ())
    return any(phrase in text for phrase in phrases)


async def mark(session_factory: async_sessionmaker[AsyncSession], provider_id: Any) -> bool:
    """Record a billing refusal from this provider. True when it began an incident.

    The first refusal sets ``out_of_credit_at``; a later one (a failed probe)
    only moves ``credit_probe_at``, so the incident keeps its start time and is
    announced once. Both are single conditional UPDATEs, so two concurrent
    refusals cannot both start the incident.
    """
    now = utcnow()
    async with session_factory() as session:
        began = await session.execute(
            update(Provider)
            .where(
                Provider.id == provider_id,
                Provider.owner_id.is_(None),
                Provider.out_of_credit_at.is_(None),
            )
            .values(out_of_credit_at=now, credit_probe_at=now, credit_notified_at=None)
        )
        if _rows(began):
            await session.commit()
            return True
        await session.execute(
            update(Provider)
            .where(
                Provider.id == provider_id,
                Provider.owner_id.is_(None),
                Provider.out_of_credit_at.is_not(None),
            )
            .values(credit_probe_at=now)
        )
        await session.commit()
        return False


async def clear(session: AsyncSession, provider_id: Any) -> None:
    """A request succeeded: the provider has credit again."""
    await session.execute(
        update(Provider)
        .where(Provider.id == provider_id, Provider.out_of_credit_at.is_not(None))
        .values(out_of_credit_at=None, credit_probe_at=None, credit_notified_at=None)
    )
    await session.commit()


async def filter_marked(session: AsyncSession, candidates: Sequence[Candidate]) -> list[Candidate]:
    """Drop alias targets whose provider is out of credit, except one probe.

    A marked provider stays only when it wins the probe (an atomic claim on
    ``credit_probe_at``, so concurrent requests let exactly one through). If
    that would leave nothing, the marked targets are kept: the caller then gets
    the provider's own error, as it would for a single-target alias, rather than
    a "no available target" that hides the cause.
    """
    marked = [c for c in candidates if _marked(c)]
    if not marked:
        return list(candidates)
    now = utcnow()
    cutoff = now - timedelta(seconds=PROBE_SECONDS)
    kept: list[Candidate] = []
    claimed: set[Any] = set()
    for candidate in candidates:
        provider = candidate.target.provider
        if not _marked(candidate) or provider is None:
            kept.append(candidate)
            continue
        if provider.id in claimed:
            kept.append(candidate)
            continue
        won = await session.execute(
            update(Provider)
            .where(
                Provider.id == provider.id,
                Provider.out_of_credit_at.is_not(None),
                Provider.credit_probe_at <= cutoff,
            )
            .values(credit_probe_at=now)
        )
        if _rows(won):
            claimed.add(provider.id)
            kept.append(candidate)
    await session.commit()
    return kept or list(candidates)


def _marked(candidate: Candidate) -> bool:
    provider = candidate.target.provider
    return provider is not None and provider.out_of_credit_at is not None


class CreditNotifier:
    """Mails the administrators, once, when a provider runs out of credit."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        secrets: SecretBox,
        *,
        refresh_seconds: float = 30.0,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._secrets = secrets
        self._refresh_seconds = refresh_seconds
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
            await asyncio.sleep(self._refresh_seconds)
            try:
                await self.notify_once()
            except Exception:
                logger.exception("out-of-credit notification pass failed")

    async def notify_once(self) -> int:
        """Announce every marked provider not yet announced. Returns how many."""
        async with self._session_factory() as session:
            pending = (
                await session.execute(
                    select(Provider.id, Provider.name, Provider.out_of_credit_at).where(
                        Provider.out_of_credit_at.is_not(None),
                        Provider.credit_notified_at.is_(None),
                        Provider.owner_id.is_(None),
                    )
                )
            ).all()
            if not pending:
                return 0
            admins = list(
                (
                    await session.scalars(
                        select(User.email).where(User.is_admin.is_(True), User.email.is_not(None))
                    )
                ).all()
            )
            effective = await effective_smtp(session, self._settings, self._secrets)
            # Claim each incident before sending: a crash or a slow mail server
            # then costs one email, never a flood of repeats. Skipped (and said
            # so) when mail is not configured: the console badge still shows it.
            sent = 0
            for provider_id, name, since in pending:
                claim = await session.execute(
                    update(Provider)
                    .where(Provider.id == provider_id, Provider.credit_notified_at.is_(None))
                    .values(credit_notified_at=utcnow())
                )
                if not _rows(claim):
                    continue
                await session.commit()
                if not effective.usable or not admins:
                    logger.warning(
                        "provider %r is out of credit; no administrator was mailed (%s)",
                        name,
                        "email is not configured" if not effective.usable else "no administrators",
                    )
                    continue
                subject, body = await _alert(session, provider_id, name, since)
                for address in filter(None, admins):
                    try:
                        await send_mail_async(
                            effective.to_smtp_settings(),
                            address,
                            subject,
                            body,
                        )
                        sent += 1
                    except Exception:
                        logger.exception("out-of-credit mail to %s failed", address)
            return sent


async def _alert(session: AsyncSession, provider_id: Any, name: str, since: Any) -> tuple[str, str]:
    """The subject and text of the mail, quoting the refusal that started the incident.

    The provider's words are the evidence: a refusal for one model's own
    subscription reads very differently from an empty account, and the mail
    cannot tell them apart, so it says what was refused and leaves the
    judgement to the reader.
    """
    refusal = (
        await session.execute(
            select(UsageRecord.model_name, UsageRecord.upstream_status, UsageRecord.error_message)
            .where(
                UsageRecord.provider_id == provider_id,
                UsageRecord.status == UsageStatus.UPSTREAM_ERROR,
                UsageRecord.created_at <= since,
            )
            .order_by(UsageRecord.created_at.desc())
            .limit(1)
        )
    ).first()
    lines = [
        f'The provider "{name}" refused a request for what looks like a billing reason '
        f"(first seen {since:%Y-%m-%d %H:%M} UTC)."
    ]
    if refusal is not None:
        model_name, status, message = refusal
        lines.append(
            f"The refused model was {model_name or 'unknown'}; the provider answered "
            f"{status or 'an error'}: {(message or 'no message')[:400]}"
        )
    lines.append(
        "The account may be out of credit, but a refusal can also be about one model "
        "only (for example one that needs its own subscription at the provider), while "
        "the account still has credit."
    )
    lines.append(
        "While the mark lasts, aliases skip the provider's models and try it again every "
        f"{PROBE_SECONDS // 60} minutes; it is marked in the console, on the Providers "
        "screen. If the account is fine, use Mark healthy there. Otherwise top up the "
        "account at the provider: the mark clears with the next successful request."
    )
    return f"Provider refused for billing: {name}", "\n\n".join(lines)
