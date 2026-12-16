"""Admin: the redaction engine, its status and preview."""

from __future__ import annotations

import time
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, Protocol, runtime_checkable

from fastapi import APIRouter, Request
from llmp_shared import EntitySpan, PlaceholderMap
from sqlalchemy import (
    case,
    func,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.admin_audit import (
    record_audit,
)
from gateway.config import (
    EffectivePolicy,
    EntityMode,
    PolicyDefinition,
    RedactionPolicy,
    RedactionSettings,
    Settings,
)
from gateway.deps import (
    AdminUserDep,
    ControlHttpDep,
    SessionDep,
    SettingsDep,
)
from gateway.errors import (
    BadRequestError,
    ContentBlockedError,
    ServiceUnavailableError,
)
from gateway.models import (
    RedactionConfig,
    RedactionPolicyRecord,
    UsageRecord,
    UsageStatus,
    User,
)
from gateway.redaction import Redactor
from gateway.redaction import registry as redaction_registry
from gateway.redaction.http import EngineUnavailableError, apply_spans
from gateway.redaction.resolver import RedactionResolver, build_for, current_engine
from gateway.routers.admin_common import (
    ConflictError,
    NotFoundError,
    logger,
)
from gateway.schemas import (
    RedactionActivity,
    RedactionConfigChange,
    RedactionEngineOption,
    RedactionEngineRequest,
    RedactionPreviewRequest,
    RedactionPreviewResponse,
    RedactionPreviewSpan,
    RedactionServiceHealth,
    RedactionStatusResponse,
)
from gateway.types import utcnow

router = APIRouter(prefix="/api/admin", tags=["administration"])

# -- redaction ---------------------------------------------------------------
#
# Read-only, deliberately. Redaction is process configuration read at startup
# (ADR 0012), so there is nothing here an operator could change even if the
# route allowed it — see docs/redaction-scoping-plan.md for what making it
# configurable requires. Until then the console can at least answer "is it on,
# which engine, and is it answering", which it previously could not.


def _engine_redacts(engine: str) -> bool:
    """Whether the named engine removes anything at all.

    Asked of the registry rather than compared against the string "noop". The
    difference matters now that engines are installable: a third-party engine
    that redacts nothing would otherwise report as enabled, and "enabled" is the
    single word this whole screen exists to get right. An unknown name is assumed
    to redact, because assuming the opposite would show a working layer as off.
    """
    for info in redaction_registry.describe():
        if info.name == engine:
            return info.redacts
    return True


async def _close_quietly(redactor: Redactor) -> None:
    """Release an engine built only to prove it could be built.

    The construction check and the service probe both need a real engine, and the
    HTTP one opens a connection pool in its constructor. Leaking one per rejected
    PUT is a slow leak on an admin route, which is the kind that goes unnoticed
    for a year.
    """
    closer = getattr(redactor, "aclose", None)
    if closer is None:
        return
    try:
        await closer()
    except Exception:
        logger.warning("could not close a probe redaction engine", exc_info=True)


def _sanitised_endpoint(endpoint: str) -> str | None:
    """The detection endpoint, without any credential embedded in it.

    Nothing puts one there today, but a URL is exactly the kind of setting that
    grows a `user:pass@` when somebody puts the service behind basic auth, and
    this response is rendered in a browser.
    """
    if not endpoint:
        return None
    scheme, _, rest = endpoint.partition("://")
    if not rest:
        return endpoint
    _, at, host = rest.rpartition("@")
    return f"{scheme}://{host}" if at else endpoint


async def _redaction_service_health(
    http: Any, settings: Settings, engine: str | None = None
) -> RedactionServiceHealth | None:
    """Ask the detection service what it is and whether it is there.

    Returns ``None`` for an engine that has no service to ask — ``noop``, or an
    in-process plugin. Never raises: "it is not answering, and here is why" is
    the useful answer, and an exception would replace it with a generic error on
    a page whose whole job is to say what is wrong.
    """
    # The *effective* engine, which since ADR 0033 may be an admin's choice
    # rather than the environment's. Asking the service about a configuration
    # that is not running is how a screen ends up reassuring about the wrong
    # deployment.
    endpoint = settings.redaction.endpoint
    if (engine or settings.redaction.engine) != "http" or not endpoint:
        return None

    started = time.monotonic()
    try:
        response = await http.get(
            f"{endpoint.rstrip('/')}/healthz",
            timeout=settings.redaction.timeout_seconds,
        )
        latency = int((time.monotonic() - started) * 1000)
        if response.status_code >= 400:
            return RedactionServiceHealth(
                reachable=False,
                detail=f"{endpoint} answered HTTP {response.status_code}",
                latency_ms=latency,
            )
        body = response.json()
    except Exception as exc:
        return RedactionServiceHealth(
            reachable=False,
            detail=f"could not reach {endpoint}: {exc}",
            latency_ms=int((time.monotonic() - started) * 1000),
        )

    return RedactionServiceHealth(
        reachable=True,
        detail=str(body.get("status") or "ok"),
        latency_ms=latency,
        engine=body.get("engine"),
        engine_version=body.get("engine_version"),
        languages=[str(item) for item in body.get("languages") or []],
        models={str(k): str(v) for k, v in (body.get("models") or {}).items()},
        degraded_languages=[str(item) for item in body.get("degraded_languages") or []],
        entities=[str(item) for item in body.get("entities") or []],
        pattern_entities=[str(item) for item in body.get("pattern_entities") or []],
        model_entities=[str(item) for item in body.get("model_entities") or []],
        family_partition=bool(body.get("family_partition", False)),
    )


def _effective_detector_entities(
    service: RedactionServiceHealth | None,
    *,
    pattern_matching: bool | None,
    ner: bool | None,
) -> RedactionServiceHealth | None:
    """Narrow a reachable detector report to its enabled recognizer families.

    The service reports every installed label; the gateway knows which families
    its console configuration enabled. Rule building reads `entities`, so
    returning the installed superset here would offer PERSON while NER is off.
    Detection services that predate the family partition leave the report alone.
    """
    if service is None or not service.reachable:
        return service
    if not service.family_partition:
        return service
    patterns_enabled = pattern_matching is not False
    ner_enabled = ner is not False
    if patterns_enabled and ner_enabled:
        return service
    selected: list[str] = []
    if patterns_enabled:
        selected.extend(service.pattern_entities)
    if ner_enabled:
        selected.extend(service.model_entities)
    return service.model_copy(update={"entities": sorted(set(selected))})


async def _redaction_activity(session: SessionDep, window_seconds: int) -> RedactionActivity:
    """What redaction has actually done recently.

    Counted from the ledger rather than from a metric, so it survives a restart
    and agrees with the reports. `redaction_engine` is written per request, which
    is what makes "one engine or two in this window" answerable at all.
    """
    since = utcnow() - timedelta(seconds=window_seconds)
    redacting = UsageRecord.redaction_engine.is_not(None) & (UsageRecord.redaction_engine != "noop")
    row = (
        await session.execute(
            select(
                func.count(UsageRecord.id),
                func.coalesce(func.sum(case((redacting, 1), else_=0)), 0),
                func.coalesce(func.sum(UsageRecord.redacted_entity_count), 0),
            ).where(
                UsageRecord.created_at >= since,
                UsageRecord.status != UsageStatus.IN_PROGRESS,
            )
        )
    ).one()
    engines = (
        (
            await session.execute(
                select(UsageRecord.redaction_engine)
                .where(UsageRecord.created_at >= since, redacting)
                .group_by(UsageRecord.redaction_engine)
                .order_by(UsageRecord.redaction_engine)
            )
        )
        .scalars()
        .all()
    )
    return RedactionActivity(
        window_seconds=window_seconds,
        requests=int(row[0] or 0),
        requests_redacted=int(row[1] or 0),
        entities_redacted=int(row[2] or 0),
        engines=[name for name in engines if name],
    )


def _redaction_warnings(
    config: RedactionSettings,
    engine: str,
    service: RedactionServiceHealth | None,
    *,
    policy_types: list[str] | None = None,
    presidio_pattern_matching: bool | None = None,
    presidio_ner: bool | None = None,
) -> list[str]:
    """What is wrong with this configuration, in words.

    The point of the screen. A configuration dump tells an operator what the
    settings say; these tell them the settings are not achieving what they look
    like they achieve — which is the failure mode of a redaction layer, because
    detecting nothing looks exactly like finding nothing to detect.

    ``policy_types`` is the effective policy's enumeration (None when the
    default mode is on and the set is not enumerable): merged with the env
    var's types, because a rule set on the screen must be checked as hard as
    one set in the environment.
    """
    notes: list[str] = []

    if not _engine_redacts(engine):
        notes.append(
            f"Redaction is not enabled: the engine is '{engine}', so prompts reach the "
            "provider exactly as the caller sent them."
        )
        return notes

    if presidio_pattern_matching is False and presidio_ner is False:
        notes.append(
            "Both Presidio pattern matching and named-entity recognition are off, so the "
            "detection service returns no findings."
        )

    if (
        service is not None
        and service.reachable
        and not service.family_partition
        and (presidio_pattern_matching is False or presidio_ner is False)
    ):
        # A pre-partition detector ignores the request flags. Leaving the
        # entity list unfiltered is the safe direction, but the switches would
        # otherwise look effective while changing nothing.
        notes.append(
            "The detection service predates independently selectable families, so a "
            "switched-off family is still running. Update the detector before "
            "relying on these switches."
        )

    if config.fail_open:
        # Worth a warning at all because a redaction layer that silently stops
        # redacting is worse than an outage: nothing else on the screen says the
        # prompts of the last hour went out in the clear.
        notes.append(
            "fail_open is on, so a detection failure forwards the prompt unredacted "
            "instead of refusing the request."
        )

    if service is not None and not service.reachable:
        notes.append(
            "The detection service is not answering. "
            + (
                "With fail_open off, every request needing redaction is being refused."
                if not config.fail_open
                else "With fail_open on, prompts are currently going upstream unredacted."
            )
        )

    if service is not None and service.reachable:
        if service.languages and config.language not in service.languages:
            notes.append(
                f"The service does not serve language '{config.language}'; it offers "
                f"{', '.join(service.languages)}, so detection finds little or nothing."
            )
        elif config.language in service.degraded_languages:
            notes.append(
                f"'{config.language}' is served without a named-entity model, so fewer "
                "entities are found than for a fully supported language."
            )

        if (config.entity_types or policy_types) and service.entities:
            # Both sources of truth: the env enumeration and the effective
            # policy's. Patterns are excluded by construction — detected_types
            # carries only entity types, patterns run in the gateway itself.
            # Upper-cased for the same reason the policy stores them that way:
            # entity labels are case-free.
            unknown = sorted(
                {name.upper() for name in (config.entity_types or []) + (policy_types or [])}
                - set(service.entities)
            )
            if unknown:
                notes.append(
                    "Entity types the policy protects but the service does not detect — "
                    f"those rules are inert and the values reach providers unprotected: "
                    f"{', '.join(unknown)}."
                )

    if not config.restore_in_response:
        # Deliberate for some deployments and surprising in most, which is why it
        # is a warning rather than a line in the configuration dump.
        notes.append(
            "restore_in_response is off, so callers receive placeholders rather than "
            "the original values."
        )

    return notes


def _engine_options(
    settings: Settings, active: str, service: RedactionServiceHealth | None
) -> list[RedactionEngineOption]:
    """Every installed engine, with what stops each one being enabled.

    Computed server-side for the same reason the warnings are: the console must
    not offer a button the PATCH would refuse, and the rule that decides is the
    engine's own constructor plus the environment it would run in. Working that
    out in the browser would mean the browser knowing which settings each engine
    needs, which is exactly the vendor knowledge a registry exists to hold.
    """
    options: list[RedactionEngineOption] = []
    for info in redaction_registry.describe():
        blocked: str | None = None
        if info.needs_endpoint and not settings.redaction.endpoint:
            blocked = (
                "No detection endpoint is configured. Set GATEWAY_REDACTION__ENDPOINT and restart."
            )
        elif info.needs_endpoint and not settings.redaction.placeholder_key.get_secret_value():
            # The stability caveat stays in the message: choosing a throwaway
            # value here silently unlinks every placeholder in an old transcript
            # from the one the next request produces.
            blocked = (
                "No placeholder key is configured. Set GATEWAY_REDACTION__PLACEHOLDER_KEY "
                "and restart; it must stay stable for as long as the transcripts it "
                "labelled are kept."
            )
        # The unreachable check applies only to an engine that is *not* already
        # running: the health of the one in force is reported separately, and
        # refusing to re-enable a currently-broken engine would leave an operator
        # unable to switch away from it and back during an incident.
        elif (
            info.needs_endpoint
            and info.name != active
            and service is not None
            and not service.reachable
        ):
            blocked = f"The detection service is not answering: {service.detail}"
        options.append(
            RedactionEngineOption(
                name=info.name,
                label=info.label,
                description=info.description,
                needs_endpoint=info.needs_endpoint,
                redacts=info.redacts,
                is_active=info.name == active,
                # The engine's own reachability answer — an unreachable
                # detection service is exactly why an operator might want to
                # switch away and needs to see why re-enabling would fail.
                blocked_reason=blocked,
            )
        )
    return options


async def _redaction_response(
    *,
    session: AsyncSession,
    settings: Settings,
    request: Request,
    http: Any,
    window_seconds: int,
) -> RedactionStatusResponse:
    """The whole status document, shared by the GET and the PATCH.

    The PATCH returns the same shape so the console never has to guess what its
    own change produced — and so a change that was accepted but has not reached
    the other workers yet is visible as ``propagation_seconds`` rather than as a
    screen that looks wrong.
    """
    config = settings.redaction
    resolver: RedactionResolver | None = getattr(request.app.state, "redaction", None)
    # From the constructed redactor, not the setting and not the stored row: if
    # they ever disagree, reporting anything else describes a deployment that
    # does not exist.
    live: Redactor | None = getattr(request.app.state, "redactor", None)
    engine = getattr(live, "name", None) or config.engine

    service = await _redaction_service_health(http, settings, engine)
    stored = await current_engine(session)
    changed_by: str | None = None
    if stored is not None and stored.created_by is not None:
        changed_by = (
            await session.execute(select(User.email).where(User.id == stored.created_by))
        ).scalar_one_or_none()

    # A stored null leaves the deployment default in force. Resolved once so the
    # status, the narrowed detector report and the warnings cannot disagree.
    pattern_matching = (
        stored.presidio_pattern_matching
        if stored is not None and stored.presidio_pattern_matching is not None
        else config.presidio_pattern_matching
    )
    ner = (
        stored.presidio_ner
        if stored is not None and stored.presidio_ner is not None
        else config.presidio_ner
    )
    service = _effective_detector_entities(service, pattern_matching=pattern_matching, ner=ner)
    from gateway.privacy.engines import switches_from

    switches = switches_from(stored, settings)
    # The engine to bring back when privacy is turned on again: the newest one that redacts.
    restore = next(
        (
            row.engine
            for row in (
                await session.execute(
                    select(RedactionConfig).order_by(RedactionConfig.created_at.desc()).limit(25)
                )
            ).scalars()
            if _engine_redacts(row.engine)
        ),
        config.engine if _engine_redacts(config.engine) else None,
    )

    return RedactionStatusResponse(
        engine=engine,
        enabled=_engine_redacts(engine),
        endpoint=_sanitised_endpoint(config.endpoint),
        installed_engines=redaction_registry.available(),
        engines=_engine_options(settings, engine, service),
        source=resolver.source if resolver is not None else "environment",
        configured=(
            RedactionConfigChange(
                engine=stored.engine,
                presidio_pattern_matching=stored.presidio_pattern_matching,
                presidio_ner=stored.presidio_ner,
                spacy_enabled=stored.spacy_enabled,
                gliner_enabled=stored.gliner_enabled,
                reason=stored.reason,
                changed_at=stored.created_at,
                changed_by=changed_by,
            )
            if stored is not None
            else None
        ),
        propagation_seconds=(resolver.refresh_seconds if resolver is not None else 0.0),
        fail_open=config.fail_open,
        restore_in_response=config.restore_in_response,
        restore_in_tool_arguments=config.restore_in_tool_arguments,
        language=config.language,
        score_threshold=config.score_threshold,
        presidio_pattern_matching=pattern_matching,
        presidio_ner=ner,
        restore_engine=restore,
        patterns_enabled=switches.patterns,
        spacy_enabled=switches.spacy,
        gliner_enabled=switches.gliner,
        entity_types=list(config.entity_types) if config.entity_types else None,
        # From the resolver, not from the environment: the policy in force may be
        # a stored one, and reporting the setting instead would describe a
        # deployment that does not exist — the same rule `engine` follows above.
        policy=resolver.policy if resolver is not None else config.policy,
        policy_source=resolver.policy_source if resolver is not None else "environment",
        timeout_seconds=config.timeout_seconds,
        cache_size=config.cache_size,
        placeholder_key_set=bool(config.placeholder_key.get_secret_value()),
        service=service,
        activity=await _redaction_activity(session, window_seconds),
        # The effective policy, not the env var: since ADR 0037 the rules an
        # admin sets on this very screen are the policy in force, and a
        # mismatch check that read only `entity_types` would bless a policy
        # the screen itself made unusable.
        warnings=_redaction_warnings(
            config,
            engine,
            service,
            policy_types=resolver.policy.detected_types() if resolver else None,
            presidio_pattern_matching=pattern_matching,
            presidio_ner=ner,
        ),
    )


@router.get("/redaction", response_model=RedactionStatusResponse)
async def redaction_status(
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    http: ControlHttpDep,
    request: Request,
    window_seconds: int = 86_400,
) -> RedactionStatusResponse:
    """The redaction layer as this worker is running it."""
    if not 60 <= window_seconds <= 366 * 86_400:
        raise BadRequestError("window_seconds must be between 60 and one year.")
    return await _redaction_response(
        session=session,
        settings=settings,
        request=request,
        http=http,
        window_seconds=window_seconds,
    )


def _engine_audit(row: Any, settings: Settings) -> dict[str, Any]:
    """The engine decision as the audit log keeps it: the engine, the switches, the reason."""
    from gateway.privacy.engines import switches_from

    switches = switches_from(row, settings)
    return {
        "engine": getattr(row, "engine", None) or settings.redaction.engine,
        "patterns": switches.patterns,
        "spacy": switches.spacy,
        "gliner": switches.gliner,
        "reason": getattr(row, "reason", ""),
    }


async def _refuse_switching_off_a_used_detector(
    session: AsyncSession, http: Any, settings: Settings, proposed: Any
) -> None:
    """A detector an active policy reads with cannot be switched off (409, naming the policies).

    The same rule as deactivating a policy a pipeline applies: nothing that is in use
    is removed from under it.
    """
    from gateway.models import RedactionPolicyRecord, UserPolicy
    from gateway.privacy.engines import (
        current_switches,
        fetch_engines,
        switches_from,
        users_of_detectors,
    )

    now = await current_switches(session, settings)
    then = switches_from(proposed, settings)
    turning_off = [
        name
        for name, was, will in (
            ("patterns", now.patterns, then.patterns),
            ("spacy", now.spacy, then.spacy),
            ("gliner", now.gliner, then.gliner),
        )
        if was and not will
    ]
    if not turning_off:
        return
    rows = (
        await session.execute(
            select(RedactionPolicyRecord.name, RedactionPolicyRecord.policy).where(
                RedactionPolicyRecord.is_active.is_(True)
            )
        )
    ).all()
    # A policy with no engine reads with the service's own default engine.
    report = await fetch_engines(http, settings)
    if not report.reachable and settings.redaction.endpoint:
        # Which policies use a detector cannot be told without the service's own lists
        # (which engine a policy with none named reads with, which engine exposes a type).
        raise ConflictError(
            f"A detector cannot be switched off now: {', '.join(turning_off)}. The redaction "
            "service cannot be asked, so it can't be checked which policies use it right now. "
            "Try again when it answers."
        )
    # (With no service configured at all there is nothing to ask: the check runs on the
    # policies alone.)
    default = next((e.name for e in report.engines if e.default), None)
    users = (await session.execute(select(UserPolicy.name, UserPolicy.rules))).all()
    used = users_of_detectors(
        [(r[0], r[1]) for r in rows],
        default,
        [(u[0], u[1]) for u in users],
        {e.name: {t.upper() for t in e.entities} for e in report.engines},
    )
    labels = {"patterns": "The patterns", "spacy": "spaCy", "gliner": "GLiNER"}
    for name in turning_off:
        if used[name]:
            raise ConflictError(
                f"{labels[name]} cannot be switched off: used by {', '.join(sorted(used[name]))}. "
                "Deactivate those policies or remove the items that need it first."
            )


@router.put("/redaction/engine", response_model=RedactionStatusResponse)
async def set_redaction_engine(
    payload: RedactionEngineRequest,
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    http: ControlHttpDep,
    request: Request,
) -> RedactionStatusResponse:
    """Enable one installed engine, or switch the layer off by naming ``noop``.

    PUT rather than PATCH: there is one field and it is set outright, and a
    partial update of a single value is a distinction without a difference.

    Four refusals, in this order, and each of them prevents a *silent* failure
    rather than a noisy one:

    1. **An engine that is not installed.** Named with what is, never substituted.
       The registry's own rule, for its own reason: a gateway that believes
       redaction is on when it is not is the worst available outcome.
    2. **An engine the environment cannot satisfy** — a detection engine with no
       endpoint, or no placeholder key. Refused before the row is written rather
       than after, so the database never holds a configuration that cannot run.
       Saving it would mean every worker logging a construction failure on its
       next poll and continuing with the old engine, which looks like the change
       not working and reads like a bug.
    3. **A detection engine whose service is not answering.** Test before save,
       the same rule providers follow. Skipped when it is already the engine in
       force, or an operator could not switch away from a broken engine and back.
    4. **Switching the layer off without saying why.** The one change that makes
       the system quietly stop protecting anything, so it is the one that has to
       be typed out. Recorded on the row, permanently.

    The redactor for *this* worker is replaced before returning, so the operator's
    own next request sees the change. Other workers pick it up within
    ``propagation_seconds``.
    """
    engine = payload.engine.strip()
    info = {entry.name: entry for entry in redaction_registry.describe()}.get(engine)
    if info is None:
        # Third-party engines register under the 'llmp.redactors' entry-point
        # group (ADR 0026). That is how a name gets
        # into the installed list, and not something an operator acts on here.
        raise BadRequestError(
            f"unknown redaction engine {engine!r}. Installed: "
            f"{', '.join(redaction_registry.available())}."
        )

    # A reason is *accepted* and kept, and no longer demanded. It used to be
    # required for the one switch that stops redaction entirely, on the grounds
    # that a later review would read it. Asked to drop it, and the argument for
    # dropping it is better than the argument that put it there: a required
    # field on the only path that turns protection off is friction exactly
    # where an operator is already being told, in red, what the change does —
    # and a sentence typed to get past a dialog is not an audit trail. What
    # actually survives the change is still recorded without it: the engine,
    # who switched it, and when.
    reason = payload.reason.strip() or "Changed from the console"

    # Proves the engine can actually be built in this environment, using the same
    # code path the resolver will use. Refusing here is the difference between an
    # error the operator sees and a construction failure in a log they do not.
    try:
        candidate = build_for(
            settings.redaction,
            engine,
            presidio_pattern_matching=payload.presidio_pattern_matching,
            presidio_ner=payload.presidio_ner,
        )
    except (redaction_registry.UnknownEngineError, ValueError) as exc:
        raise BadRequestError(
            f"{engine!r} cannot run with this deployment's configuration: {exc}"
        ) from exc

    live: Redactor | None = getattr(request.app.state, "redactor", None)
    already_running = getattr(live, "name", None) == engine
    if info.needs_endpoint and not already_running:
        probe = await _redaction_service_health(http, settings, engine)
        if probe is not None and not probe.reachable:
            await _close_quietly(candidate)
            # Enabling it anyway would fail every request needing redaction, or,
            # with fail_open on, forward every prompt unredacted.
            raise ConflictError(
                f"the detection service is not answering, so {engine!r} was not "
                f"enabled: {probe.detail}."
            )

    pattern_matching = payload.presidio_pattern_matching
    ner = payload.presidio_ner
    spacy, gliner = payload.spacy_enabled, payload.gliner_enabled
    if spacy is not None or gliner is not None:
        # The family switch the detection service understands is derived from the per-engine
        # switches (on while either engine is), never taken from the payload alone.
        derived = spacy is not False or gliner is not False
        if ner is not None and ner != derived:
            raise BadRequestError(
                "presidio_ner contradicts the per-engine switches: it is on while spaCy or "
                "GLiNER is. Send only the per-engine switches."
            )
        ner = derived
    await _refuse_switching_off_a_used_detector(
        session,
        http,
        settings,
        SimpleNamespace(
            presidio_pattern_matching=pattern_matching,
            presidio_ner=ner,
            spacy_enabled=spacy,
            gliner_enabled=gliner,
        ),
    )

    previous = await current_engine(session)
    row = RedactionConfig(
        engine=engine,
        presidio_pattern_matching=pattern_matching,
        presidio_ner=ner,
        spacy_enabled=spacy,
        gliner_enabled=gliner,
        reason=reason,
        created_by=admin.id,
    )
    session.add(row)
    await session.flush()
    record_audit(
        session,
        admin,
        "redaction_engine.set",
        "redaction_config",
        row.id,
        engine,
        before=_engine_audit(previous, settings),
        after=_engine_audit(row, settings),
    )
    await session.commit()

    # This worker, immediately. The resolver would get there within its poll
    # interval anyway, but an operator who just changed the engine should not have
    # to reload twice to see it, and `refresh` is what keeps the row id in step so
    # the next poll does not rebuild again.
    await _close_quietly(candidate)
    if (resolver := getattr(request.app.state, "redaction", None)) is not None:
        await resolver.refresh()

    logger.warning(
        "redaction engine set to %r by %s (%s)",
        engine,
        admin.email or admin.id,
        reason or "no reason given",
    )
    return await _redaction_response(
        session=session,
        settings=settings,
        request=request,
        http=http,
        window_seconds=86_400,
    )


# -- the preview box ---------------------------------------------------------


@runtime_checkable
class _DetectingRedactor(Protocol):
    """An engine that can report spans without rewriting anything.

    Not part of the ``Redactor`` protocol: the request path never needs the
    spans, only the rewritten messages, and widening the interface every engine
    must implement for the sake of one admin screen is the wrong trade. Asked
    for structurally instead, so ``noop`` — which detects nothing and says so —
    simply does not match.
    """

    async def detect(
        self, texts: list[str], *, policy: RedactionPolicy | None = ...
    ) -> list[list[EntitySpan]]: ...


@router.post("/redaction/preview", response_model=RedactionPreviewResponse)
async def preview_redaction(
    payload: RedactionPreviewRequest,
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    request: Request,
) -> RedactionPreviewResponse:
    """Run the real redaction path over a sample and report what it did.

    **Not a proxy to ``/detect``.** The spans alone answer "what does the
    detector find", which is not the question anyone has: the question is *what
    would the provider receive*, and that is the modes, the per-type thresholds,
    the allow-list and the overlap resolution — none of which live in the
    detector. So this calls ``apply_spans`` with the effective policy, over a
    throwaway ``PlaceholderMap``, exactly as a request would.

    Two things this route does deliberately differently from a request:

    * **A block is a 200 with ``blocked: true``**, never a 403. This is a
      preview; refusing it would make the tool look broken at the exact moment
      it is doing its job, and an operator checking whether a rule blocks needs
      the answer rather than an error.
    * **Nothing here is logged.** Not the sample, not the spans, not the
      rewrite. Within a week of shipping this box will contain the real prompt
      that came back wrong — that is what it is for — and a redaction inspector
      that writes unredacted personal data to the log file has defeated itself.
    """
    resolver: RedactionResolver | None = getattr(request.app.state, "redaction", None)
    # Typed as `object` rather than `Redactor` so the structural check below can
    # narrow it: an engine that can report spans is a wider interface than the
    # request path's, not a narrower one.
    redactor: object = getattr(request.app.state, "redactor", None)
    engine = getattr(redactor, "name", None) or settings.redaction.engine

    effective = EffectivePolicy(
        policy=resolver.policy if resolver is not None else settings.redaction.policy
    )
    if payload.policy is not None:
        # A policy that is not saved yet: the policy page previews the form as it
        # stands, which no stored policy can answer. Its own effect is the
        # question, so nothing else is folded in.
        effective = EffectivePolicy(policy=payload.policy.stamp(EntityMode.REDACT))
    elif payload.policy_id is not None:
        stored = await session.get(RedactionPolicyRecord, payload.policy_id)
        if stored is None:
            raise NotFoundError(f"No redaction policy with id {payload.policy_id}.")
        effective = EffectivePolicy(
            policy=PolicyDefinition.from_stored(stored.policy or {}).stamp(EntityMode.REDACT),
            rule_id=stored.id,
        )

    if not isinstance(redactor, _DetectingRedactor):
        return RedactionPreviewResponse(
            engine=engine,
            scope=effective.scope,
            rule_id=effective.rule_id,
            policy=effective.policy,
            redacted_text=payload.text,
            note=(
                f"the {engine!r} engine detects nothing, so this sample would reach "
                "the provider exactly as it is written"
            ),
        )

    try:
        spans = (await redactor.detect([payload.text], policy=effective.policy))[0]
    except EngineUnavailableError as exc:
        # A switched-off or missing engine the policy needs: a named 503, not a 500.
        raise ServiceUnavailableError(
            f"The redaction policy cannot be tried: {exc.reason or exc}. "
            "Switch the detector on (Detectors tab) or change the policy."
        ) from exc
    described = [
        RedactionPreviewSpan(
            entity_type=span.entity_type,
            start=span.start,
            end=span.end,
            score=span.score,
            mode=effective.policy.mode_for(span.entity_type).value,
            threshold=effective.policy.threshold_for(
                span.entity_type, settings.redaction.score_threshold
            ),
            allow_listed=effective.policy.allows(span.slice_of(payload.text)),
        )
        for span in spans
    ]

    # A throwaway map: nothing here is restored into a response, and keeping it
    # would be keeping the real values of whatever the admin pasted.
    placeholders = PlaceholderMap()
    try:
        rewritten, count = apply_spans(
            payload.text,
            spans,
            key=settings.redaction.placeholder_key.get_secret_value().encode(),
            placeholders=placeholders,
            policy=effective.policy,
            default_threshold=settings.redaction.score_threshold,
            scope=effective.scope,
            user_patterns=effective.user_pattern_keys(),
        )
    except ContentBlockedError as exc:
        return RedactionPreviewResponse(
            engine=engine,
            scope=effective.scope,
            rule_id=effective.rule_id,
            policy=effective.policy,
            spans=described,
            redacted_text=None,
            blocked=True,
            blocked_reason=str(exc),
        )

    return RedactionPreviewResponse(
        engine=engine,
        scope=effective.scope,
        rule_id=effective.rule_id,
        policy=effective.policy,
        spans=described,
        redacted_text=rewritten,
        entity_count=count,
    )
