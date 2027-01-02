"""Application factory and process lifecycle."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse

from gateway import metrics, route_policy
from gateway.accounting import DEFAULT_ESTIMATOR
from gateway.catalogue import Catalogue, CatalogueError
from gateway.catalogue_state import CatalogueState
from gateway.config import Settings, get_settings, startup_warnings
from gateway.db import create_engine, create_session_factory
from gateway.directory.bundled_migration import migrate_bundled_directory
from gateway.erasure import ErasureRetryLoop
from gateway.errors import GatewayError, error_payload, gateway_error_handler
from gateway.failover_notice import FailoverNotifier
from gateway.fx import FXService
from gateway.identity_registry import (
    OIDCProviderRegistry,
    active_bundled_provider,
    reseed_from_env,
)
from gateway.limits import BodyLimitMiddleware, SecurityHeadersMiddleware
from gateway.logging_config import configure_logging
from gateway.loops import PeriodicService
from gateway.netguard import build_guarded_client
from gateway.oidc import sweep_env_admin_email_rule
from gateway.oidc_policy import OIDCPolicyResolver
from gateway.privacy.classifiers import UpstreamClassifier
from gateway.privacy.state import PrivacyState
from gateway.provider_credit import CreditNotifier
from gateway.providers import ProviderRegistry
from gateway.quota import (
    DatabaseCounterStore,
    InMemoryCounterStore,
    QuotaEngine,
    UnavailableCounterStore,
    ValkeyCounterStore,
)
from gateway.quota.notifications import QuotaNotifier
from gateway.rate_limit import SlidingWindowLimiter
from gateway.redaction.base import Redactor
from gateway.redaction.resolver import RedactionResolver
from gateway.request_id import RequestIdMiddleware
from gateway.retention import TranscriptRetentionLoop
from gateway.routers import (
    admin,
    admin_audit,
    admin_byok,
    admin_privacy,
    aliases,
    auth,
    billing,
    chat,
    client_scripts,
    console,
    decisions,
    directory,
    embeddings,
    health,
    identity,
    identity_events,
    images,
    me,
    me_limits,
    me_privacy,
    me_redaction,
    messages,
    models,
    ocr,
    pystino,
    realtime,
    rerank,
    scim,
    search,
    speech,
    transcription,
)
from gateway.routers import (
    metrics as metrics_router,
)
from gateway.routers import responses as responses_router
from gateway.secrets import SecretBox
from gateway.stored_keys import StoredKeyLoop
from gateway.upstream import build_http_client

logger = logging.getLogger(__name__)


async def _build_counter_store(app: FastAPI, settings: Settings) -> Any:
    """Connect to Valkey, or use the store the configuration asks for.

    ``valkey_url`` empty is the deliberate single-process setup (development,
    the smoke test): a process-local store, with a warning. A ``valkey_url``
    that is set but unreachable is not that, and is not fatal either, but it
    must not quietly become process-local (every worker would count only its
    own traffic): the store becomes one that refuses, so the quota engine
    answers from the ledger, or refuses admission, per its own settings. See
    :class:`UnavailableCounterStore`. ``app.state.counter_store_error`` names
    the reason for ``/readyz``.
    """
    app.state.counter_store_error = None
    if not settings.valkey_url:
        logger.warning(
            "no valkey_url configured; using a process-local counter store. "
            "This is only correct with a single worker process."
        )
        return InMemoryCounterStore()

    try:
        import redis.asyncio as redis_asyncio

        client = redis_asyncio.from_url(settings.valkey_url, decode_responses=True)
        await client.ping()
    except Exception as exc:
        reason = f"valkey unreachable at startup ({type(exc).__name__})"
        app.state.counter_store_error = reason
        logger.error(
            "COUNTER STORE DOWN: could not reach valkey at startup. Quotas are answered from "
            "the database ledger (fallback_to_database=%s, fail_open=%s) until the gateway is "
            "restarted with valkey reachable; /readyz reports it as degraded.",
            settings.quota.fallback_to_database,
            settings.quota.fail_open,
            exc_info=True,
        )
        return UnavailableCounterStore(reason)

    app.state.valkey = client
    return ValkeyCounterStore(client)


def _byok_private_networks(app: FastAPI) -> bool:
    """Whether the admin has let private providers reach private networks.

    Read from the folded policy on every call (a plain attribute read), so the
    switch applies to the next request and a missing resolver means off.
    """
    resolver = getattr(app.state, "oidc_policy", None)
    return bool(resolver is not None and resolver.policy.byok_private_networks)


async def init_app_state(
    app: FastAPI,
    settings: Settings,
    *,
    upstream_http: httpx.AsyncClient | None = None,
    control_http: httpx.AsyncClient | None = None,
) -> None:
    """Wire up every shared service on ``app.state``.

    Factored out of the lifespan so that tests exercise this exact wiring with a
    fake transport injected, rather than a hand-built approximation of it that can
    drift from what production does.
    """
    for message in startup_warnings(settings):
        logger.warning(message)

    # The provider catalogue, before anything is opened: a bad file must stop the
    # gateway with a message naming the file and the field, not surface later as
    # a half-started process. Console entries are layered on top once the DB
    # session factory exists and hot-reloaded without restarting.
    def _swap_catalogue(replacement: Catalogue) -> None:
        app.state.catalogue = replacement

    catalogue_state = CatalogueState(
        override_dir=settings.providers_dir,
        on_change=_swap_catalogue,
    )
    try:
        catalogue_state.load_files_initial()
    except CatalogueError as exc:
        logger.critical("provider catalogue is invalid, refusing to start:\n%s", exc)
        raise
    app.state.catalogue_state = catalogue_state

    engine = create_engine(settings)
    session_factory = create_session_factory(engine)

    # Two HTTP clients on purpose. The upstream client has *no* read timeout so
    # long streams survive; a control-plane call (OIDC discovery, JWKS) must never
    # inherit that, or a hung identity provider would hang a login forever.
    # Whether the caller supplied one matters below: an injected client is a
    # test's fake transport and must be used for every provider, while the
    # default is only a fallback nothing routes through any more.
    injected_upstream = upstream_http
    upstream_http = upstream_http or build_http_client(settings.upstream)
    # The client a user's *private* provider's catalogue and probe calls go
    # through: the guarded one (netguard.py), because the URL is theirs. An
    # injected control client is a test's fake transport and is reused.
    byok_http = control_http or build_guarded_client(
        settings.upstream,
        allow_private=lambda: _byok_private_networks(app),
        read_timeout=10.0,
    )
    control_http = control_http or httpx.AsyncClient(timeout=httpx.Timeout(10.0))

    store = await _build_counter_store(app, settings)

    app.state.session_factory = session_factory
    app.state.engine = engine
    app.state.upstream_http = upstream_http
    app.state.control_http = control_http
    app.state.byok_http = byok_http
    # One client per provider, built on demand (ADR 0027). `settings.upstream`
    # still supplies transport tuning — timeouts and pool sizes are properties of
    # this gateway, not of any provider — but the endpoint and credentials now
    # come from the provider row a model points at.
    app.state.secrets = SecretBox(settings.secret_key_list())
    app.state.providers = ProviderRegistry(
        settings.upstream,
        app.state.secrets,
        # An injected client means a test's fake transport: reuse it for every
        # provider rather than building real ones the fake would never see. In
        # production this is None, so each provider gets its own pool.
        client_factory=(lambda _settings: injected_upstream) if injected_upstream else None,
        # BYOK: the admin switch that lets private providers reach private
        # networks, read live from the folded policy.
        private_networks_allowed=lambda: _byok_private_networks(app),
    )
    # The quota notifier is built before the engine so the engine can carry it
    # (ADR 0052); its poller starts beside the others further down. The set is
    # app.state.background_tasks, shared with chat.py's detached finalisations.
    background_tasks: set[asyncio.Task[None]] = set()
    notifier = QuotaNotifier(
        session_factory,
        settings,
        app.state.secrets,
        background_tasks=background_tasks,
    )
    app.state.quota_notifier = notifier
    # FX rates (ADR 0054): one fetch per day per pair, persisted, last known
    # kept forever. Started with the other pollers further down.
    fx_service = FXService(session_factory, settings)
    app.state.fx = fx_service
    app.state.quota_engine = QuotaEngine(
        store,
        settings=settings.quota,
        fallback=DatabaseCounterStore(session_factory),
        # The same timezone reporting uses, so a monthly budget and a monthly
        # report agree about when the month started (ADR 0024).
        billing_timezone=settings.billing_timezone,
        notifier=notifier,
    )

    # `app.state.redactor` stays the one place the request path reads, so
    # `get_redactor` remains a single attribute lookup. The resolver replaces it
    # when an admin changes the engine, and polls to learn about a change another
    # worker's request made (ADR 0033).
    def _swap_redactor(replacement: Redactor) -> None:
        app.state.redactor = replacement

    resolver = RedactionResolver(settings.redaction, session_factory, on_change=_swap_redactor)
    app.state.redaction = resolver
    app.state.redactor = resolver.redactor
    # Read once before serving, so a worker never answers a request with the
    # environment's engine when the console has already overridden it. Failure is
    # non-fatal by construction: `refresh` keeps the environment's engine and
    # logs, rather than refusing to boot over a database blip.
    await resolver.refresh()
    resolver.start()
    # Privacy pipelines (ADR 0113): pipelines, policies and classifiers, polled like
    # the redaction rules so the request path stays query-free. Non-fatal at startup
    # for the same reason: under the test fixtures the schema does not exist yet.
    privacy_state = PrivacyState(session_factory)
    privacy_state.classifier_backend = UpstreamClassifier(app.state.providers)
    app.state.privacy = privacy_state
    await privacy_state.refresh()
    privacy_state.start()
    # Defaults for routed aliases (error handling, attempts, circuit breaker),
    # polled the same way so a request adds no query. Non-fatal for the same reason.
    route_defaults = route_policy.RouteDefaults(session_factory)
    route_policy.DEFAULTS = route_defaults
    await route_defaults.refresh()
    route_defaults.start()
    # Provider catalogue layer 3 (console entries) + runtime override file poll.
    catalogue_state.attach_session_factory(session_factory)
    await catalogue_state.refresh(force=True)
    catalogue_state.start()
    # The identity policy (ADR 0048): console-decided, environment-baselined,
    # polled the same way redaction is. Read once before serving, so a worker
    # never answers a login with the environment's policy when the console has
    # already overridden it. Failure is non-fatal by construction: under the
    # test fixtures the schema does not exist yet at this point, and in
    # production a database blip must not refuse to boot — the poll catches up,
    # and until then the environment's policy stands.
    oidc_policy_resolver = OIDCPolicyResolver(
        settings.oidc, session_factory, access=settings.access
    )
    app.state.oidc_policy = oidc_policy_resolver
    try:
        await oidc_policy_resolver.refresh_once()
    except Exception:
        logger.warning("could not read the oidc policy at startup", exc_info=True)
    oidc_policy_resolver.start()
    app.state.token_estimator = DEFAULT_ESTIMATOR
    # Strong references to detached finalisation tasks (chat.py) and quota
    # notification sends; the notifier shares this set.
    app.state.background_tasks = background_tasks
    # Non-fatal by construction, like every startup read here: under the test
    # fixtures the schema does not exist yet, and a database blip must not
    # refuse to boot. The poll catches up; until then there are no
    # subscriptions and observe() is a no-op.
    try:
        await notifier.refresh_once()
    except Exception:
        logger.warning("could not read quota notification settings at startup", exc_info=True)
    notifier.start()
    # Batch directory sync (ADR 0088 draft): scheduled pulls for providers
    # whose adapter has been confirmed. A Postgres advisory lock keeps two
    # workers' ticks from overlapping; the due check inside it keeps a
    # directory from syncing twice.
    from gateway.directory.service import DirectoryScheduler

    app.state.directory_scheduler = DirectoryScheduler(
        session_factory,
        app.state.secrets,
        control_http,
        settings,
    )
    app.state.directory_scheduler.start()
    # The day's rate is fetched before serving, so the first USD-priced
    # request of the day does not wait on the rates API. Failure is the same
    # non-fatal story: the last known rate answers, or admission refuses
    # loudly rather than billing at a guess.
    try:
        await fx_service.refresh_once()
    except Exception:
        logger.warning("could not fetch fx rates at startup", exc_info=True)
    fx_service.start()
    # Identity providers (ADR 0093 §2): the table is re-seeded from the
    # environment on every start, and cached per-provider clients are built on
    # demand. The old single-client state is gone — the registry is the only
    # way in.
    registry = OIDCProviderRegistry(control_http, app.state.secrets, settings)
    app.state.oidc_providers = registry
    # ADR 0093 §4.1: `POST /v1/session/announce`'s own 10-per-minute ceiling,
    # per (issuer, subject). On `app.state` rather than a module-level
    # singleton for the same reason every other piece of shared state here
    # is: one instance per running app, not one for the life of the process
    # (a test builds a fresh app per test and must get a fresh limiter with
    # it).
    app.state.announce_limiter = SlidingWindowLimiter(max_calls=10, window_seconds=60)
    # ADR 0112: the redaction test box runs the detector for each call.
    app.state.redaction_test_limiter = SlidingWindowLimiter(max_calls=30, window_seconds=60)
    app.state.privacy_test_limiter = SlidingWindowLimiter(max_calls=30, window_seconds=60)
    # ADR 0093 §9.3: retries a delete's chat call, exponential backoff,
    # never gives up. The inline try after a delete commits covers the
    # common case; this is what a chat that was down at that moment gets
    # instead of losing the erasure.
    app.state.erasure_retry_loop = ErasureRetryLoop(session_factory, settings)
    app.state.erasure_retry_loop.start()
    # Mails the administrators once when a provider runs out of credit.
    app.state.credit_notifier = CreditNotifier(session_factory, settings, app.state.secrets)
    app.state.credit_notifier.start()
    app.state.failover_notifier = FailoverNotifier(session_factory, settings, app.state.secrets)
    app.state.failover_notifier.start()
    # Clears reply text from old usage rows (retention.py). 0 hours means keep
    # it, so no loop is started at all rather than one that does nothing.
    if settings.transcript_retention_hours > 0:
        app.state.transcript_retention_loop = TranscriptRetentionLoop(session_factory, settings)
        app.state.transcript_retention_loop.start()
    # Stored API key copies: expiry, key rotation, and deleting them all when
    # showing keys is off (stored_keys.py).
    app.state.stored_key_loop = StoredKeyLoop(session_factory, settings, app.state.secrets)
    app.state.stored_key_loop.start()
    try:
        async with session_factory() as session:
            await reseed_from_env(session, settings, app.state.secrets)
    except Exception:
        # Fatal in production: a gateway serving a stale provider row is
        # exactly the split ADR 0093 removes, so it must not come up looking
        # healthy. Everywhere else — including under the test fixtures, where
        # this runs before `Base.metadata.create_all()` and "no such table" is
        # certain on every single test — it is logged and the process
        # continues; `list_providers`' empty-table fallback answers meanwhile.
        if settings.environment == "production":
            raise
        logger.error("could not re-seed identity providers at startup", exc_info=True)

    # The bundled-users first-start migration (ADR 0093 §13.4): idempotent,
    # so this runs unconditionally on every start rather than needing its
    # own "have I done this before" marker. A no-op on an external IdP, or
    # on a bundled deployment nothing here has ever touched.
    try:
        async with session_factory() as session:
            provider = await active_bundled_provider(session)
            if provider is not None:
                await migrate_bundled_directory(session, provider, app.state.secrets)
                await session.commit()
    except Exception:
        if settings.environment == "production":
            raise
        logger.error("could not run the bundled-users migration at startup", exc_info=True)

    try:
        async with session_factory() as session:
            await sweep_env_admin_email_rule(session, settings.oidc)
    except Exception:
        # Same posture as the re-seed just above, and for the same reason: an
        # email dropped from OIDC_ADMIN_EMAIL that silently keeps its admin
        # is the quiet failure ADR 0093 §5.1 closes.
        if settings.environment == "production":
            raise
        logger.error("could not sweep the env admin email rule at startup", exc_info=True)

    # An empty counter cache is not a failed read — it answers confidently with
    # zero, which would hand every group a fresh budget after Valkey is wiped.
    # One worker rebuilds from the ledger; the rest see the marker and skip.
    try:
        async with session_factory() as session:
            await app.state.quota_engine.rebuild_if_cache_is_cold(session)
    except Exception:
        # Never block startup on this: a gateway that will not boot is worse than
        # one whose counters are briefly optimistic.
        logger.warning("could not check the counter cache at startup", exc_info=True)

    # Conservative unattended reconcile (quota/auto_reconcile.py): every four
    # hours, only large drift, only where nothing is in flight. The same loop
    # sweeps requests stuck in_progress for over an hour (quota/sweep.py).
    if settings.quota.enabled:
        from gateway.quota.auto_reconcile import AutoReconcileLoop
        from gateway.quota.sweep import sweep_abandoned

        async def _sweep() -> None:
            await sweep_abandoned(
                app.state.quota_engine,
                session_factory,
                settings=settings,
                fx=app.state.fx,
                estimator=app.state.token_estimator,
            )

        app.state.quota_auto_reconcile = AutoReconcileLoop(
            app.state.quota_engine, session_factory, sweep=_sweep
        )
        app.state.quota_auto_reconcile.start()

    if settings.metrics.enabled:
        metrics.configure(app, valkey=getattr(app.state, "valkey", None))
        app.state.metrics_sampler = metrics.SamplerLoop(app, settings.metrics.sample_seconds)
        app.state.metrics_sampler.start()

    logger.info(
        "gateway started",
        extra={
            "environment": settings.environment,
            "upstream": settings.upstream.base_url,
            "redaction_engine": settings.redaction.engine,
            "secret_key_configured": app.state.secrets.enabled,
            "oidc_enabled": settings.oidc.enabled,
            "quota_enabled": settings.quota.enabled,
        },
    )


async def shutdown_app_state(app: FastAPI) -> None:
    """Release everything :func:`init_app_state` acquired."""
    # Give detached accounting writes a moment to land before tearing the engine
    # down, or a client that disconnected during shutdown loses its usage row.
    pending: set[asyncio.Task[None]] = getattr(app.state, "background_tasks", set())
    if pending:
        logger.info("waiting for %d accounting task(s)", len(pending))
        await asyncio.wait(pending, timeout=5.0)

    # Stop every periodic service first, all at once, before anything a pass
    # might still be using is closed: a pass mid-flight when the shared HTTP
    # clients or the engine go away fails with a confusing "client closed" error
    # instead of finishing. Concurrent, so the slowest pass sets the wait rather
    # than the sum of them; each service's own grace bounds it (2 s for the
    # in-memory pollers, 10 s for those doing real work).
    services: list[PeriodicService] = [
        service
        for service in (
            getattr(app.state, "metrics_sampler", None),
            getattr(app.state, "oidc_policy", None),
            getattr(app.state, "catalogue_state", None),
            route_policy.DEFAULTS,
            getattr(app.state, "quota_notifier", None),
            getattr(app.state, "directory_scheduler", None),
            getattr(app.state, "fx", None),
            getattr(app.state, "failover_notifier", None),
            getattr(app.state, "credit_notifier", None),
            getattr(app.state, "erasure_retry_loop", None),
            getattr(app.state, "transcript_retention_loop", None),
            getattr(app.state, "stored_key_loop", None),
            getattr(app.state, "quota_auto_reconcile", None),
        )
        if service is not None
    ]
    # The redaction resolver and the privacy state stop their poller in
    # `aclose`, which also releases the engine each holds; theirs are in the same
    # gather so they too are down before the shared clients close.
    closing = [
        owner
        for owner in (getattr(app.state, "redaction", None), getattr(app.state, "privacy", None))
        if owner is not None
    ]
    # return_exceptions: one service that fails to stop must not skip the closes
    # below (the HTTP clients, Valkey, the engine), which would leak them.
    results = await asyncio.gather(
        *(service.stop() for service in services),
        *(owner.aclose() for owner in closing),
        return_exceptions=True,
    )
    for owner, result in zip([*services, *closing], results, strict=True):
        if isinstance(result, BaseException):
            name = getattr(owner, "name", type(owner).__name__)
            logger.error(
                "stopping %s failed; carrying on with shutdown",
                name,
                exc_info=(type(result), result, result.__traceback__),
            )

    if getattr(app.state, "metrics_started", False):
        metrics.shutdown(app)
    await app.state.upstream_http.aclose()
    await app.state.control_http.aclose()
    if app.state.byok_http is not app.state.control_http:
        await app.state.byok_http.aclose()
    if (providers := getattr(app.state, "providers", None)) is not None:
        await providers.aclose()
    if (fx := getattr(app.state, "fx", None)) is not None:
        await fx.close()
    if (valkey := getattr(app.state, "valkey", None)) is not None:
        await valkey.aclose()
    await app.state.engine.dispose()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    await init_app_state(app, app.state.settings)
    try:
        yield
    finally:
        await shutdown_app_state(app)


async def validation_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Return validation failures in OpenAI's error envelope.

    FastAPI's default 422 body is not the shape an OpenAI client expects, so it
    surfaces as an opaque transport error instead of a readable message.
    """
    assert isinstance(exc, RequestValidationError)
    first = exc.errors()[0] if exc.errors() else {}
    location = ".".join(str(part) for part in first.get("loc", ()) if part != "body")
    message = first.get("msg", "Invalid request.")
    return JSONResponse(
        status_code=400,
        content=error_payload(
            f"{location}: {message}" if location else str(message),
            code="invalid_request",
            param=location or None,
        ),
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or get_settings()
    configure_logging(level=resolved.log_level, json_output=resolved.log_json)

    app = FastAPI(
        title="Pystino model gateway",
        version="0.1.0",
        summary="OpenAI-compatible gateway with per-group accounting, quotas and policy",
        lifespan=lifespan,
        # The schema lists every management route to anyone who can reach the
        # gateway, so the docs routes are off unless the operator turns them on
        # (audit 2026-11). `app.openapi()` still works with them off, which is
        # all scripts/export_openapi.py and the console's types need.
        docs_url="/docs" if resolved.docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if resolved.docs_enabled else None,
    )
    app.state.settings = resolved
    # Starlette wraps in the order added, so the middleware added LAST is the
    # outermost. Outermost to innermost, then: metrics (when enabled), request
    # id, security headers, body limit, routing. The size limit is the innermost
    # of the four, next to routing, so it counts the bytes the route will read.
    app.add_middleware(BodyLimitMiddleware, settings=resolved)
    app.add_middleware(SecurityHeadersMiddleware)
    # Inside the metrics middleware, outside security headers and routing: it
    # must see the response start of a streamed body, and read the id the
    # metered route leaves in scope.
    app.add_middleware(RequestIdMiddleware, settings=resolved)
    if resolved.metrics.enabled:
        # Outermost of all: the in-flight gauge covers the whole response.
        app.add_middleware(metrics.MetricsMiddleware)

    app.add_exception_handler(GatewayError, gateway_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)

    app.include_router(health.router)
    if resolved.metrics.enabled:
        app.include_router(metrics_router.router)
    app.include_router(client_scripts.router)
    app.include_router(chat.router)
    app.include_router(decisions.router)
    app.include_router(embeddings.router)
    app.include_router(rerank.router)
    app.include_router(responses_router.router)
    app.include_router(messages.router)
    app.include_router(images.router)
    app.include_router(ocr.router)
    app.include_router(transcription.router)
    app.include_router(speech.router)
    app.include_router(speech.admin_router)
    app.include_router(realtime.router)
    app.include_router(search.router)
    app.include_router(models.router)
    app.include_router(billing.router)
    app.include_router(identity.router)
    app.include_router(pystino.router)
    app.include_router(auth.router)
    app.include_router(me.router)
    app.include_router(me_privacy.router)
    app.include_router(me_limits.router)
    app.include_router(me_redaction.router)
    app.include_router(me_redaction.admin_router)
    app.include_router(admin.router)
    app.include_router(admin.me_router)
    app.include_router(admin_byok.router)
    app.include_router(admin_privacy.router)
    app.include_router(aliases.router)
    app.include_router(admin_audit.router)
    app.include_router(identity_events.router)
    app.include_router(directory.router)
    app.include_router(scim.router)

    # Last, so a console route can never shadow an API one. Mounts only if the
    # assets are in the image and the setting allows it (ADR 0023).
    app.state.console_mounted = console.mount_console(app, resolved)

    if app.state.console_mounted:

        @app.get("/", include_in_schema=False)
        async def _root() -> RedirectResponse:
            """Send the bare origin to the console.

            Without this the deployment's front door answers
            `{"detail":"Not Found"}`. Every path that matters is under a prefix
            — `/v1`, `/api`, `/auth`, `/console` — so nothing ever claimed `/`,
            and the only person who notices is the one who types the address
            they were given.

            Registered only when the console is mounted, and after the mount
            for the same reason the mount is last: a headless deployment has
            nowhere to send anyone, and a redirect to a 404 is worse than the
            404. 307 rather than 303 — this is a signpost, not the result of
            anything, so the method and body survive it.
            """
            return RedirectResponse("/console", status_code=307)

    return app


app = create_app()
