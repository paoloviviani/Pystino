"""Admin: the sign-in policy, email settings and identity providers."""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Query, Request, status
from sqlalchemy import (
    ColumnElement,
    func,
    select,
)

from gateway import identity_policy
from gateway.config import (
    Settings,
)
from gateway.deps import (
    AdminUserDep,
    SessionDep,
    SettingsDep,
)
from gateway.email_config import effective_smtp
from gateway.errors import (
    BadRequestError,
)
from gateway.identity_events import record_event
from gateway.identity_registry import (
    list_providers as list_provider_records,
)
from gateway.identity_registry import (
    lock_reseed,
    removal_blocker,
)
from gateway.mail import MailDeliveryError, send_mail_async
from gateway.models import (
    DirectoryEntry,
    Group,
    IdentityEventAction,
    IdentityEventActor,
    IdentityProvider,
    Membership,
    User,
)
from gateway.oidc import PENDING_USER_ISSUER
from gateway.oidc_policy import (
    CAPABILITY_MODES,
    GROUP_FALLBACKS,
    JOIN_MODES,
    LEGACY_CAPABILITY_MODES,
    effective_policy,
    environment_policy,
    pending_policy_row,
)
from gateway.routers.admin_common import (
    _CAPABILITY_FLAG_COLUMNS,
    ConflictError,
    NotFoundError,
    _latest_oidc_config,
    _refresh_policy_resolver,
    _require_chat,
)
from gateway.schemas import (
    EmailSettingsResponse,
    EmailTestRequest,
    EmailTestResponse,
    IdentityProviderResponse,
    OidcMappingRule,
    OidcPolicyChange,
    OidcPolicyPreviewResponse,
    OidcPolicyResponse,
    OidcPolicyUpdateRequest,
)

router = APIRouter(prefix="/api/admin", tags=["administration"])

# -- identity policy (ADR 0048) ------------------------------------------------


async def _oidc_policy_response(request: Request, session: SessionDep) -> OidcPolicyResponse:
    """The policy in force, plus the record of the newest decision."""
    resolver = getattr(request.app.state, "oidc_policy", None)
    policy = (
        resolver.policy
        if resolver is not None
        else environment_policy(request.app.state.settings.oidc, request.app.state.settings.access)
    )
    stored = await _latest_oidc_config(session)
    changed_by: str | None = None
    if stored is not None and stored.created_by is not None:
        changed_by = await session.scalar(select(User.email).where(User.id == stored.created_by))
    return OidcPolicyResponse(
        auto_provision=policy.auto_provision,
        unknown_user_policy=policy.unknown_user_policy,
        join_mode=policy.join_mode,
        required_groups=list(policy.required_groups),
        group_fallback=policy.group_fallback,
        groups_claim=policy.groups_claim,
        group_mappings=[
            OidcMappingRule(idp=idp, local=local) for idp, local in policy.group_mappings.items()
        ],
        code_agents_mode=policy.code_agents_mode,
        api_keys_mode=policy.api_keys_mode,
        local_connectors_mode=policy.local_connectors_mode,
        byok_mode=policy.byok_mode,
        console_mode=policy.console_mode,
        byok_private_networks=policy.byok_private_networks,
        source=policy.source,
        sources=policy.sources,
        configured=(
            OidcPolicyChange(
                reason=stored.reason,
                changed_at=stored.created_at,
                changed_by=changed_by,
            )
            if stored is not None
            else None
        ),
        propagation_seconds=(resolver.refresh_seconds if resolver is not None else 0.0),
    )


