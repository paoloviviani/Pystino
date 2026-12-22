"""Async engine and session management."""

from __future__ import annotations

from typing import Any

from sqlalchemy import event
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import ConnectionPoolEntry, StaticPool

from gateway.config import Settings


def create_engine(settings: Settings) -> AsyncEngine:
    """Build the async engine for the configured database."""
    kwargs: dict[str, Any] = {
        "echo": settings.database_echo,
        "pool_pre_ping": True,
    }

    if settings.database_url.startswith("sqlite"):
        # Tests only. SQLite has no pool sizing and needs FK enforcement turned
        # on explicitly, or ON DELETE clauses are silently ignored.
        if ":memory:" in settings.database_url:
            # Each new connection to ":memory:" gets its *own* empty database, so
            # without a single pooled connection the schema created by one session
            # is invisible to the next.
            kwargs["poolclass"] = StaticPool
            kwargs["connect_args"] = {"check_same_thread": False}
        engine = create_async_engine(settings.database_url, **kwargs)

        @event.listens_for(engine.sync_engine, "connect")
        def _configure_sqlite(
            dbapi_connection: DBAPIConnection, _record: ConnectionPoolEntry
        ) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            # Durability is worth nothing to a database in a temp directory that
            # is deleted at teardown, and it is expensive: the suite builds this
            # schema once per test — 24 tables and 32 indexes — and `synchronous
            # =FULL` fsyncs its way through them in 987ms against 85ms with the
            # fsyncs off, measured on the 5-core host. That was 91% of every
            # test's setup. Neither pragma changes semantics: transactions,
            # rollback and the FK enforcement above all behave the same, and
            # what is lost is only the guarantee that the file survives losing
            # power mid-write, which no test asks for.
            cursor.execute("PRAGMA synchronous=OFF")
            cursor.execute("PRAGMA journal_mode=MEMORY")
            cursor.close()

        return engine

    return create_async_engine(
        settings.database_url,
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
        **kwargs,
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        engine,
        expire_on_commit=False,  # objects stay usable after commit inside a request
        autoflush=False,
    )


async def release_connection(session: AsyncSession) -> None:
    """Give the session's pooled connection back before the request goes on.

    A session holds its connection from its first query until its transaction
    ends, and a request's session (``deps.get_session``) lives until the
    response has been sent. So a request that only reads and then waits on a
    provider keeps a connection for the whole generation, and one that opens a
    *second* session on the way (the usage recorder, the exchange rates, the
    database counters) deadlocks under load: once every connection is held by a
    request waiting for its second, they all fail when the pool times out. Call
    this before either.

    A commit, not a rollback or a close: ``expire_on_commit`` is off, so the rows
    already loaded stay readable, where a rollback would expire them and a close
    would detach them. The session stays usable and takes a connection again at
    its next query. Never call it with a change pending that must not be saved
    yet.
    """
    if session.in_transaction():
        await session.commit()
