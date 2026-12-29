"""Shared fixtures.

Tests run against SQLite in memory and a fake upstream transport, so the suite
needs no PostgreSQL, no Valkey and no network. The schema is created from the ORM
metadata; the Alembic migration is verified separately (it round-trips
upgrade/downgrade in CI and under `docker compose`).

One deliberate limitation, recorded here rather than discovered later: money
columns are ``Numeric``, which SQLite cannot store natively, so exact monetary
arithmetic is tested as pure ``Decimal`` functions in ``test_cost.py``. Database
tests use values that survive a float round-trip.
"""

from __future__ import annotations

import os
import time
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    import asyncpg
import orjson
import pytest
import pytest_asyncio
from fastapi import FastAPI
from gateway.accounting.cost import TokenCounts
from gateway.config import (
    ChatSettings,
    OIDCSettings,
    QuotaSettings,
    RedactionSettings,
    Settings,
    UpstreamSettings,
)
from gateway.db import create_engine
from gateway.main import create_app, init_app_state, shutdown_app_state
from gateway.models import (
    ApiKey,
    ApiSurface,
    Base,
    Group,
    GroupModelAccess,
    IdentityProvider,
    Membership,
    MembershipSource,
    ModelDef,
    ModelPrice,
    OIDCPolicyConfig,
    Provider,
    User,
)
from gateway.oidc import OIDCClient, OIDCMetadata
from gateway.plugins import registry as plugin_registry
from gateway.plugins.base import ProviderKind, ReportedCost
from gateway.secrets import SecretBox, hint_for
from gateway.security import generate_api_key
from gateway.types import utcnow
from joserfc import jwt
from joserfc.jwk import KeySet, RSAKey
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

UPSTREAM_BASE = "http://fake-upstream/v1"


# --------------------------------------------------------------------------
# fake upstream
# --------------------------------------------------------------------------


class FakeUpstream:
    """A stand-in provider that records what we sent it.

    Recording the request body is the point: several tests assert that the
    gateway forced ``stream_options.include_usage`` and rewrote the model name,
    which is only observable from the upstream's side.
    """

    def __init__(self) -> None:
        self.bodies: list[dict] = []
        self.headers: list[httpx.Headers] = []
        # The full URL of every request, because where a request went is a fact
        # a test sometimes holds — a provider row pointed at a documented
        # regional host is the case that matters.
        self.urls: list[str] = []
        #: Files received in multipart uploads: (filename, bytes, content type).
        self.files: list[tuple[str, bytes, str]] = []
        self._responder: Callable[[httpx.Request], httpx.Response] | None = None

    @property
    def last_body(self) -> dict:
        assert self.bodies, "the upstream was never called"
        return self.bodies[-1]

    def set_json(
        self, payload: dict, *, status: int = 200, headers: dict[str, str] | None = None
    ) -> None:
        """A JSON response, optionally with headers.

        `headers` exists because some counterparties report facts there rather
        than in the body — a router naming the sub-provider that served the
        request is the case that matters (ADR 0032), and it cannot be simulated
        from the payload alone.
        """

        def responder(_: httpx.Request) -> httpx.Response:
            return httpx.Response(status, json=payload, headers=headers)

        self._responder = responder

    def set_raw(
        self,
        body: bytes,
        *,
        status: int,
        content_type: str = "application/json",
        headers: Mapping[str, str] | None = None,
    ) -> None:
        def responder(_: httpx.Request) -> httpx.Response:
            return httpx.Response(
                status, content=body, headers={"content-type": content_type, **(headers or {})}
            )

        self._responder = responder

    def set_stream(self, chunks: list[bytes], *, status: int = 200) -> None:
        """Reply with an SSE stream delivered as exactly these byte chunks."""

        def responder(_: httpx.Request) -> httpx.Response:
            async def stream() -> AsyncIterator[bytes]:
                for chunk in chunks:
                    yield chunk

            return httpx.Response(
                status,
                content=stream(),
                headers={"content-type": "text/event-stream"},
            )

        self._responder = responder

    def _handle(self, request: httpx.Request) -> httpx.Response:
        from urllib.parse import parse_qsl

        self.headers.append(request.headers)
        self.urls.append(str(request.url))
        if not request.content:
            self.bodies.append({})
        elif request.headers.get("content-type", "").startswith("multipart/form-data"):
            # An audio upload (`/audio/transcriptions`): the text fields as a
            # dict (repeated names become lists), and the file kept whole in
            # `files` so a test can compare the bytes that arrived.
            from email.parser import BytesParser
            from email.policy import default

            head = b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n"
            message = BytesParser(policy=default).parsebytes(head + request.content)
            fields: dict = {}
            for part in message.iter_parts():
                name = part.get_param("name", header="content-disposition")
                filename = part.get_filename()
                payload = part.get_payload(decode=True) or b""
                if filename is not None:
                    self.files.append((filename, payload, part.get_content_type()))
                    continue
                value = payload.decode()
                if name in fields:
                    previous = fields[name]
                    fields[name] = (
                        [*previous, value] if isinstance(previous, list) else [previous, value]
                    )
                else:
                    fields[name] = value
            self.bodies.append(fields)
        else:
            try:
                self.bodies.append(orjson.loads(request.content))
            except orjson.JSONDecodeError:
                # A form-encoded POST (the DuckDuckGo backend): the fields,
                # not JSON, which is exactly what the vendor speaks.
                self.bodies.append(dict(parse_qsl(request.content.decode())))
        assert self._responder is not None, "no upstream response configured"
        return self._responder(request)

    def client(self) -> httpx.AsyncClient:
        # Same timeout shape as production: read must be None for streams.
        return httpx.AsyncClient(
            transport=httpx.MockTransport(self._handle),
            timeout=httpx.Timeout(connect=5.0, read=None, write=5.0, pool=5.0),
        )