@router.get("/oidc/policy/preview", response_model=OidcPolicyPreviewResponse)
async def preview_oidc_policy(
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    join_mode: str = "group",
    #: Repeated `?required_groups=a&required_groups=b`: the console sends the
    #: set as it is, and a comma inside a group name cannot be mistaken for a
    #: separator.
    required_groups: list[str] = Query(default=[]),
    # ADR 0096 (amended): the bulk actions' preview. `bulk_capability` names
    # the flag and `bulk_value` its new state; the counts answer "how many
    # active non-admin people gain / lose it", which the console confirms
    # before applying. Either may be asked alone, and together they are a
    # preview of the same flag both ways.
    bulk_capability: Literal["code_agents", "api_keys", "local_connectors", "byok", "console"]
    | None = None,
    bulk_value: bool | None = None,
    code_agents_mode: str | None = None,
    api_keys_mode: str | None = None,
    local_connectors_mode: str | None = None,
    byok_mode: str | None = None,
    console_mode: str | None = None,
) -> OidcPolicyPreviewResponse:
    """What saving this group gate would do (ADR 0095 §7, ADR 0096).

    Counted over effective memberships, in SQL: ``would_be_refused`` is the
    active, non-admin accounts holding none of the named active groups —
    the people who lose access at their next request, which the console
    confirms before saving. Only ``group`` mode is previewable; anything
    else is a 400.

    A bulk preview (`bulk_capability` + `bulk_value`) counts the active,
    non-admin people who would gain or lose that capability — "how many"
    is the confirm dialog's whole content. A person gains when they hold
    no active flagged group today and would hold one after; loses when the
    reverse. Admins are exempt either way, so they never count.
    """
    if bulk_capability in ("code_agents", "local_connectors") or (
        code_agents_mode is not None or local_connectors_mode is not None
    ):
        _require_chat(settings, "Code agents and local connectors")
    want_bulk = bulk_capability is not None or bulk_value is not None
    want_capabilities = (
        code_agents_mode is not None
        or api_keys_mode is not None
        or local_connectors_mode is not None
        or byok_mode is not None
        or console_mode is not None
    )
    if not want_bulk and not want_capabilities:
        if join_mode != "group":
            raise BadRequestError("Only join_mode 'group' has a preview.")
        names = [name.strip() for name in required_groups if name.strip()]
        if not names:
            raise BadRequestError("Name at least one required group to preview.")
    elif want_bulk and (bulk_capability is None or bulk_value is None):
        raise BadRequestError("bulk_capability and bulk_value go together.")
    active_users = await session.scalar(
        select(func.count())
        .select_from(User)
        .where(User.is_active.is_(True), User.issuer != PENDING_USER_ISSUER)
    )
    admins_exempt = await session.scalar(
        select(func.count())
        .select_from(User)
        .where(User.is_active.is_(True), User.is_admin.is_(True))
    )
    would_be_refused: int = 0
    if not want_bulk and not want_capabilities:
        held = (
            select(Membership.user_id)
            .join(Group, Group.id == Membership.group_id)
            .where(Group.name.in_(names), Group.is_active.is_(True))
            .distinct()
        )
        would_be_refused = (
            await session.scalar(
                select(func.count())
                .select_from(User)
                .where(
                    User.is_active.is_(True),
                    User.is_admin.is_(False),
                    User.issuer != PENDING_USER_ISSUER,
                    User.id.not_in(held),
                )
            )
            or 0
        )

    would_gain: int | None = None
    would_lose: int | None = None
    if want_bulk:
        assert bulk_capability is not None and bulk_value is not None
        flag = _CAPABILITY_FLAG_COLUMNS[bulk_capability]
        if bulk_value:
            # Gaining: active non-admin people holding no active flagged
            # group today — exactly the people the bulk turn-on grants it to.
            would_gain = await _would_lose(session, flag.is_(True))
        else:
            # Losing: active non-admin people whose every active group is
            # flagged — the turn-off takes their last one away. Someone with
            # one unflagged group left keeps the capability.
            flagged_only = (
                select(Membership.user_id)
                .join(Group, Group.id == Membership.group_id)
                .where(Group.is_active.is_(True), flag.is_(False))
                .distinct()
            )
            holds_flagged = (
                select(Membership.user_id)
                .join(Group, Group.id == Membership.group_id)
                .where(Group.is_active.is_(True), flag.is_(True))
                .distinct()
            )
            would_lose = await session.scalar(
                select(func.count())
                .select_from(User)
                .where(
                    User.is_active.is_(True),
                    User.is_admin.is_(False),
                    User.issuer != PENDING_USER_ISSUER,
                    User.id.in_(holds_flagged),
                    User.id.not_in(flagged_only),
                )
            )
            would_lose = would_lose or 0

    return OidcPolicyPreviewResponse(
        active_users=active_users or 0,
        would_be_refused=would_be_refused or 0,
        admins_exempt=admins_exempt or 0,
        would_gain=would_gain,
        would_lose=would_lose,
    )


async def _would_lose(session: SessionDep, flag_condition: ColumnElement[bool]) -> int:
    """Active, non-admin people holding no active group with the flag."""
    held = (
        select(Membership.user_id)
        .join(Group, Group.id == Membership.group_id)
        .where(Group.is_active.is_(True), flag_condition)
        .distinct()
    )
    count = await session.scalar(
        select(func.count())
        .select_from(User)
        .where(
            User.is_active.is_(True),
            User.is_admin.is_(False),
            User.issuer != PENDING_USER_ISSUER,
            User.id.not_in(held),
        )
    )
    return count or 0


