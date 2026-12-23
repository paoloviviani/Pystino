"""Migration 0100: the unused ``subject_claim`` goes, and the providers stay as they were."""

from __future__ import annotations

import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

from test_migration_0067 import _alembic

T0 = "2026-12-23 12:00:00.000000"


def _provider(path: Path) -> dict[str, Any]:
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM identity_providers WHERE name = 't-idp'")
        return dict(rows.fetchone())


def _insert(path: Path) -> None:
    """A provider with every column that has no default filled in."""
    with closing(sqlite3.connect(path)) as conn:
        values: dict[str, Any] = {"name": "t-idp", "issuer": "https://idp.example", "kind": "okta"}
        for _, name, kind, notnull, default, _ in conn.execute(
            "PRAGMA table_info(identity_providers)"
        ):
            if name in values or not notnull or default is not None:
                continue
            if name == "id":
                values[name] = uuid.uuid4().hex
            elif "JSON" in kind:
                values[name] = "[]"
            elif "DATETIME" in kind or "TIMESTAMP" in kind:
                values[name] = T0
            elif "CHAR" in kind or "TEXT" in kind:
                values[name] = "x"
            else:
                values[name] = 0
        marks = ", ".join("?" * len(values))
        conn.execute(
            f"INSERT INTO identity_providers ({', '.join(values)}) VALUES ({marks})",  # noqa: S608
            list(values.values()),
        )
        conn.commit()


def test_the_column_goes_and_comes_back_with_its_default(tmp_path: Path) -> None:
    path = tmp_path / "m.db"
    url = f"sqlite+aiosqlite:///{path}"
    assert _alembic(url, "upgrade", "0099").returncode == 0
    _insert(path)
    before = _provider(path)
    assert before.pop("subject_claim") == "sub"

    up = _alembic(url, "upgrade", "0100")
    assert up.returncode == 0, up.stderr[-2000:]
    assert _provider(path) == before

    down = _alembic(url, "downgrade", "0099")
    assert down.returncode == 0, down.stderr[-2000:]
    assert _provider(path) == {**before, "subject_claim": "sub"}