@pytest.fixture
def fake_upstream() -> FakeUpstream:
    return FakeUpstream()


# --------------------------------------------------------------------------
# settings, app, database
# --------------------------------------------------------------------------


# --- TEST_DATABASE_URL: a fresh Postgres database per test ------------------
#
# The app fixture starts the application's own background loops (resolvers,
# notifier, fx, erasure retry) on its engine, so a schema reset run in-loop
# races them: a poller's open transaction holds a lock the reset waits for,
# and every later reader queues behind it — a client-side cycle the
# deadlock detector never fires on. The fix is the design the SQLite leg
# always had: never reset in-loop, give every test a database nothing else
# has touched. One template database is built per session (schema only, no
# connections open when copied), each test gets a copy in tens of
# milliseconds, and teardown drops it WITH (FORCE) so a leaked session can
# never hang the run.

_ADMIN_URL = os.environ.get("TEST_DATABASE_URL")
_TEST_DB_PREFIX = "t_gwtest_"


def _admin_connect() -> asyncpg.Connection:
    """A blocking connection to the server for CREATE/DROP DATABASE (asyncpg,
    the suite's own driver; psycopg is not a dependency of this project)."""
    import asyncpg

    parsed = _parse_admin_url()
    return asyncpg.connect(
        host=parsed["host"], port=parsed["port"], user=parsed["user"], password=parsed["password"]
    )


def _parse_admin_url() -> dict:
    """postgresql+asyncpg://user:pw@host:port/db -> the pieces asyncpg wants."""
    import re
    import urllib.parse

    match = re.match(r"postgresql\+asyncpg://([^:]+):([^@]+)@([^:/]+)(?::(\d+))?/(.+)", _ADMIN_URL)
    if not match:
        raise ValueError("TEST_DATABASE_URL must be postgresql+asyncpg://user:pw@host:port/db")
    return {
        "user": urllib.parse.unquote(match.group(1)),
        "password": urllib.parse.unquote(match.group(2)),
        "host": match.group(3),
        "port": int(match.group(4) or 5432),
        "database": match.group(5),
    }


def _template_name() -> str:
    return f"{_TEST_DB_PREFIX}template"