@router.get("/oidc/policy", response_model=OidcPolicyResponse)
async def get_oidc_policy_view(
    admin: AdminUserDep, session: SessionDep, request: Request
) -> OidcPolicyResponse:
    """The identity policy in force, and the newest decision behind it."""
    return await _oidc_policy_response(request, session)


# -- email configuration (ADR 0051) -------------------------------------------


@router.get("/email", response_model=EmailSettingsResponse)
async def get_email_settings(
    admin: AdminUserDep, session: SessionDep, request: Request
) -> EmailSettingsResponse:
    """The mail configuration in force — the row's, or the environment's.

    Read-only (ADR 0093 §1, §14): mail is one setting now (``GATEWAY_SMTP__*``),
    so there is nothing here for an administrator to edit. The fold over an
    old console-set ``EmailSettings`` row stays, for a deployment upgrading
    from before this stage; nothing writes a new one.
    """
    effective = await effective_smtp(session, request.app.state.settings, request.app.state.secrets)
    return EmailSettingsResponse(
        host=effective.host,
        port=effective.port,
        username=effective.username,
        from_address=effective.from_address,
        has_password=bool(effective.password),
        source=effective.source,
        enabled=effective.enabled,
    )


@router.post("/email/test", response_model=EmailTestResponse)
async def test_email_settings(
    payload: EmailTestRequest, admin: AdminUserDep, session: SessionDep, request: Request
) -> EmailTestResponse:
    """Send a test email with the configuration in force, and say what happened.

    The point of this endpoint is the error: a wrong host, a refused TLS
    handshake or a rejected login is exactly the thing an operator needs to see
    *before* a person is sitting on a reset page wondering where the mail went.
    The message says who asked for it, so a test mail is never mistaken for a
    real one.
    """
    effective = await effective_smtp(session, request.app.state.settings, request.app.state.secrets)
    if not effective.usable:
        return EmailTestResponse(
            ok=False,
            detail="Email is not configured: set the SMTP host and a From address first.",
        )
    try:
        await send_mail_async(
            effective.to_smtp_settings(),
            payload.to.strip(),
            "Pystino — test email",
            "This is a test message from the Pystino gateway, sent from the "
            "Settings screen. If you are reading it, the mail configuration "
            "works.",
        )
    except MailDeliveryError as exc:
        return EmailTestResponse(ok=False, detail=str(exc))
    return EmailTestResponse(ok=True, detail="The message was handed to the mail server.")


# -- identity providers (ADR 0051) ---------------------------------------------


def _idp_response(
    record: Any, *, user_count: int = 0, removable: bool = False, kept_reason: str = ""
) -> IdentityProviderResponse:
    return IdentityProviderResponse(
        id=record.id,
        name=record.name,
        issuer=record.issuer,
        client_id=record.client_id,
        has_client_secret=bool(record.client_secret),
        scopes=list(record.scopes),
        groups_claim=record.groups_claim,
        fetch_userinfo=record.fetch_userinfo,
        group_mappings=[
            OidcMappingRule(idp=idp, local=local) for idp, local in record.group_mappings.items()
        ],
        link_by_email=record.link_by_email,
        group_sync=record.group_sync.value,
        is_enabled=record.is_enabled,
        source=record.source,
        internal_base_url=record.internal_base_url,
        logout_url=record.logout_url,
        default_logout_url=identity_policy.default_logout_url(record.kind, record.issuer),
        kind=record.kind,
        group_source=record.group_source,
        admin_source=record.admin_source,
        admin_claim=record.admin_claim,
        admin_values=list(record.admin_values),
        subject_claim=record.subject_claim,
        sync_adapter=record.sync_adapter,
        sync_interval_minutes=record.sync_interval_minutes,
        sync_deprovision=record.sync_deprovision,
        sync_create_users=record.sync_create_users,
        sync_confirmed=record.sync_confirmed,
        capabilities=identity_policy.capabilities(record.kind).as_dict(),
        user_count=user_count,
        removable=removable,
        kept_reason=kept_reason,
    )


