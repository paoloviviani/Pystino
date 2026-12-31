"""Migration 0102: a group granted exactly one usable search backend searches with it."""

from __future__ import annotations

import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

from test_migration_0067 import _alembic

T0 = "2026-12-31 12:00:00.000000"


def _provider(
    conn: sqlite3.Connection, name: str, *, active: bool = True, held: bool = False
) -> str:
    key = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO providers (id, name, base_url, api_key_encrypted, api_key_hint, "
        "extra_headers, is_active, admin_disabled, kind, created_at, updated_at) "
        "VALUES (?, ?, 'http://x', '', '', '{}', ?, ?, 'search', ?, ?)",
        (key, name, int(active), int(held), T0, T0),
    )
    return key


def _model(
    conn: sqlite3.Connection,
    name: str,
    provider: str | None,
    *,
    kind: str = "search",
    active: bool = True,
    held: bool = False,
) -> str:
    """A served model, or an alias when ``provider`` is None (a table check)."""
    key = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO models (id, name, provider_id, upstream_model, kind, is_alias, is_active, "
        "admin_disabled, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            key,
            name,
            provider,
            None if provider is None else "up",
            kind,
            int(provider is None),
            int(active),
            int(held),
            T0,
            T0,
        ),
    )
    return key


def _target(conn: sqlite3.Connection, alias: str, target: str, position: int = 0) -> None:
    conn.execute(
        "INSERT INTO model_route_targets (id, alias_id, target_model_id, position, weight, "
        "created_at) VALUES (?, ?, ?, ?, 1, ?)",
        (uuid.uuid4().hex, alias, target, position, T0),
    )


def _group(conn: sqlite3.Connection, name: str, *granted: str, chosen: str | None = None) -> None:
    key = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO groups (id, name, source, search_model_id, created_at, updated_at) "
        "VALUES (?, ?, 'manual', ?, ?, ?)",
        (key, name, chosen, T0, T0),
    )
    for model in granted:
        conn.execute(
            "INSERT INTO group_model_access (group_id, model_id, created_at) VALUES (?, ?, ?)",
            (key, model, T0),
        )


def _defaults(path: Path) -> dict[str, str | None]:
    with closing(sqlite3.connect(path)) as conn:
        return dict(
            conn.execute(
                "SELECT g.name, m.name FROM groups g "
                "LEFT JOIN models m ON m.id = g.search_model_id WHERE g.name LIKE 't-%'"
            )
        )


def test_the_one_usable_granted_backend_becomes_the_default(tmp_path: Path) -> None:
    path = tmp_path / "m.db"
    url = f"sqlite+aiosqlite:///{path}"
    assert _alembic(url, "upgrade", "0101").returncode == 0
    with closing(sqlite3.connect(path)) as conn:
        jina = _model(conn, "jina", _provider(conn, "jina"))
        linkup = _model(conn, "linkup", _provider(conn, "linkup"))
        retired = _model(conn, "retired", _provider(conn, "retired"), active=False)
        held = _model(conn, "held", _provider(conn, "held"), held=True)
        dark = _model(conn, "dark", _provider(conn, "dark", active=False))
        banned = _model(conn, "banned", _provider(conn, "banned", held=True))
        alias = _model(conn, "web", None)
        chat = _model(conn, "chat", _provider(conn, "chat"), kind="chat")
        # One dead target and one live one: the alias serves.
        _target(conn, alias, retired)
        _target(conn, alias, linkup, 1)
        orphan = _model(conn, "orphan", None)
        broken = _model(conn, "broken", None)
        for position, dead in enumerate((retired, held, dark, banned)):
            _target(conn, broken, dead, position)

        _group(conn, "t-none")
        _group(conn, "t-one", jina, chat)
        _group(conn, "t-alias", alias)
        _group(conn, "t-several", jina, linkup)
        _group(conn, "t-set", jina, chosen=linkup)
        _group(conn, "t-mixed", jina, retired, held, dark, banned)
        _group(conn, "t-unusable", retired, held, dark, banned)
        _group(conn, "t-chat", chat)
        _group(conn, "t-dead-alias", orphan)
        _group(conn, "t-broken-alias", broken)
        _group(conn, "t-alias-beside", jina, broken, orphan)
        conn.commit()

    up = _alembic(url, "upgrade", "0102")
    assert up.returncode == 0, up.stderr[-2000:]
    expected = {
        "t-none": None,
        "t-one": "jina",
        "t-alias": "web",
        "t-several": None,
        "t-set": "linkup",
        "t-mixed": "jina",
        "t-unusable": None,
        "t-chat": None,
        "t-dead-alias": None,
        "t-broken-alias": None,
        "t-alias-beside": "jina",
    }
    assert _defaults(path) == expected
    with closing(sqlite3.connect(path)) as conn:
        # Data only: nothing is granted or revoked.
        assert conn.execute("SELECT count(*) FROM group_model_access").fetchone()[0] == 21

    assert _alembic(url, "downgrade", "0101").returncode == 0
    assert _defaults(path) == expected