def _ensure_template() -> None:
    """Build the session's template database once (schema, then disconnect).

    CREATE DATABASE ... TEMPLATE needs the template to have no open
    connections, so the schema engine is disposed before returning. A
    template left by a previous run is reused (created only if missing).
    """
    import asyncio

    async def _create_if_missing() -> bool:
        import asyncpg

        admin = await _admin_connect()
        try:
            try:
                await admin.execute(f"CREATE DATABASE {_template_name()}")
                return True
            except asyncpg.DuplicateDatabaseError:
                return False
        finally:
            await admin.close()

    if asyncio.run(_create_if_missing()):
        from sqlalchemy.ext.asyncio import create_async_engine

        parsed = _parse_admin_url()
        engine = create_async_engine(
            f"postgresql+asyncpg://{parsed['user']}:{parsed['password']}"
            f"@{parsed['host']}:{parsed['port']}/{_template_name()}"
        )

        async def _build() -> None:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            # Disposed inside the loop that opened the connections. The old
            # `engine.sync_engine.dispose()` ran after `asyncio.run` had closed
            # that loop, which could leave an asyncpg connection open on the
            # server; the first tests' CREATE DATABASE ... TEMPLATE then failed
            # with ObjectInUseError ("being accessed by other users"). Only a
            # run that had to build the template hit it, so a rerun "fixed" it.
            await engine.dispose()

        asyncio.run(_build())


_SESSION_START = int(time.time())
_swept = False


def _sweep_stale_databases() -> None:
    """Drop t_gwtest_* databases left by an earlier session (once per session).

    A run killed with SIGKILL runs no teardown and no atexit hook, and one
    such history left 1678 databases (15 GB) and put Postgres into crash
    recovery. Names carry the creation epoch (t_gwtest_<epoch>_<hex>); a
    database is stale when it was created before this session started and no
    backend is connected to it, which spares a concurrent session's live ones
    (its databases are connected to within milliseconds of creation).
    """
    global _swept
    if _swept:
        return
    _swept = True
    import asyncio

    async def _run() -> None:
        admin = await _admin_connect()
        try:
            rows = await admin.fetch(
                "SELECT d.datname FROM pg_database d WHERE d.datname LIKE $1 "
                "AND NOT EXISTS (SELECT 1 FROM pg_stat_activity a WHERE a.datname = d.datname)",
                f"{_TEST_DB_PREFIX}%",
            )
            for row in rows:
                name = row["datname"]
                if name == _template_name():
                    continue
                parts = name[len(_TEST_DB_PREFIX) :].split("_")
                stamp = int(parts[0]) if len(parts) == 2 and parts[0].isdigit() else 0
                if stamp < _SESSION_START:
                    await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            await admin.close()

    asyncio.run(_run())


def _drop_database(db: str) -> None:
    import asyncio

    async def _run() -> None:
        a = await _admin_connect()
        try:
            await a.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
        finally:
            await a.close()

    asyncio.run(_run())


def _external_test_database() -> str | None:
    """A fresh database for this test, or None (the SQLite leg).

    Called once per test by the settings fixture, BEFORE create_app: no
    application loop ever sees a database another test touched, and no
    schema reset runs in-loop. Teardown drops it WITH (FORCE) so a leaked
    session can never hang the run; the atexit backstop covers a teardown
    that never ran.
    """
    if not _ADMIN_URL:
        return None
    import asyncio
    import atexit
    import uuid

    _ensure_template()
    _sweep_stale_databases()
    db = f"{_TEST_DB_PREFIX}{int(time.time())}_{uuid.uuid4().hex[:12]}"

    async def _create() -> None:
        admin = await _admin_connect()
        try:
            # Belt and braces for the case above: nothing may hold a
            # connection to the template (a crashed earlier run, a person's
            # psql). The template is never used directly, so ending such
            # sessions loses nothing.
            await admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = $1 AND pid <> pg_backend_pid()",
                _template_name(),
            )
            await admin.execute(f"CREATE DATABASE {db} TEMPLATE {_template_name()}")
        finally:
            await admin.close()

    asyncio.run(_create())
    parsed = _parse_admin_url()
    url = (
        f"postgresql+asyncpg://{parsed['user']}:{parsed['password']}"
        f"@{parsed['host']}:{parsed['port']}/{db}"
    )

    atexit.register(_drop_database, db)
    return url