@router.get("/identity-providers", response_model=list[IdentityProviderResponse])
async def list_identity_providers(
    admin: AdminUserDep, session: SessionDep, request: Request
) -> list[IdentityProviderResponse]:
    """Every configured identity provider, rows and any environment fallback.

    Read-only apart from removing a spent previous provider (ADR 0093 §14): the
    provider row is a projection of the environment now, re-seeded at every
    start, so there is nothing here for an administrator to create or edit.
    ``./configure`` is where this changes. Each disabled row says whether it
    can be removed (``removable``) or why it is kept (``kept_reason``), so the
    console decides the button up front instead of discovering a 409.
    """
    settings: Settings = request.app.state.settings
    records = await list_provider_records(
        session, settings, request.app.state.secrets, enabled_only=False
    )
    by_issuer = select(User.issuer, func.count(User.id)).group_by(User.issuer)
    counts: dict[str, int] = dict((await session.execute(by_issuer)).tuples().all())
    out: list[IdentityProviderResponse] = []
    for record in records:
        # The environment fallback has no row to remove, and an enabled row is
        # the environment's; only a stored, disabled row is ever a candidate.
        reason = ""
        if record.source == "console" and not record.is_enabled:
            reason = await removal_blocker(
                session,
                provider_id=record.id,
                issuer=record.issuer,
                is_enabled=record.is_enabled,
            )
        removable = record.source == "console" and not record.is_enabled and not reason
        out.append(
            _idp_response(
                record,
                user_count=counts.get(record.issuer, 0),
                removable=removable,
                kept_reason=reason,
            )
        )
    return out


