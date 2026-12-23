"""Migration 0101: the price per million characters.

Additive, one nullable column; the downgrade drops it and the schema upgrades
again to head afterwards.
"""

from __future__ import annotations

from pathlib import Path

from test_migration_0067 import _alembic
from test_migration_0075 import _columns


def test_up_and_down_on_sqlite(tmp_path: Path) -> None:
    path = tmp_path / "m.db"
    url = f"sqlite+aiosqlite:///{path}"
    assert _alembic(url, "upgrade", "0100").returncode == 0
    assert "per_mchar" not in _columns(path, "model_prices")

    up = _alembic(url, "upgrade", "0101")
    assert up.returncode == 0, up.stderr[-2000:]
    assert "per_mchar" in _columns(path, "model_prices")

    down = _alembic(url, "downgrade", "0100")
    assert down.returncode == 0, down.stderr[-2000:]
    assert "per_mchar" not in _columns(path, "model_prices")
    assert _alembic(url, "upgrade", "head").returncode == 0