@pytest.fixture
def settings(tmp_path: Path) -> Iterator[Settings]:
    # A file per test rather than ":memory:". In-memory SQLite needs a single
    # pooled connection to be shared across sessions, and that pool does not
    # always close cleanly at interpreter teardown; a temp file exercises a real
    # connection pool and leaves nothing behind.
    database_url = _external_test_database()
    yield Settings(
        environment="dev",
        log_json=False,
        # TEST_DATABASE_URL runs against a real Postgres, one fresh
        # database per test (copied from a session-scoped template): the
        # Postgres equivalent of the per-test temp-file SQLite below, and
        # the only way to exercise advisory locks, FOR UPDATE and SKIP
        # LOCKED, which SQLite silently no-ops. Unset stays on the
        # temp-file, which is what CI runs. See _external_test_database.
        database_url=database_url or f"sqlite+aiosqlite:///{tmp_path / 'gateway-test.db'}",
        # Empty means "no shared counter store": the in-memory store is used,
        # which is exactly right for a single-process test.
        valkey_url="",
        billing_currency="EUR",
        session_secret="test-secret-not-for-production",
        # Encrypts provider credentials (ADR 0027). Distinct from the session
        # secret on purpose, and the fixtures below need it to store a key.
        secret_key="test-encryption-key-not-for-production",
        session_cookie_secure=False,
        persist_transcripts=True,
        # Flush on every event so transcript persistence is observable without
        # sleeping in tests.
        transcript_flush_chars=1,
        transcript_flush_seconds=0.0,
        upstream=UpstreamSettings(base_url=UPSTREAM_BASE, api_key="upstream-key"),
        redaction=RedactionSettings(engine="noop"),
        quota=QuotaSettings(enabled=True, default_max_output_tokens=1000),
        # Code agents and local connectors are chat concepts; the fleet of
        # capability tests runs as a full chat deployment, and the standalone
        # tests turn this off explicitly.
        chat=ChatSettings(enabled=True),
    )
    # Teardown runs after the app fixture's (app depends on settings), so the
    # engine is disposed by now; WITH (FORCE) ends any backend still attached.
    if database_url:
        _drop_database(database_url.rsplit("/", 1)[1])


@pytest_asyncio.fixture
async def app(settings: Settings, fake_upstream: FakeUpstream) -> AsyncIterator[FastAPI]:
    """The real application, wired by the real init code, with a fake upstream."""
    application = create_app(settings)
    # The schema first, on an engine of its own. init_app_state reads the database
    # while it wires up (the policies, the fx pairs, the bundled-users and admin
    # sweeps) and starts the pollers; with the tables created after it, each of
    # those failed with "no such table" and logged a traceback, in every test of the
    # suite, and the pollers' first pass was an error as well. On the Postgres leg
    # the copy of the template already has them and this is a no-op.
    schema_engine = create_engine(settings)
    try:
        async with schema_engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
    finally:
        await schema_engine.dispose()
    await init_app_state(
        application,
        settings,
        upstream_http=fake_upstream.client(),
        control_http=httpx.AsyncClient(),
    )

    try:
        yield application
    finally:
        await shutdown_app_state(application)


@pytest.fixture
def session_factory(app: FastAPI) -> async_sessionmaker[AsyncSession]:
    factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    return factory