@router.delete("/identity-providers/{provider_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_identity_provider(
    provider_id: uuid.UUID, admin: AdminUserDep, session: SessionDep
) -> None:
    """Remove a disabled previous provider nobody signed in through.

    ``reseed_from_env`` keeps the old row when the deployment's IdP changes (so
    people who signed in there can be linked back), which leaves an inactive
    card behind for an IdP that was never used. This is the way to clear it.

    Refused with 409 for an enabled row (the environment owns it) and for a row
    anything still depends on; see :func:`removal_blocker`. The checks and the
    delete share one transaction: the reseed advisory lock keeps a starting
    worker from flipping ``is_enabled`` underneath, and ``FOR UPDATE`` on the
    row keeps ``sign_in`` (which takes ``FOR SHARE`` on it) from attaching a
    person between the count and the delete. Directory entries and sync runs
    go by their ``ON DELETE CASCADE``.
    """
    await lock_reseed(session)
    row = (
        await session.execute(
            select(IdentityProvider).where(IdentityProvider.id == provider_id).with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(f"No identity provider with id {provider_id}.")

    blocker = await removal_blocker(
        session, provider_id=row.id, issuer=row.issuer, is_enabled=row.is_enabled
    )
    if blocker:
        raise ConflictError(blocker)

    entries = (
        await session.execute(
            select(func.count(DirectoryEntry.id)).where(DirectoryEntry.provider_id == row.id)
        )
    ).scalar_one()
    await record_event(
        session,
        actor_type=IdentityEventActor.USER,
        actor_user_id=admin.id,
        actor_label=admin.email or "",
        action=IdentityEventAction.IDP_REMOVE,
        issuer=row.issuer,
        detail={"name": row.name, "directory_entries": entries},
    )
    # The ORM delete is enough for the cascades on PostgreSQL; SQLite enforces
    # them only with the foreign_keys pragma, which `gateway.db` turns on.
    await session.delete(row)
    await session.commit()


@router.put("/oidc/policy", response_model=OidcPolicyResponse)
async def set_oidc_policy(
    payload: OidcPolicyUpdateRequest,
    admin: AdminUserDep,
    session: SessionDep,
    request: Request,
    settings: SettingsDep,
) -> OidcPolicyResponse:
    """Record a new identity-policy decision.

    Append-only, newest row wins. The new row carries the newest stored row's
    answers forward for every field the payload does not send — the console
    saves one field at a time, and storing null for the unsent fields would
    reset the other saves' answers to the environment (a group-mode save
    followed by a fallback-only save would fail open). An explicitly sent
    null still clears the field back to the environment. The change reaches
    every worker within the poll interval; the answering worker refreshes
    immediately so a console that saves and re-reads sees its own decision.
    """
    fields = payload.model_dump(exclude_unset=True)

    join_mode = fields.get("join_mode")
    if join_mode is not None and join_mode not in JOIN_MODES:
        raise BadRequestError(f"join_mode must be one of {', '.join(JOIN_MODES)}.")
    if join_mode is not None and ("auto_provision" in fields or "unknown_user_policy" in fields):
        # join_mode wins over the legacy columns in the fold, so saving both
        # at once would store a knob that silently never applies.
        raise BadRequestError(
            "join_mode replaces auto_provision and unknown_user_policy: "
            "save one or the other, not both."
        )

    if (
        fields.get("code_agents_mode") is not None
        or fields.get("local_connectors_mode") is not None
    ):
        _require_chat(settings, "Code agents and local connectors")
    for knob, label in (
        ("code_agents_mode", "code_agents_mode"),
        ("api_keys_mode", "api_keys_mode"),
        ("local_connectors_mode", "local_connectors_mode"),
        ("byok_mode", "byok_mode"),
        ("console_mode", "console_mode"),
    ):
        value = fields.get(knob)
        # The 0.7.x spellings still save — meaning on/off — for one release
        # (ADR 0096, amended); the fold normalises them on read, so a stored
        # legacy value keeps its behaviour until the console re-saves it.
        if value is not None and value not in (*CAPABILITY_MODES, *LEGACY_CAPABILITY_MODES):
            raise BadRequestError(f"{label} must be 'on' or 'off'.")

    groups_claim = fields.get("groups_claim")
    if groups_claim is not None and not str(groups_claim).strip():
        raise BadRequestError("groups_claim must name a claim (e.g. 'groups').")

    mappings: list[list[str]] | None = None
    if "group_mappings" in fields:
        # An explicitly sent null clears back to env (stored None), not [].
        mappings = None
        if payload.group_mappings is not None:
            mappings = []
            seen_idp: set[str] = set()
            for rule in payload.group_mappings:
                idp, local = rule.idp.strip(), rule.local.strip()
                if not idp or not local:
                    raise BadRequestError("Mapping rules need both an IdP name and a local name.")
                if idp in seen_idp:
                    # Two rows naming the same IdP group cannot both apply; storing
                    # one silently would make the form disagree with the policy.
                    raise BadRequestError(f"Group '{idp}' is mapped more than once.")
                seen_idp.add(idp)
                mappings.append([idp, local])

    cleaned_groups: list[str] | None = None
    if "required_groups" in fields:
        # Same null-clears rule as mappings above.
        cleaned_groups = None
        if payload.required_groups is not None:
            cleaned_groups = []
            for name in payload.required_groups:
                name = str(name).strip()
                if name and name not in cleaned_groups:
                    cleaned_groups.append(name)
            local_names = set((await session.execute(select(Group.name))).scalars().all())
            missing = [name for name in cleaned_groups if name not in local_names]
            if missing:
                raise BadRequestError(
                    f"Unknown groups: {', '.join(missing)}. required_groups names "
                    "local groups — map the identity provider's name to one first."
                )

    group_fallback = fields.get("group_fallback")
    if group_fallback is not None and group_fallback not in GROUP_FALLBACKS:
        raise BadRequestError("group_fallback must be 'refuse' or 'approval'.")

    stored = await _latest_oidc_config(session)
    row = pending_policy_row(stored, fields, required_groups=cleaned_groups, mappings=mappings)
    folded = effective_policy(settings.oidc, row, settings.access)

    unknown = fields.get("unknown_user_policy")
    if unknown is not None and unknown not in ("refuse", "create_inactive"):
        raise BadRequestError("unknown_user_policy must be 'refuse' or 'create_inactive'.")
    if row.unknown_user_policy is not None and folded.auto_provision:
        # Refused rather than stored-never-applied: a knob that does nothing
        # because of another knob's value reads as a bug, not as a policy.
        # Checked against this exact row folded over env, which is what the
        # row would do in force — a save that turns provisioning off carries
        # that decision with it, so it is valid, not an error.
        raise BadRequestError(
            "unknown_user_policy only applies when automatic provisioning "
            "is off. Turn provisioning off, or drop the unknown-user policy."
        )
    if folded.join_mode == "group" and not folded.required_groups:
        raise BadRequestError(
            "join_mode 'group' needs required_groups: a group gate with no "
            "groups refuses everyone who is not an administrator. Name at "
            "least one local group first."
        )
    groups_sent = "required_groups" in fields and fields["required_groups"] is not None
    if (groups_sent or group_fallback is not None) and folded.join_mode != "group":
        # Same "knob that does nothing" rule as unknown_user_policy above.
        raise BadRequestError(
            "required_groups and group_fallback only apply in join_mode "
            "'group'. Switch the join mode, or drop them."
        )

    row.reason = payload.reason.strip()
    row.created_by = admin.id
    session.add(row)
    await session.commit()

    await _refresh_policy_resolver(request)
    return await _oidc_policy_response(request, session)
