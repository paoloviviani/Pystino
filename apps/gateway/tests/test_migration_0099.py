"""Migration 0099: the error mode is set on aliases only.

A served model's value is cleared; an alias keeps its own. The downgrade changes nothing.
"""

from __future__ import annotations

import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

from test_migration_0067 import _alembic

T0 = "2026-12-20 12:00:00.000000"


def _insert(conn: sqlite3.Connection, name: str, *, is_alias: bool, mode: str | None) -> None:
    # A served model has a provider and an upstream name, an alias neither (a table check).
    provider = None if is_alias else conn.execute("SELECT id FROM providers LIMIT 1").fetchone()[0]
    conn.execute(
        "INSERT INTO models (id, name, provider_id, upstream_model, created_at, updated_at, "
        "is_alias, route_error_mode) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, name, provider, None if is_alias else "up", T0, T0, int(is_alias), mode),
    )


def _modes(path: Path) -> dict[str, str | None]:
    # Only the rows a test inserted: the seed migrations add their own models.
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute("SELECT name, route_error_mode FROM models WHERE name LIKE 't-%'")
        return dict(rows)


def test_a_served_models_value_is_cleared_and_an_aliass_kept(tmp_path: Path) -> None:
    path = tmp_path / "m.db"
    url = f"sqlite+aiosqlite:///{path}"
    assert _alembic(url, "upgrade", "0098").returncode == 0
    with closing(sqlite3.connect(path)) as conn:
        _insert(conn, "t-served-all", is_alias=False, mode="all")
        _insert(conn, "t-served-unset", is_alias=False, mode=None)
        _insert(conn, "t-alias-pass", is_alias=True, mode="passthrough")
        _insert(conn, "t-alias-unset", is_alias=True, mode=None)
        conn.commit()
    up = _alembic(url, "upgrade", "0099")
    assert up.returncode == 0, up.stderr[-2000:]
    assert _modes(path) == {
        "t-served-all": None,
        "t-served-unset": None,
        "t-alias-pass": "passthrough",
        "t-alias-unset": None,
    }


def test_it_downgrades_without_touching_data(tmp_path: Path) -> None:
    path = tmp_path / "m.db"
    url = f"sqlite+aiosqlite:///{path}"
    assert _alembic(url, "upgrade", "0099").returncode == 0
    with closing(sqlite3.connect(path)) as conn:
        _insert(conn, "t-alias-all", is_alias=True, mode="all")
        conn.commit()
    assert _alembic(url, "downgrade", "0098").returncode == 0
    assert _modes(path) == {"t-alias-all": "all"}
