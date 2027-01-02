"""In-memory provider catalogue state with zero-restart hot reload.

Follows the exact design of ``PrivacyState`` and ``RouteDefaults``:
- Request path reads ``request.app.state.catalogue`` (immutable ``Catalogue``, zero SQL queries).
- Startup loads built-in and ``GATEWAY_PROVIDERS_DIR`` files synchronously and fails fast on
  invalid files (preserving the strict startup guarantee).
- Console entries in ``provider_catalogue_entries`` are layered on top (``builtin`` < ``override``
  < ``console``) via ``refresh()``, called once at startup, immediately after every admin write
  on the serving worker, and every 10 seconds on all workers via ``PeriodicService``.
- Changes to files in ``GATEWAY_PROVIDERS_DIR`` are also detected via cheap ``stat()``
  fingerprinting and reloaded safely at runtime (a broken edit keeps the last valid file layer
  and surfaces ``file_reload_error`` rather than crashing a running gateway).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.catalogue import (
    BUILTIN_DIR,
    CONSOLE,
    DEFAULT_OVERRIDE_DIR,
    EMPTY,
    OVERRIDE,
    Catalogue,
    CatalogueError,
    EntryPatch,
    Origin,
    _read_dir,
    merge_patches,
    parse_entry_patch_dict,
    read_file_layers,
    validate_console_patch,
)
from gateway.loops import POLLER_STOP_GRACE_SECONDS, PeriodicService
from gateway.models import ProviderCatalogueEntry

logger = logging.getLogger(__name__)

DEFAULT_REFRESH_SECONDS = 10.0

_SUFFIXES = (".yaml", ".yml")

FileFingerprint = tuple[tuple[str, int, int], ...] | None
DbFingerprint = tuple[tuple[str, str], ...]


def _schema_missing(exc: Exception) -> bool:
    text = str(exc).lower()
    return "provider_catalogue_entries" in text and (
        "no such table" in text or "does not exist" in text
    )


def _dir_fingerprint(directory: Path | None) -> FileFingerprint:
    """Cheap stat fingerprint of YAML files in *directory*, or None if absent."""
    if directory is None or not directory.is_dir():
        return None
    items: list[tuple[str, int, int]] = []
    try:
        for path in sorted(directory.iterdir()):
            if path.is_file() and path.suffix in _SUFFIXES:
                st = path.stat()
                items.append((path.name, st.st_mtime_ns, st.st_size))
    except OSError:
        return None
    return tuple(items)


class CatalogueState(PeriodicService):
    """Owns the merged 3-layer provider catalogue and hot-reloads it per worker."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        *,
        builtin_dir: Path | None = None,
        override_dir: str | Path | None = None,
        on_change: Callable[[Catalogue], None] | None = None,
        refresh_seconds: float = DEFAULT_REFRESH_SECONDS,
    ) -> None:
        super().__init__(
            "catalogue-poll",
            refresh_seconds,
            failure_message="the provider catalogue poller raised; continuing",
            stop_grace=POLLER_STOP_GRACE_SECONDS,
            failure_level=logging.WARNING,
        )
        self._session_factory = session_factory
        self._builtin_dir = builtin_dir if builtin_dir is not None else BUILTIN_DIR
        self._override_dir_arg = override_dir
        self._override_path = Path(override_dir) if override_dir else DEFAULT_OVERRIDE_DIR
        self._on_change = on_change

        self._builtin_patches: tuple[tuple[Origin, EntryPatch], ...] = ()
        self._override_patches: tuple[tuple[Origin, EntryPatch], ...] = ()
        self._base_sources: tuple[str, ...] = ()
        self._base_ids: frozenset[str] = frozenset()

        self._console_payloads: dict[str, dict[str, Any]] = {}
        self._override_fp: FileFingerprint = None
        self._db_fp: DbFingerprint | None = None

        self.catalogue: Catalogue = EMPTY
        self.file_reload_error: str | None = None
        self.bad_rows: list[str] = []

    def attach_session_factory(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        """Attach the DB session factory once the engine has been created."""
        self._session_factory = session_factory

    def load_files_initial(self) -> Catalogue:
        """Load built-in + operator files synchronously at startup. Raises ``CatalogueError``."""
        builtin_patches, override_patches, sources = read_file_layers(
            builtin_dir=self._builtin_dir,
            override_dir=self._override_dir_arg,
        )
        self._builtin_patches = tuple(builtin_patches)
        self._override_patches = tuple(override_patches)
        self._base_sources = sources
        self._base_ids = frozenset(p.id for _, p in (*builtin_patches, *override_patches))
        self._override_fp = _dir_fingerprint(self._override_path)

        initial = merge_patches((*builtin_patches, *override_patches), sources=sources)
        logger.info(
            "provider catalogue: %d entries from %s", len(initial.entries), ", ".join(sources)
        )
        self.catalogue = initial
        if self._on_change is not None:
            self._on_change(initial)
        return initial

    def base_patches(self) -> tuple[tuple[Origin, EntryPatch], ...]:
        """All built-in + override file patches currently in force."""
        return (*self._builtin_patches, *self._override_patches)

    def base_patches_for(self, entry_id: str) -> list[tuple[Origin, EntryPatch]]:
        return [pair for pair in self.base_patches() if pair[1].id == entry_id]

    def has_base_entry(self, entry_id: str) -> bool:
        return entry_id in self._base_ids

    def has_console_entry(self, entry_id: str) -> bool:
        return entry_id in self._console_payloads

    def console_payload_for(self, entry_id: str) -> dict[str, Any] | None:
        raw = self._console_payloads.get(entry_id)
        return dict(raw) if raw is not None else None

    @property
    def console_count(self) -> int:
        return len(self._console_payloads)

    def _reload_override_dir(self) -> bool:
        """Re-read ``override_dir`` safely at runtime. Returns True if patches changed."""
        if not self._override_path.is_dir():
            if self._override_patches:
                self.file_reload_error = (
                    f"override directory {self._override_path} is no longer available; "
                    "keeping previous files"
                )
                logger.warning(
                    "provider catalogue override directory %s disappeared; keeping previous files",
                    self._override_path,
                )
                return False
            self.file_reload_error = None
            return False
        try:
            new_override = tuple(
                (Origin(OVERRIDE, f), p) for f, p in _read_dir(self._override_path, OVERRIDE)
            )
            # Verify the combined file layers still merge cleanly before accepting.
            merge_patches((*self._builtin_patches, *new_override))
        except CatalogueError as exc:
            self.file_reload_error = str(exc)
            logger.warning(
                "provider catalogue override directory reload failed; keeping previous files:\n%s",
                exc,
            )
            return False
        self._override_patches = new_override
        self._base_ids = frozenset(p.id for _, p in (*self._builtin_patches, *new_override))
        sources: list[str] = []
        if self._builtin_dir.is_dir():
            sources.append(str(self._builtin_dir))
        sources.append(str(self._override_path))
        self._base_sources = tuple(sources)
        self.file_reload_error = None
        return True

    def _build_catalogue(self, rows: Sequence[ProviderCatalogueEntry]) -> Catalogue:
        bad: list[str] = []
        console_patches: list[tuple[Origin, EntryPatch]] = []
        console_payloads: dict[str, dict[str, Any]] = {}
        base = self.base_patches()

        for row in rows:
            raw = {"id": row.id, **(row.payload or {})}
            try:
                patch = parse_entry_patch_dict(raw, label=f"console {row.id}")
                # Validate each console row independently so one bad row cannot break others.
                validate_console_patch(base, patch)
            except CatalogueError as exc:
                reason = exc.errors[0] if exc.errors else str(exc)
                bad.append(f"{row.id}: {reason}")
                logger.error("skipping unreadable console catalogue entry %r: %s", row.id, reason)
                continue
            console_patches.append((Origin(CONSOLE, row.id), patch))
            console_payloads[row.id] = dict(row.payload or {})

        self.bad_rows = bad
        self._console_payloads = console_payloads
        sources = (*self._base_sources, "console") if console_patches else self._base_sources
        return merge_patches((*base, *console_patches), sources=sources)

    async def refresh(self, *, force: bool = False) -> bool:
        """Check file mtimes and DB rows; rebuild & swap ``catalogue`` if anything changed."""
        file_fp = _dir_fingerprint(self._override_path)
        file_changed = file_fp != self._override_fp

        rows: list[ProviderCatalogueEntry] = []
        db_fp: DbFingerprint = ()
        if self._session_factory is not None:
            try:
                async with self._session_factory() as session:
                    rows = list(
                        (
                            await session.execute(
                                select(ProviderCatalogueEntry).order_by(ProviderCatalogueEntry.id)
                            )
                        )
                        .scalars()
                        .all()
                    )
                db_fp = tuple((row.id, row.updated_at.isoformat()) for row in rows)
            except Exception as exc:
                if _schema_missing(exc):
                    return False
                logger.warning("could not refresh provider catalogue from database", exc_info=True)
                return False

        db_changed = db_fp != self._db_fp
        if not force and not file_changed and not db_changed:
            return False

        if file_changed or force:
            self._reload_override_dir()
            self._override_fp = file_fp

        merged = self._build_catalogue(rows)
        self._db_fp = db_fp
        self.catalogue = merged
        if self._on_change is not None:
            self._on_change(merged)
        logger.info(
            "provider catalogue refreshed: %d entries (%d console)",
            len(merged.entries),
            len(self._console_payloads),
        )
        return True

    def start(self) -> None:
        if self._session_factory is not None or self._override_path.is_dir():
            super().start()

    async def run_pass(self) -> None:
        await self.refresh()
