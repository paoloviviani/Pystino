"""Migration 0101: the price per million characters.

Additive, one nullable column; the downgrade drops it and the schema upgrades
again to head afterwards. It refuses, changing nothing, while there are speech
models or Kokoro providers, which the older release cannot read.
"""

from __future__ import annotations

import asyncio
import sqlite3
import uuid
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest
from test_migration_0067 import _PG, _alembic, scratch_postgres  # noqa: F401  (the fixture)
from test_migration_0075 import _columns

T0 = "2026-12-24 12:00:00"


def _provider(plugin: str) -> str:
    row_id = uuid.uuid4().hex
    return (
        "INSERT INTO providers (id, name, base_url, plugin, api_key_encrypted, "  # noqa: S608
        "api_key_hint, extra_headers, created_at, updated_at) VALUES "
        f"('{row_id}', 't-{plugin}', 'http://x/v1', '{plugin}', "
        f"'', '', '{{}}', '{T0}', '{T0}')"
    )


# An alias: a served model needs a provider, and the check does not care which it is.
_SPEECH_MODEL = (
    "INSERT INTO models (id, name, kind, is_alias, created_at, updated_at) VALUES "  # noqa: S608
    f"('{uuid.uuid4().hex}', 't-speech', 'speech', true, '{T0}', '{T0}')"
)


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


def _execute(path: Path, statement: str) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(statement)
        conn.commit()


@pytest.mark.parametrize(
    ("row", "table", "found"),
    [
        (_SPEECH_MODEL, "models", "1 speech model(s) and 0 Kokoro provider(s)"),
        (_provider("kokoro"), "providers", "0 speech model(s) and 1 Kokoro provider(s)"),
    ],
    ids=["speech-model", "kokoro-provider"],
)
def test_the_downgrade_refuses_on_sqlite(tmp_path: Path, row: str, table: str, found: str) -> None:
    path = tmp_path / "m.db"
    url = f"sqlite+aiosqlite:///{path}"
    assert _alembic(url, "upgrade", "0101").returncode == 0
    _execute(path, row)

    down = _alembic(url, "downgrade", "0100")
    assert down.returncode != 0
    assert found in down.stderr
    assert "delete them in the console first" in down.stderr
    assert "per_mchar" in _columns(path, "model_prices")

    _execute(path, f"DELETE FROM {table} WHERE name LIKE 't-%'")  # noqa: S608
    down = _alembic(url, "downgrade", "0100")
    assert down.returncode == 0, down.stderr[-2000:]


def test_the_downgrade_leaves_no_unfinished_request_the_older_release_cannot_read(
    tmp_path: Path,
) -> None:
    path = tmp_path / "m.db"
    url = f"sqlite+aiosqlite:///{path}"
    assert _alembic(url, "upgrade", "0101").returncode == 0
    for request, status in (("cut", "in_progress"), ("done", "completed")):
        _execute(
            path,
            "INSERT INTO usage_records (id, request_id, status, model_name, streamed, "  # noqa: S608
            "prompt_tokens, completion_tokens, total_tokens, cached_prompt_tokens, "
            "reasoning_tokens, usage_source, cost, currency, redacted_entity_count, "
            f"api_surface, created_at, updated_at) VALUES ('{uuid.uuid4().hex}', '{request}', "
            f"'{status}', 'm', 0, 0, 0, 0, 0, 0, 'unavailable', 0, 'EUR', 0, 'speech', "
            f"'{T0}', '{T0}')",
        )
    down = _alembic(url, "downgrade", "0100")
    assert down.returncode == 0, down.stderr[-2000:]
    with closing(sqlite3.connect(path)) as conn:
        rows = dict(conn.execute("SELECT request_id, api_surface FROM usage_records").fetchall())
    assert rows == {"cut": "transcription", "done": "speech"}


@pytest.mark.skipif(not _PG, reason="TEST_DATABASE_URL is not set")
def test_the_downgrade_refuses_on_postgres(
    scratch_postgres: Callable[[str], str],  # noqa: F811
) -> None:
    import asyncpg

    url = scratch_postgres("")
    assert _alembic(url, "upgrade", "0101").returncode == 0

    async def execute(statement: str) -> str:
        conn = await asyncpg.connect(url.replace("+asyncpg", ""))
        try:
            return str(await conn.execute(statement))
        finally:
            await conn.close()

    asyncio.run(execute(_SPEECH_MODEL))
    asyncio.run(execute(_provider("kokoro")))
    down = _alembic(url, "downgrade", "0100")
    assert down.returncode != 0
    assert "1 speech model(s) and 1 Kokoro provider(s)" in down.stderr
    # Nothing was changed: the column is still there to select.
    asyncio.run(execute("SELECT per_mchar FROM model_prices"))

    asyncio.run(execute("DELETE FROM models WHERE name = 't-speech'"))
    asyncio.run(execute("DELETE FROM providers WHERE name = 't-kokoro'"))
    down = _alembic(url, "downgrade", "0100")
    assert down.returncode == 0, down.stderr[-2000:]
