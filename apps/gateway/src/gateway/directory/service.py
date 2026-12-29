"""Running a provider's sync: on demand, and on a schedule; never two workers' ticks at once."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.capabilities import load_defaults
from gateway.config import Settings
from gateway.directory.adapters import AdapterError, build_adapter
from gateway.directory.authelia_users import UsersFile
from gateway.directory.engine import SyncReport, apply_entries, record_run
from gateway.identity_registry import active_bundled_provider, record_from_row
from gateway.loops import PeriodicService
from gateway.models import DirectoryEntry, DirectorySyncRun, IdentityProvider, User
from gateway.secrets import SecretBox
from gateway.types import utcnow

logger = logging.getLogger(__name__)

PULL_ADAPTERS = ("authelia_file",)


def decrypt_config(row: IdentityProvider, secrets: SecretBox) -> str | None:
    return secrets.decrypt(row.sync_config_encrypted) if row.sync_config_encrypted else None


def bundled_users_file(row: IdentityProvider, secrets: SecretBox) -> UsersFile:
    """The path lives in the provider's own sync-config blob (the same one
    `decrypt_config` reads for pull-adapter settings), defaulting to the
    compose mount point. Shared by the bundled-user admin routes and the
    first-start migration (§13.4), so both resolve the same file."""
    config = json.loads(decrypt_config(row, secrets) or "{}")
    return UsersFile(Path(config.get("path") or "/authelia/users_database.yml"))


async def drop_orphaned_entry(session: AsyncSession, provider_id: uuid.UUID, login: str) -> None:
    """Free a bundled login name for a login just created under it.

    The users file refuses a name it holds, so once it has taken the new one, an
    entry with this name and no user is what a deleted user left behind."""
    await session.execute(
        delete(DirectoryEntry).where(
            DirectoryEntry.provider_id == provider_id,
            DirectoryEntry.external_id == login,
            DirectoryEntry.user_id.is_(None),
        )
    )


async def bundled_entry_for(
    session: AsyncSession, user: User
) -> tuple[IdentityProvider, DirectoryEntry] | None:
    """This user's entry under the *currently enabled* bundled provider, and
    that provider itself — never a stale entry left over from a provider row
    an IdP switch disabled (ADR 0093 §2 keeps every old row, never deletes
    it). Returned together, rather than making a caller re-fetch the
    provider it just implied, so there is no second query that could in
    principle answer differently and nothing to `assert` about it staying
    the same between the two.
    """
    provider = await active_bundled_provider(session)
    if provider is None:
        return None
    entry = (
        await session.execute(
            select(DirectoryEntry).where(
                DirectoryEntry.provider_id == provider.id, DirectoryEntry.user_id == user.id
            )
        )
    ).scalar_one_or_none()
    return (provider, entry) if entry is not None else None


async def run_pull(
    session_factory: async_sessionmaker[AsyncSession],
    secrets: SecretBox,
    http: Any,
    settings: Settings,
    provider_id: uuid.UUID,
    *,
    trigger: str,
    dry_run: bool,
    force: bool = False,
    started_by: uuid.UUID | None = None,
) -> tuple[SyncReport, DirectorySyncRun]:
    """List the directory and apply it. The first run of an adapter is a dry run.

    "First run is a dry run" is enforced here, not in the console: until an
    administrator has looked at what the adapter would do and confirmed it,
    no scheduled or manual run may change an account.
    """
    started = utcnow()
    async with session_factory() as session:
        row = await session.get(IdentityProvider, provider_id)
        if row is None:
            raise LookupError(f"no identity provider {provider_id}")
        record = record_from_row(row, secrets)
        config = decrypt_config(row, secrets)
    if record.sync_adapter not in PULL_ADAPTERS:
        raise AdapterError(f"{record.sync_adapter!r} is not a pull adapter")
    if not record.sync_confirmed:
        dry_run = True
    try:
        entries = await build_adapter(record, config, http).list_entries()
    except (AdapterError, OSError, ValueError, KeyError) as exc:
        report = SyncReport(status="failed", dry_run=dry_run, error=str(exc))
    else:
        async with session_factory() as session:
            try:
                report = await apply_entries(
                    session,
                    record,
                    entries,
                    settings=settings.oidc,
                    dry_run=dry_run,
                    full=True,
                    force=force,
                    defaults=await load_defaults(session, settings),
                )
            except Exception as exc:  # recorded, not raised: a run's outcome is data
                await session.rollback()
                logger.exception("directory sync for %s failed", record.name)
                report = SyncReport(status="failed", dry_run=dry_run, error=str(exc))
    async with session_factory() as session:
        run = await record_run(
            session, provider_id, report, trigger=trigger, started_at=started, started_by=started_by
        )
    return report, run


class DirectoryScheduler(PeriodicService):
    """Runs due pulls. A Postgres advisory lock (`loops.advisory_lock`) keeps two
    workers from running a tick concurrently; it replaced a per-provider Valkey lock that was
    a no-op without Valkey and could expire under a long sync."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        secrets: SecretBox,
        http: Any,
        settings: Settings,
        *,
        tick_seconds: float = 60.0,
    ) -> None:
        super().__init__(
            "directory-sync",
            tick_seconds,
            exclusive=session_factory,
            failure_message="directory scheduler tick failed",
            failure_level=logging.WARNING,
        )
        self._session_factory = session_factory
        self._secrets = secrets
        self._http = http
        self._settings = settings

    async def run_pass(self) -> None:
        await self.run_due()

    async def run_due(self) -> list[uuid.UUID]:
        now = utcnow()
        due: list[uuid.UUID] = []
        async with self._session_factory() as session:
            rows = (
                (
                    await session.execute(
                        select(IdentityProvider).where(
                            IdentityProvider.is_enabled.is_(True),
                            IdentityProvider.sync_adapter.in_(PULL_ADAPTERS),
                            IdentityProvider.sync_confirmed.is_(True),
                            IdentityProvider.sync_interval_minutes > 0,
                        )
                    )
                )
                .scalars()
                .all()
            )
            for row in rows:
                last = (
                    await session.execute(
                        select(DirectorySyncRun.started_at)
                        .where(DirectorySyncRun.provider_id == row.id)
                        .order_by(DirectorySyncRun.started_at.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if last is not None and last.tzinfo is None:
                    last = last.replace(tzinfo=UTC)  # SQLite hands back naive values
                if last is None or now - last >= timedelta(minutes=row.sync_interval_minutes):
                    due.append(row.id)
        ran = []
        for provider_id in due:
            await run_pull(
                self._session_factory,
                self._secrets,
                self._http,
                self._settings,
                provider_id,
                trigger="schedule",
                dry_run=False,
            )
            ran.append(provider_id)
        return ran