@pytest_asyncio.fixture
async def session(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    async with session_factory() as db_session:
        yield db_session


@pytest_asyncio.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as http:
        yield http


# --------------------------------------------------------------------------
# seeded fixtures
# --------------------------------------------------------------------------


@dataclass
class Seeded:
    user: User
    group: Group
    provider: Provider
    model: ModelDef
    api_key: ApiKey
    secret: str

    @property
    def auth(self) -> dict[str, str]:
        return {"authorization": f"Bearer {self.secret}"}


@pytest_asyncio.fixture
async def seeded(session_factory: async_sessionmaker[AsyncSession], app: FastAPI) -> Seeded:
    """A group, a member, a priced model the group may use, and a usable key.

    Prices are chosen so the arithmetic is easy to assert by hand:
    1 EUR per million input tokens, 2 EUR per million output tokens.
    """
    async with session_factory() as db:
        # ADR 0096 (amended): the seeded group is an ordinary *working*
        # group — models granted, and both capability flags on — because
        # that is what the fixture has always represented for its key and
        # its billable member. The tests that need a chat-only person flip
        # these off; the fleet of tests that use the key to make /v1 calls
        # must keep working without each one knowing about capabilities.
        group = Group(
            name="research",
            description="test group",
            code_agents_allowed=True,
            api_keys_allowed=True,
            local_connectors_allowed=True,
        )
        db.add(group)
        await db.flush()

        user = User(
            issuer="https://idp.test",
            subject="subject-1",
            email="member@example.org",
            display_name="Test Member",
            default_billing_group_id=group.id,
        )
        db.add(user)
        await db.flush()
        # This user's issuer is a directory, so the membership is one a login
        # made — which is what keeps the revocation tests meaningful (ADR 0057).
        db.add(Membership(user_id=user.id, group_id=group.id, source=MembershipSource.OIDC))
        # The mapping-only rule resolves a claim only through a mapping, and a
        # membership a login made is the migration-0058 shape: the upgrade
        # restated claim-fed groups as self-mappings. Without this row the
        # token's `research` claim resolves to nothing and the reconciliation
        # revokes the membership — which is what 0058 exists to prevent.
        db.add(OIDCPolicyConfig(group_mappings=[["research", "research"]]))

        # Every model needs a provider now (ADR 0027); the fake upstream is one.
        # Its credential is stored the way a real one is — encrypted — so the
        # tests exercise the decrypt-and-send path rather than skipping it.
        box = SecretBox(["test-encryption-key-not-for-production"])
        provider = Provider(
            name="fake",
            base_url=UPSTREAM_BASE,
            api_key_encrypted=box.encrypt("upstream-key"),
            api_key_hint=hint_for("upstream-key"),
        )
        db.add(provider)
        await db.flush()

        model = ModelDef(
            name="test-model",
            upstream_model="upstream/test-model",
            provider_id=provider.id,
            context_window=8192,
        )
        db.add(model)
        await db.flush()
        db.add(
            ModelPrice(
                model_id=model.id,
                input_per_mtok=Decimal("1"),
                output_per_mtok=Decimal("2"),
                currency="EUR",
            )
        )
        db.add(GroupModelAccess(group_id=group.id, model_id=model.id))

        generated = generate_api_key()
        api_key = ApiKey(
            user_id=user.id,
            prefix=generated.prefix,
            key_hash=generated.key_hash,
            name="test key",
            billing_group_id=group.id,
        )
        db.add(api_key)
        await db.commit()

        # The resolver read the (then empty) policy at startup: fold the
        # mapping row above in now, the way the ten-second poll would.
        resolver = getattr(app.state, "oidc_policy", None)
        if resolver is not None:
            await resolver.refresh_once()

        # Re-read with relationships loaded, detached from this session.
        await db.refresh(user)
        await db.refresh(group)
        await db.refresh(model)
        await db.refresh(api_key)

        return Seeded(
            user=user,
            group=group,
            provider=provider,
            model=model,
            api_key=api_key,
            secret=generated.secret,
        )


# SSE/payload builders live in helpers.py so test modules can import them
# directly; re-exported here purely for convenience.
__all__ = ["UPSTREAM_BASE", "FakeUpstream", "Seeded", "without_charge"]


def without_charge(body: dict) -> dict:
    """The body with the cost fields (`usage.cost`, `cost_currency`, `cost_details`) removed.

    Every response now reports what this gateway charged (ADR 0145 amendment); a test
    that compares a whole body against what the upstream sent compares what is not that.
    """
    out = dict(body)
    for key in ("usage", "usage_info"):
        if isinstance(out.get(key), dict):
            out[key] = {
                k: v
                for k, v in out[key].items()
                if k not in ("cost", "cost_currency", "cost_details")
            }
    return out


# -- test-only provider plugins ----------------------------------------------
#
# Since ADR 0032 slice 3, what unit a counterparty reports its cost in is the
# plugin's knowledge and not a column an operator fills in. These two exist so
# the tests that used to set `providers.upstream_cost_unit` can still make their
# point, and they make it against the real seam: a provider row names a plugin,
# the registry resolves it, and the recorder reads what it returns.


class DollarShopPlugin:
    """A router that charges in dollars and means it.

    The case that matters is not conversion — it is that a foreign figure is
    recorded in its own unit and never summed into a euro total. Authoritative,
    so pass-through billing is selectable for it and the *currency* is the only
    thing standing between its figure and the invoice.
    """

    name = "dollar-shop"
    label = "Dollar shop (test)"
    description = "Reports an authoritative charge in US dollars."
    kind = ProviderKind.ROUTER
    reports_authoritative_cost = True

    def auth_headers(self, credential: str) -> dict[str, str]:
        return {"authorization": f"Bearer {credential}"}

    def prepare_payload(
        self, payload: dict[str, object], *, surface: ApiSurface
    ) -> dict[str, object]:
        return payload

    def read_usage(self, usage: dict[str, object] | None, *, surface: ApiSurface) -> TokenCounts:
        return TokenCounts.from_usage(usage)

    def read_served_by(self, payload: object, headers: object) -> None:
        return None

    def read_reported_cost(self, usage: dict[str, object] | None) -> ReportedCost | None:
        if not usage or (raw := usage.get("cost")) is None or isinstance(raw, bool):
            return None
        return ReportedCost(amount=Decimal(str(raw)), currency="USD", authoritative=True)


class IndicativeCostPlugin:
    """Reads a figure and asserts nothing about it.

    The distinction ADR 0032 turns on: reporting a number is not claiming it is
    the charge. Everything about this row can be configured for pass-through and
    the request path must still bill from our own prices, recording the figure
    beside the one it did not use.
    """

    name = "indicative"
    label = "Indicative cost (test)"
    description = "Reports a euro figure it does not stand behind."
    kind = ProviderKind.PROVIDER
    reports_authoritative_cost = False

    def auth_headers(self, credential: str) -> dict[str, str]:
        return {"authorization": f"Bearer {credential}"}

    def prepare_payload(
        self, payload: dict[str, object], *, surface: ApiSurface
    ) -> dict[str, object]:
        return payload

    def read_usage(self, usage: dict[str, object] | None, *, surface: ApiSurface) -> TokenCounts:
        return TokenCounts.from_usage(usage)

    def read_served_by(self, payload: object, headers: object) -> None:
        return None

    def read_reported_cost(self, usage: dict[str, object] | None) -> ReportedCost | None:
        if not usage or (raw := usage.get("cost")) is None or isinstance(raw, bool):
            return None
        # Micro-EUR, like the reference router, so the arithmetic in a test that
        # compares the two figures is the same arithmetic.
        return ReportedCost(
            amount=Decimal(str(raw)) * Decimal("0.000001"), currency="EUR", authoritative=False
        )


@pytest.fixture(autouse=True)
def test_plugins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Register the two above for every test.

    Autouse and unconditional: a plugin name is resolved lazily, deep in the
    request path, so a test that forgot to ask for the fixture would fail with
    "unknown provider plugin" from three frames inside the recorder rather than
    from its own setup.
    """
    monkeypatch.setitem(plugin_registry._BUILTIN, DollarShopPlugin.name, DollarShopPlugin)
    monkeypatch.setitem(plugin_registry._BUILTIN, IndicativeCostPlugin.name, IndicativeCostPlugin)


@pytest.fixture(autouse=True)
def reset_circuit_breaker() -> None:
    """The breaker is process-wide memory of which targets failed; a test must
    not inherit another's failures."""
    from gateway import circuit_breaker

    circuit_breaker.BREAKER.reset()

    from gateway import route_policy

    route_policy.DEFAULTS = route_policy.RouteDefaults()

    from gateway import failover_notice

    failover_notice.TALLY.reset()


@pytest.fixture(autouse=True)
def forget_extractor_engines() -> None:
    """The extractor's reported engines are cached per endpoint for a minute; a test
    must not inherit another's answer (or its failure to get one)."""
    from gateway import extraction

    extraction.forget_reported_engines()


# --------------------------------------------------------------------------
# OIDC access tokens on /v1 (ADR 0040)
#
# Here rather than in test_bearer_auth.py because the query-count suite pins the
# bearer path's round trips and needs the same fixtures.
# --------------------------------------------------------------------------

BEARER_ISSUER = "https://idp.test"
BEARER_AUDIENCE = "llm-gateway"


class _Absent:
    """Sentinel for `make_token(aud=ABSENT)` — a claim that is not merely empty.

    A live Keycloak access token has no `aud` key at all unless a mapper adds
    one, and "missing" and "empty list" are different tests.
    """


ABSENT = _Absent()


class StubOIDCClient(OIDCClient):
    """An OIDCClient whose discovery and JWKS are local.

    Subclassed rather than mocked so every line of ``validate_access_token`` —
    including the unknown-``kid`` retry — runs as it does in production.
    """

    def __init__(self, oidc_settings: OIDCSettings, key: RSAKey) -> None:
        super().__init__(oidc_settings, http=None)  # type: ignore[arg-type]
        self._key = key

    async def metadata(self) -> OIDCMetadata:
        return OIDCMetadata(
            issuer=BEARER_ISSUER,
            authorization_endpoint=f"{BEARER_ISSUER}/auth",
            token_endpoint=f"{BEARER_ISSUER}/token",
            jwks_uri=f"{BEARER_ISSUER}/jwks",
            # Published, because every provider this deployment is pointed at
            # publishes one and its absence made `logout` untestable: the route
            # returns a null `redirect_to` both when it cannot find the
            # provider and when the provider has no logout endpoint, so a stub
            # without this could not tell a working logout from a broken one.
            end_session_endpoint=f"{BEARER_ISSUER}/logout",
        )

    async def jwks(self, *, force: bool = False) -> KeySet:
        return KeySet([self._key])


@pytest.fixture(scope="module")
def signing_key() -> RSAKey:
    return RSAKey.generate_key(2048, parameters={"kid": "test-key-1"})


def make_token(key: RSAKey, **overrides: object) -> str:
    """A token shaped like the ones this deployment's Keycloak issues.

    The claim set was copied from a live token on 2026-08-28 rather than written
    from the specification, which matters: `azp` names the *chat* client while
    `aud` names the gateway, and that is only true because of an audience mapper.
    """
    now = int(utcnow().timestamp())
    claims: dict[str, object] = {
        "iss": BEARER_ISSUER,
        "sub": "subject-1",
        "aud": [BEARER_AUDIENCE],
        "typ": "Bearer",
        "azp": "llm-chat",
        "exp": now + 300,
        "iat": now,
        "email": "member@example.org",
        "name": "Test Member",
        "groups": ["research"],
    }
    claims.update(overrides)
    return jwt.encode(
        {"alg": "RS256", "kid": key.kid},
        {k: v for k, v in claims.items() if not isinstance(v, _Absent)},
        key,
    )


def bearer_auth(token: str) -> dict[str, str]:
    return {"authorization": f"Bearer {token}"}


async def seed_identity_provider(
    app: FastAPI,
    session_factory: async_sessionmaker[AsyncSession],
    signing_key: RSAKey,
    *,
    name: str = "default",
    issuer: str = BEARER_ISSUER,
    kind: str = "generic",
) -> IdentityProvider:
    """An identity provider row the bearer tests can authenticate against.

    The client the registry would build is replaced with the stub (local
    discovery and JWKS) by being placed in the registry's cache directly,
    keyed to the origin the test transport uses. This is the new single
    configuration path: ADR 0051 moved providers into rows, so tests seed
    rows rather than stuffing ``app.state.oidc_client``.
    """
    from gateway.identity_registry import record_from_row

    box: SecretBox = app.state.secrets
    row = IdentityProvider(
        name=name,
        issuer=issuer,
        client_id="llm-gateway",
        client_secret_encrypted=box.encrypt("test-idp-secret"),
        scopes=["openid", "profile", "email"],
        is_enabled=True,
        kind=kind,
    )

    async with session_factory() as session:
        session.add(row)
        await session.commit()

    record = record_from_row(row, box)
    origin = "http://gateway"
    # The audience and the accepted-client list are what the registry would
    # inject in client_for (ADR 0040, ADR 0093 §2); the stub bypasses
    # client_for, so it injects them itself.
    settings: Settings = app.state.settings
    stub_settings = record.as_oidc_settings(
        f"{origin}/auth/callback/{name}",
        settings.oidc.access_token_audience,
        settings.oidc.accepted_clients,
    )
    app.state.oidc_providers._clients[(row.id, row.updated_at, origin)] = StubOIDCClient(
        stub_settings, signing_key
    )
    return row


#: The group behaviour from before `group_import`/`default_group` existed:
#: every claimed name becomes a group, and nobody joins a default group. The
#: tests that pin provisioning, sync modes and provenance were written against
#: it and assert exact membership sets, so they opt into it by name rather
#: than each growing a `users` group they are not about. The new defaults
#: have their own tests (test_group_import.py).
LEGACY_GROUPS: dict[str, str] = {"group_import": "auto", "default_group": ""}


@pytest_asyncio.fixture
async def bearer_app(app: FastAPI, signing_key: RSAKey) -> FastAPI:
    """The real app, configured to accept tokens for BEARER_AUDIENCE."""
    app_settings: Settings = app.state.settings
    app_settings.oidc = OIDCSettings(
        enabled=True,
        issuer=BEARER_ISSUER,
        client_id="llm-gateway",
        groups_claim="groups",
        access_token_audience=BEARER_AUDIENCE,
    )
    await seed_identity_provider(app, app.state.session_factory, signing_key)
    return app
