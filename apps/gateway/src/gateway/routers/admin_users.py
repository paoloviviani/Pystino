"""Admin: users, invitations, sign-in links, merge and erasure."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Request, Response, status
from sqlalchemy import (
    delete,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from gateway import identity_policy
from gateway.byok import (
    delete_owned_catalogue,
)
from gateway.capabilities import Capabilities, effective_capabilities
from gateway.config import (
    Settings,
)
from gateway.deployment_state import mark_bootstrap_consumed
from gateway.deps import (
    AdminUserDep,
    ControlHttpDep,
    SecretsDep,
    SessionDep,
    SettingsDep,
    capability_defaults,
)
from gateway.directory.authelia_users import (
    UsersFileError,
    UsersFileLockedError,
)
from gateway.directory.engine import add_manual_memberships, ensure_bundled_default_group
from gateway.directory.service import bundled_users_file, drop_orphaned_entry
from gateway.email_config import effective_smtp
from gateway.email_normalize import is_trusted_email
from gateway.erasure import attempt_erasure, preview_chat_erasure, queue_erasure
from gateway.errors import (
    BadRequestError,
    ServiceUnavailableError,
)
from gateway.group_import import grant_default_group
from gateway.identity_events import record_event
from gateway.identity_registry import (
    active_bundled_provider,
)
from gateway.identity_registry import (
    list_providers as list_provider_records,
)
from gateway.join_gate import provider_label
from gateway.mail import MailDeliveryError, send_mail_async
from gateway.merge import (
    MERGE_RULES,
    MergeNotFound,
    MergeRefused,
    MergeRuleKind,
    compute_merge_preview,
    disable_dropped_bundled_login,
    merge_users,
)
from gateway.models import (
    ApiKey,
    Base,
    ChatErasure,
    ChatErasureStatus,
    DirectoryEntry,
    Group,
    IdentityEventAction,
    IdentityEventActor,
    IdentityProvider,
    IdpAuthorizationCode,
    LocalCredential,
    Membership,
    MembershipSource,
    RefreshCredential,
    UsageRecord,
    User,
    UserIdentity,
)
from gateway.oidc import PENDING_USER_ISSUER, other_active_admin_exists
from gateway.pagination import Page, PageDep, count_of
from gateway.routers.admin_common import (
    ConflictError,
    LastAdminError,
    NotFoundError,
    _matches,
    _pairs,
    _published_by,
    logger,
)
from gateway.schemas import (
    BundledUserCreatedResponse,
    ChatSharedResource,
    DeletePreviewResponse,
    DeleteUserRequest,
    DeleteUserResponse,
    IdentityRef,
    InvitedUserResponse,
    InviteTextResponse,
    MergePreviewResponse,
    MergeRequest,
    MergeResponse,
    PasswordResetResponse,
    PendingErasuresResponse,
    SignInCreateRequest,
    UserAdminResponse,
    UserCreateRequest,
    UserStatusCounts,
    UserUpdateRequest,
)
from gateway.secrets import SecretBox
from gateway.self_quotas import delete_self_imposed_rules
from gateway.types import utcnow

router = APIRouter(prefix="/api/admin", tags=["administration"])

# -- users ------------------------------------------------------------------

#: The profile fields the console may write, and the only ones whose edits
#: are recorded in ``users.admin_edited_fields`` so sign-in stops re-asserting
#: them. ``issuer``/``subject`` are absent on purpose: they are the login
#: identity, and no route may re-key a person out from under their ledger.
_PROFILE_FIELDS = ("email", "display_name", "username")


async def _user_responses(
    session: SessionDep,
    users: Sequence[User],
    *,
    membership_in: uuid.UUID | None = None,
    chat_enabled: bool,
) -> list[UserAdminResponse]:
    """Decorate user rows with the counts and names the console shows.

    Both lookups are restricted to the users being rendered. Reading every key
    and every group to render fifty rows is the sort of thing that is invisible
    until an organisation is large, which is the case pagination exists for.
    """
    ids = [user.id for user in users]
    key_counts: dict[uuid.UUID, int] = _pairs(
        (
            await session.execute(
                select(ApiKey.user_id, func.count(ApiKey.id))
                .where(ApiKey.revoked_at.is_(None), ApiKey.user_id.in_(ids))
                .group_by(ApiKey.user_id)
            )
        ).all()
    )
    billing_ids = [user.default_billing_group_id for user in users if user.default_billing_group_id]
    group_names: dict[uuid.UUID, str] = _pairs(
        (await session.execute(select(Group.id, Group.name).where(Group.id.in_(billing_ids)))).all()
    )
    # One lookup for the whole page. "Can this person sign in without the IdP"
    # is asked on every row render, and a query per row is exactly the shape
    # test_query_counts.py exists to prevent.
    with_password: set[uuid.UUID] = {
        user_id
        for (user_id,) in (
            await session.execute(
                select(LocalCredential.user_id).where(LocalCredential.user_id.in_(ids))
            )
        ).all()
    }

    # One lookup for the page, same reason as the password set above: a query
    # per row is the shape test_query_counts.py exists to prevent.
    # Who granted the membership being listed, when it is a group being listed.
    # One query for the page, like the two above.
    granted_here: set[uuid.UUID] = set()
    if membership_in is not None:
        granted_here = {
            user_id
            for (user_id,) in (
                await session.execute(
                    select(Membership.user_id).where(
                        Membership.group_id == membership_in,
                        Membership.user_id.in_(ids),
                        Membership.source == MembershipSource.MANUAL,
                    )
                )
            ).all()
        }

    linked: dict[uuid.UUID, list[str]] = {}
    for user_id, issuer in (
        await session.execute(
            select(UserIdentity.user_id, UserIdentity.issuer)
            .where(UserIdentity.user_id.in_(ids))
            .order_by(UserIdentity.issuer)
        )
    ).all():
        linked.setdefault(user_id, []).append(issuer)

    # One lookup for the page, like the rest: the login each of these people
    # answers through at the *enabled* bundled provider (ADR 0093 §8), stated
    # outright because a pending user's issuer and linked identities cannot
    # answer it. The partial unique index on (provider_id, user_id) keeps the
    # map single-valued; a deployment whose provider is external gets no
    # entries and an all-None column.
    bundled_logins: dict[uuid.UUID, str] = {}
    bundled_provider = await active_bundled_provider(session)
    if bundled_provider is not None and ids:
        for user_id, external_id in (
            await session.execute(
                select(DirectoryEntry.user_id, DirectoryEntry.external_id).where(
                    DirectoryEntry.provider_id == bundled_provider.id,
                    DirectoryEntry.user_id.in_(ids),
                )
            )
        ).all():
            # Unreachable in practice — the filter is `user_id.in_(ids)` —
            # but the column is nullable, and the map's key is not.
            if user_id is not None:
                bundled_logins[user_id] = external_id

    # ADR 0096 (amended): effective capabilities, from the memberships already loaded
    # — one pure pass over the rows the listing loaded, no query.
    capabilities_by_id: dict[uuid.UUID, Capabilities] = {
        user.id: effective_capabilities(user) for user in users
    }
    # Code agents and local connectors are chat concepts: without a chat
    # (`GATEWAY_CHAT__ENABLED` false) they are reported as null, as `/v1/me`
    # and the console already do (`reported_flags`).

    return [
        UserAdminResponse(
            id=user.id,
            email=user.email,
            display_name=user.display_name,
            username=user.username,
            issuer=user.issuer,
            subject=user.subject,
            is_active=user.is_active,
            is_admin=user.is_admin,
            has_password=user.id in with_password,
            linked_identities=linked.get(user.id, []),
            bundled_login=bundled_logins.get(user.id),
            membership_source=(
                None if membership_in is None else ("manual" if user.id in granted_here else "oidc")
            ),
            groups=sorted(m.group.name for m in user.memberships),
            # The Users page's "Chat only" badge reads these: null means the
            # listing did not ask (the group-members route), never "chat only".
            code_agents_allowed=(
                capabilities_by_id[user.id].code_agents
                if chat_enabled and membership_in is None and user.id in capabilities_by_id
                else None
            ),
            api_keys_allowed=(
                capabilities_by_id[user.id].api_keys
                if membership_in is None and user.id in capabilities_by_id
                else None
            ),
            local_connectors_allowed=(
                capabilities_by_id[user.id].local_connectors
                if chat_enabled and membership_in is None and user.id in capabilities_by_id
                else None
            ),
            byok_allowed=(
                capabilities_by_id[user.id].byok
                if membership_in is None and user.id in capabilities_by_id
                else None
            ),
            console_allowed=(
                capabilities_by_id[user.id].console
                if membership_in is None and user.id in capabilities_by_id
                else None
            ),
            default_billing_group=(
                group_names.get(user.default_billing_group_id)
                if user.default_billing_group_id
                else None
            ),
            active_key_count=int(key_counts.get(user.id, 0)),
            last_login_at=user.last_login_at,
            deactivated_by=user.deactivated_by,
            invited_at=user.invited_at,
        )
        for user in users
    ]


async def _bundled_provider(session: AsyncSession) -> IdentityProvider:
    """The one enabled row, refusing anything but the bundled Authelia.

    There is no id to take here the way `directory.py`'s routes take one: an
    operator on any other kind gets a clear refusal rather than a 404 that
    reads like a typo'd id.
    """
    row = await active_bundled_provider(session)
    if row is None:
        raise BadRequestError("This deployment's identity provider is not the bundled Authelia.")
    return row


@router.post("/users", status_code=status.HTTP_201_CREATED)
async def create_user(
    payload: UserCreateRequest,
    admin: AdminUserDep,
    session: SessionDep,
    request: Request,
    secrets: SecretsDep,
    settings: SettingsDep,
) -> BundledUserCreatedResponse | InvitedUserResponse:
    """Add a person, through the deployment's account backend (ADR 0095).

    The bundled Authelia creates the login itself (plus a one-time
    password); every other provider invites by email, and the invitee's
    first sign-in claims the pending row by verified email. The backend is
    chosen from the provider's capabilities, never the kind name, so a
    future kind that creates logins through the IdP's admin API slots in
    without rewriting this route. No ``response_model``: the two backends
    answer different shapes, documented on their schemas.
    """
    bundled = await active_bundled_provider(session)
    if bundled is not None and _account_backend(bundled.kind) == "authelia":
        return await _create_bundled_user(
            payload, bundled, admin, session, request, secrets, settings
        )
    return await _invite_user(payload, admin, session, request, secrets, settings)


def _account_backend(kind: str) -> str:
    """Which user-creation backend serves this provider kind (ADR 0095).

    ``authelia`` creates the login itself; ``pending`` invites by email for
    a later claim. A future kind that creates logins through the IdP's
    admin API (Zitadel, Layer 2) adds a third backend here.
    """
    if identity_policy.capabilities(kind).creates_logins:
        return "authelia"
    return "pending"


async def _create_bundled_user(
    payload: UserCreateRequest,
    provider: IdentityProvider,
    admin: AdminUserDep,
    session: SessionDep,
    request: Request,
    secrets: SecretsDep,
    settings: SettingsDep,
) -> BundledUserCreatedResponse:
    """Add a person to the bundled directory (ADR 0093 §8.1/§8.2).

    In order: the Authelia entry (so its own validation and "already exists"
    refusal run before anything gateway-side is written), a **pending**
    gateway user (§3.1 — the real ``(issuer, subject)`` arrives at their
    first sign-in, via `bind_bundled_login`), the requested console groups as
    manual memberships, and a `directory_entries` row bound to that user
    *in advance* — the reverse of every other directory kind, where a row
    exists unbound until a login claims it. If any gateway-side step fails,
    the Authelia entry is removed again: a login with no account behind it
    is worse than the create simply having failed outright.
    """
    if not payload.login:
        raise BadRequestError("login is required to create a bundled user.")
    if not payload.email:
        raise BadRequestError("email is required to create a bundled user.")
    users_file = bundled_users_file(provider, secrets)

    try:
        _authelia_user, password = users_file.create(
            payload.login, payload.email, payload.display_name or ""
        )
    except UsersFileLockedError as exc:
        raise ServiceUnavailableError(str(exc)) from exc
    except UsersFileError as exc:
        raise BadRequestError(str(exc), code="authelia_users") from exc

    try:
        normalized_email, _ = is_trusted_email(payload.email)
        user = User(
            issuer=PENDING_USER_ISSUER,
            subject=str(uuid.uuid4()),
            email=payload.email,
            email_normalized=normalized_email,
            display_name=payload.display_name or None,
            username=payload.login,
            # The administrator just set it; it must not revert at this
            # person's first login the way an ordinary directory claim would
            # (§3.1's own reasoning for the column, applied at creation
            # rather than at a later PATCH).
            admin_edited_fields=["email"],
        )
        session.add(user)
        await session.flush()
        # `add_manual_memberships` reads `user.memberships` synchronously; a
        # brand-new row has never loaded that relationship, and touching it
        # unloaded here would be an implicit lazy load outside the greenlet
        # context asyncpg/aiosqlite need for one — MissingGreenlet, not a
        # wrong answer, but a crash on every create.
        await session.refresh(user, attribute_names=["memberships"])

        await add_manual_memberships(
            session, user, payload.groups, defaults=capability_defaults(request)
        )
        # An operator who picked no groups still gets a person who can bill
        # something (ADR 0093 to-do item 1) — the same `users` group a
        # bundled sign-in's own token used to carry before the redesign made
        # groups console-authoritative.
        await ensure_bundled_default_group(
            session,
            user,
            settings.oidc.default_group,
            defaults=capability_defaults(request),
        )

        await drop_orphaned_entry(session, provider.id, payload.login)
        session.add(
            DirectoryEntry(
                provider_id=provider.id,
                external_id=payload.login,
                username=payload.login,
                email=payload.email,
                user_id=user.id,
            )
        )
        await record_event(
            session,
            actor_type=IdentityEventActor.USER,
            actor_user_id=admin.id,
            actor_label=admin.email or "",
            action=IdentityEventAction.USER_CREATE,
            target_user_id=user.id,
            target_label=payload.email,
        )
        await record_event(
            session,
            actor_type=IdentityEventActor.USER,
            actor_user_id=admin.id,
            actor_label=admin.email or "",
            action=IdentityEventAction.LOGIN_CREATE,
            target_user_id=user.id,
            target_label=payload.login,
        )
        await session.commit()
    except IntegrityError as exc:
        # A directory_entries row already bound to this login (a second
        # admin racing the same name — the file's own "already exists" check
        # ran first and passed, so this is the gateway-side race that ran
        # after it) — same compensation, a clearer refusal than the bare
        # constraint message.
        await session.rollback()
        with contextlib.suppress(UsersFileError):
            users_file.delete(payload.login)
        raise ConflictError(f"{payload.login!r} already exists.") from exc
    except Exception:
        await session.rollback()
        # The file is in whatever state it was in before this route ran;
        # the gateway-side failure is the error worth raising, not a
        # cleanup that could not undo a create that never happened.
        with contextlib.suppress(UsersFileError):
            users_file.delete(payload.login)
        raise

    await session.refresh(user, attribute_names=["memberships"])
    response = (await _user_responses(session, [user], chat_enabled=settings.chat.enabled))[0]
    return BundledUserCreatedResponse(**response.model_dump(), password=password)


async def _invite_user(
    payload: UserCreateRequest,
    admin: AdminUserDep,
    session: SessionDep,
    request: Request,
    secrets: SecretsDep,
    settings: SettingsDep,
) -> InvitedUserResponse:
    """Invite a person for a provider that creates no logins (ADR 0095 §2).

    A pending user with no login and no `directory_entries` row: the
    invitee's first sign-in claims it by verified email
    (`claim_pending_by_email`), keeping the pre-assigned groups. An
    invitation older than 14 days behaves as no invitation; re-issuing (the
    invite-text endpoint) re-stamps it.
    """
    if payload.login:
        raise BadRequestError(
            "login is managed by the identity provider on this deployment: "
            "invite by email, without a login."
        )
    if not payload.email:
        raise BadRequestError("email is required to invite someone.")
    normalized_email, trusted = is_trusted_email(payload.email)
    if not trusted:
        raise BadRequestError(f"{payload.email!r} is not a trusted address.")
    duplicate = (
        (await session.execute(select(User).where(User.email_normalized == normalized_email)))
        .scalars()
        .all()
    )
    if duplicate:
        holder = duplicate[0]
        if holder.issuer == PENDING_USER_ISSUER:
            status = "pending"
        elif not holder.is_active:
            status = "disabled"
        else:
            status = "active"
        raise ConflictError(f"{payload.email} already has an account ({status}).")

    # Refused before anything is written: a misconfigured-mail invite must
    # leave nothing behind for its retry to 409 against.
    smtp_settings = None
    if payload.send_email:
        smtp = await effective_smtp(session, settings, secrets)
        if not smtp.usable:
            raise BadRequestError(
                "Email is not configured: set the SMTP host and a From address first."
            )
        smtp_settings = smtp.to_smtp_settings()

    user = User(
        issuer=PENDING_USER_ISSUER,
        subject=str(uuid.uuid4()),
        email=payload.email,
        email_normalized=normalized_email,
        display_name=payload.display_name or None,
        # The administrator just set it; it must not revert at this person's
        # first login the way an ordinary directory claim would.
        admin_edited_fields=["email"],
        is_active=True,
        invited_at=utcnow(),
        invited_by=admin.id,
    )
    session.add(user)
    await session.flush()
    # Same MissingGreenlet reason as the bundled path above: a brand-new row
    # has never loaded `memberships`.
    await session.refresh(user, attribute_names=["memberships"])

    await add_manual_memberships(
        session, user, payload.groups, defaults=capability_defaults(request)
    )
    await grant_default_group(
        session, user, settings.oidc.default_group, defaults=capability_defaults(request)
    )
    await record_event(
        session,
        actor_type=IdentityEventActor.USER,
        actor_user_id=admin.id,
        actor_label=admin.email or "",
        action=IdentityEventAction.USER_INVITE,
        target_user_id=user.id,
        target_label=payload.email,
        detail={"groups": sorted(payload.groups)},
    )
    await session.commit()

    sign_in_url = _invite_sign_in_url(settings)
    deployment = _invite_deployment(settings)
    idp = await _invite_provider_label(session, settings, secrets)
    invite_text = (
        f"You've been given access to {deployment}. Sign in at {sign_in_url} "
        f"with your {idp} account {payload.email}."
    )
    email_sent = False
    email_error = None
    if smtp_settings is not None:
        try:
            await send_mail_async(
                smtp_settings,
                payload.email,
                f"You've been given access to {deployment}",
                invite_text,
            )
            email_sent = True
        except MailDeliveryError as exc:
            # The invitation stands — 201, not 500 — and the console falls
            # back to Copy invite text. The send was best-effort delivery of
            # a paragraph the administrator can paste instead.
            logger.warning("invite email to %s failed: %s", payload.email, exc)
            email_error = str(exc) or "delivery failed"

    await session.refresh(user, attribute_names=["memberships"])
    response = (await _user_responses(session, [user], chat_enabled=settings.chat.enabled))[0]
    return InvitedUserResponse(
        user=response,
        sign_in_url=sign_in_url,
        invite_text=invite_text,
        email_sent=email_sent,
        email_error=email_error,
    )


def _invite_sign_in_url(settings: Settings) -> str:
    """Where an invitee signs in: the chat when one is deployed, else the console.

    The gateway knows the chat by its erasure URL, and its own public origin
    by the OIDC redirect URI — Cerea serves the chat at `/chat` on that same
    origin, the console at `/console`. No redirect URI, no origin: a bare
    path, which is still the right door on this host.
    """
    path = "/chat" if settings.chat.erasure_url else "/console"
    redirect = (settings.oidc.redirect_uri or "").strip()
    if redirect:
        parts = urlsplit(redirect)
        if parts.scheme and parts.hostname:
            origin = f"{parts.scheme}://{parts.hostname}"
            if parts.port:
                origin += f":{parts.port}"
            return origin + path
    return path


def _invite_deployment(settings: Settings) -> str:
    """The deployment name the invite text grants access to: the public host."""
    redirect = (settings.oidc.redirect_uri or "").strip()
    if redirect:
        host = urlsplit(redirect).hostname or ""
        if host:
            return host
    return "this deployment"


async def _invite_provider_label(
    session: SessionDep, settings: SettingsDep, secrets: SecretsDep
) -> str:
    """The `<IdP display name>` the invite text names: the enabled external
    provider, else the environment's, else the honest generic."""
    for record in await list_provider_records(session, settings, secrets, enabled_only=True):
        if record.kind != "authelia":
            return provider_label(record.kind)
    if settings.oidc.enabled and settings.oidc.kind != "authelia":
        return provider_label(settings.oidc.kind)
    return provider_label(None)


@router.post("/users/{user_id}/invite-text", response_model=InviteTextResponse)
async def invite_text(
    user_id: uuid.UUID,
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    secrets: SecretsDep,
) -> InviteTextResponse:
    """Regenerate an invitation's text, for the console's Copy button.

    Re-issuing re-stamps ``invited_at``: copying the text to resend it *is*
    re-inviting, and an expired invitation becomes claimable again. Only
    invitations qualify — a bundled pending account (no ``invited_at``) must
    never be stamped into one, or it would pass the invite-claim check.
    """
    user = await session.get(User, user_id)
    if user is None or user.issuer != PENDING_USER_ISSUER or user.invited_at is None:
        raise NotFoundError("No pending invitation with that id.")
    user.invited_at = utcnow()
    await session.commit()
    sign_in_url = _invite_sign_in_url(settings)
    return InviteTextResponse(
        sign_in_url=sign_in_url,
        invite_text=(
            f"You've been given access to {_invite_deployment(settings)}. Sign in at "
            f"{sign_in_url} with your "
            f"{await _invite_provider_label(session, settings, secrets)} account "
            f"{user.email or ''}."
        ),
    )


@router.post(
    "/users/{user_id}/sign-in",
    response_model=BundledUserCreatedResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_sign_in(
    user_id: uuid.UUID,
    payload: SignInCreateRequest,
    admin: AdminUserDep,
    session: SessionDep,
    request: Request,
    secrets: SecretsDep,
    settings: SettingsDep,
) -> BundledUserCreatedResponse:
    """A bundled login for an existing gateway user who has none (§8.1):
    the after-a-switch and after-break-glass case, where the person already
    has a chat history and memberships under this gateway id, just no way to
    reach it while the bundled Authelia is what's configured.
    """
    user = (
        await session.execute(
            select(User)
            .where(User.id == user_id)
            .options(selectinload(User.memberships).selectinload(Membership.group))
        )
    ).scalar_one_or_none()
    if user is None:
        raise NotFoundError(f"No user with id {user_id}.")

    provider = await _bundled_provider(session)
    # Refused before anything is written anywhere: every Add-user user is
    # created with a directory entry already bound to them (§8.2 step 4) —
    # their pending state made the console offer this action when it should
    # have offered Reset password, and accepting it here would mint a second
    # login and a second bound entry (one person, two working passwords, and
    # a `scalar_one_or_none` on their next disable or reset that now finds
    # two rows). The partial unique index is the backstop; this is the
    # readable refusal.
    existing = (
        await session.execute(
            select(DirectoryEntry).where(
                DirectoryEntry.provider_id == provider.id, DirectoryEntry.user_id == user.id
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError(
            f"They already sign in as '{existing.external_id}'. Use Reset password."
        )
    users_file = bundled_users_file(provider, secrets)

    email = user.email or ""
    try:
        _authelia_user, password = users_file.create(payload.login, email, user.display_name or "")
    except UsersFileLockedError as exc:
        raise ServiceUnavailableError(str(exc)) from exc
    except UsersFileError as exc:
        raise BadRequestError(str(exc), code="authelia_users") from exc

    try:
        await drop_orphaned_entry(session, provider.id, payload.login)
        session.add(
            DirectoryEntry(
                provider_id=provider.id,
                external_id=payload.login,
                username=payload.login,
                email=email,
                user_id=user.id,
            )
        )
        # This person may already have memberships from before a switch to
        # the bundled Authelia — or may be a break-glass pending user with
        # none at all; either way, this is one of the to-do's named call
        # sites, so the same gap-filler runs here too.
        await ensure_bundled_default_group(
            session,
            user,
            settings.oidc.default_group,
            defaults=capability_defaults(request),
        )
        await record_event(
            session,
            actor_type=IdentityEventActor.USER,
            actor_user_id=admin.id,
            actor_label=admin.email or "",
            action=IdentityEventAction.LOGIN_CREATE,
            target_user_id=user.id,
            target_label=payload.login,
        )
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        with contextlib.suppress(UsersFileError):
            users_file.delete(payload.login)
        raise ConflictError(f"{payload.login!r} already exists.") from exc
    except Exception:
        await session.rollback()
        with contextlib.suppress(UsersFileError):
            users_file.delete(payload.login)
        raise

    response = (await _user_responses(session, [user], chat_enabled=settings.chat.enabled))[0]
    return BundledUserCreatedResponse(**response.model_dump(), password=password)


@router.post("/users/{user_id}/reset-password", response_model=PasswordResetResponse)
async def reset_password(
    user_id: uuid.UUID,
    admin: AdminUserDep,
    session: SessionDep,
    secrets: SecretsDep,
) -> PasswordResetResponse:
    """Mint a fresh one-time password for the user's bundled login (§8.1).

    Works with or without SMTP configured, by decision (§8.4): the
    admin-issued reset is the only reset this deployment has without it, and
    stays available with it, since a lost password is not always a person
    who still has their mailbox.
    """
    user = (await session.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None:
        raise NotFoundError(f"No user with id {user_id}.")

    provider = await _bundled_provider(session)
    entry = (
        await session.execute(
            select(DirectoryEntry).where(
                DirectoryEntry.provider_id == provider.id, DirectoryEntry.user_id == user.id
            )
        )
    ).scalar_one_or_none()
    if entry is None:
        raise NotFoundError("This user has no bundled login to reset.")

    users_file = bundled_users_file(provider, secrets)
    try:
        password = users_file.reset_password(entry.external_id)
    except UsersFileLockedError as exc:
        raise ServiceUnavailableError(str(exc)) from exc
    except UsersFileError as exc:
        raise BadRequestError(str(exc), code="authelia_users") from exc

    await record_event(
        session,
        actor_type=IdentityEventActor.USER,
        actor_user_id=admin.id,
        actor_label=admin.email or "",
        action=IdentityEventAction.PASSWORD_RESET,
        target_user_id=user.id,
        target_label=user.email or "",
    )
    await session.commit()
    return PasswordResetResponse(password=password)


@router.get("/users", response_model=Page[UserAdminResponse])
async def list_users(
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    page: PageDep,
    q: str = "",
    is_active: bool | None = None,
    status: str | None = None,
) -> Page[UserAdminResponse]:
    """Accounts, by email.

    ``q`` matches email, display name or the identity provider's subject. The
    subject is in there because that is all there is to search on for an
    account whose IdP does not release an email claim. ``status`` is one of
    ``awaiting_approval`` (inactive, held by the join queue), ``invited``
    (never signed in), ``active`` or ``disabled`` — the console's filter
    chips, which a bare ``is_active`` cannot express.
    """
    if status is not None and status not in (
        "awaiting_approval",
        "invited",
        "active",
        "disabled",
    ):
        raise BadRequestError("status must be one of awaiting_approval, invited, active, disabled.")
    stmt = (
        select(User)
        .options(selectinload(User.memberships).selectinload(Membership.group))
        .order_by(User.email)
    )
    if needle := q.strip():
        # `username` is in here because it is the name an administrator
        # created the account under, and searching for it was the reported
        # failure: an account made as `chat@local` in the identity provider was findable
        # only as `chat@example.org`, its email (ADR 0062 follow-up).
        stmt = stmt.where(
            _matches(needle, User.email, User.display_name, User.username, User.subject)
        )
    if is_active is not None:
        stmt = stmt.where(User.is_active.is_(is_active))
    if status == "awaiting_approval":
        stmt = stmt.where(User.is_active.is_(False), User.deactivated_by == "approval")
    elif status == "invited":
        stmt = stmt.where(User.issuer == PENDING_USER_ISSUER)
    elif status == "active":
        stmt = stmt.where(User.is_active.is_(True), User.issuer != PENDING_USER_ISSUER)
    elif status == "disabled":
        stmt = stmt.where(
            User.is_active.is_(False),
            or_(User.deactivated_by.is_(None), User.deactivated_by != "approval"),
        )

    total = await count_of(session, stmt)
    users = (await session.execute(page.apply(stmt))).scalars().all()
    return page.page(
        await _user_responses(session, users, chat_enabled=settings.chat.enabled), total
    )


@router.get("/users/status-counts", response_model=UserStatusCounts)
async def user_status_counts(admin: AdminUserDep, session: SessionDep) -> UserStatusCounts:
    """The Users page's filter-chip counts, in one round trip."""
    awaiting = await session.scalar(
        select(func.count())
        .select_from(User)
        .where(User.is_active.is_(False), User.deactivated_by == "approval")
    )
    invited = await session.scalar(
        select(func.count()).select_from(User).where(User.issuer == PENDING_USER_ISSUER)
    )
    active = await session.scalar(
        select(func.count())
        .select_from(User)
        .where(User.is_active.is_(True), User.issuer != PENDING_USER_ISSUER)
    )
    disabled = await session.scalar(
        select(func.count())
        .select_from(User)
        .where(
            User.is_active.is_(False),
            or_(User.deactivated_by.is_(None), User.deactivated_by != "approval"),
        )
    )
    return UserStatusCounts(
        awaiting_approval=awaiting or 0,
        invited=invited or 0,
        active=active or 0,
        disabled=disabled or 0,
    )


async def _bundled_entry_for(
    session: AsyncSession, user: User
) -> tuple[IdentityProvider, DirectoryEntry] | None:
    """This user's entry under the *currently enabled* bundled provider, and
    that provider itself — never a stale entry left over from a provider row
    an IdP switch disabled (ADR 0093 §2 keeps every old row, never deletes
    it). Returned together, rather than making a caller re-fetch the
    provider it just implied, so there is no second query that could in
    principle answer differently and nothing to `assert` about it staying
    the same between the two.
    """
    provider = await active_bundled_provider(session)
    if provider is None:
        return None
    entry = (
        await session.execute(
            select(DirectoryEntry).where(
                DirectoryEntry.provider_id == provider.id, DirectoryEntry.user_id == user.id
            )
        )
    ).scalar_one_or_none()
    return (provider, entry) if entry is not None else None


async def _remove_bundled_login(
    session: AsyncSession,
    bundled: tuple[IdentityProvider, DirectoryEntry] | None,
    secrets: SecretBox,
) -> None:
    """Takes a deleted user's login out of Authelia's file, after the commit:
    a file that cannot be written never undoes a delete that has happened.
    The directory entry goes only once the login is out, so that the name can
    be used again; while the login is still there, the entry shows it."""
    if bundled is None:
        return
    provider, entry = bundled
    login = entry.external_id
    users_file = bundled_users_file(provider, secrets)
    try:
        users_file.delete(login)
    except (UsersFileError, OSError) as exc:
        if "last user" in str(exc):
            with contextlib.suppress(UsersFileError, OSError):
                users_file.update(login, disabled=True)
        else:
            logger.warning("could not remove bundled login %r on delete: %s", login, exc)
        return
    await session.execute(delete(DirectoryEntry).where(DirectoryEntry.id == entry.id))
    await session.commit()


async def _revoke_sessions_and_credentials(session: AsyncSession, admin: User, user: User) -> None:
    """ADR 0093 §9.1's gateway-side half of a disable: ends every session and
    credential this person already holds, not just requests from here on.

    Personal API keys (`minted_by IS NULL`) are the one thing kept: they are
    refused while the user is inactive (the existing check in `deps.py`),
    and re-enabling brings them back, which nothing minted here ever does —
    a session, an authorization code and a minted key are all short-lived by
    design, so there is no "bring it back" for any of them to mean.
    """
    user.sessions_valid_after = utcnow()
    await session.execute(delete(RefreshCredential).where(RefreshCredential.user_id == user.id))
    await session.execute(
        delete(IdpAuthorizationCode).where(IdpAuthorizationCode.user_id == user.id)
    )
    await session.execute(
        delete(ApiKey).where(ApiKey.user_id == user.id, ApiKey.minted_by.is_not(None))
    )
    await record_event(
        session,
        actor_type=IdentityEventActor.USER,
        actor_user_id=admin.id,
        actor_label=admin.email or "",
        action=IdentityEventAction.SESSIONS_REVOKE,
        target_user_id=user.id,
        target_label=user.email or "",
    )


async def _sync_bundled_login(
    session: AsyncSession, admin: User, secrets: SecretBox, user: User, *, disabled: bool
) -> str | None:
    """Sets Authelia's own `disabled` flag to match, auditing either
    outcome. Returns the failure reason, or `None` on success or on nothing
    bundled to sync (not itself a failure).

    Deliberately idempotent and side-effect-free when there is nothing to
    change: called on *every* PATCH that names `is_active`, whether or not
    the value actually changed this time, so a PATCH resending the same
    state is how a previous Authelia-side failure gets retried — the
    console's "run the action again" is this exact call, not a special
    retry path.
    """
    found = await _bundled_entry_for(session, user)
    if found is None:
        return None
    provider, entry = found
    users_file = bundled_users_file(provider, secrets)
    action = IdentityEventAction.LOGIN_DISABLE if disabled else IdentityEventAction.LOGIN_ENABLE
    try:
        users_file.update(entry.external_id, disabled=disabled)
    except UsersFileError as exc:
        # The gateway-side state (is_active, sessions_valid_after, the
        # deletes on a disable) already stands, committed or about to be by
        # this same request: `is_active` alone still refuses the person at
        # their next `/v1` call even if Authelia's own flag never gets set.
        # A login file the gateway cannot currently reach must not undo a
        # decision that has already happened — it only means Authelia's
        # side of it is out of sync until a retry (or the next PATCH)
        # reaches the file again.
        logger.warning(
            "could not set Authelia disabled=%s for %s: %s", disabled, entry.external_id, exc
        )
        await record_event(
            session,
            actor_type=IdentityEventActor.USER,
            actor_user_id=admin.id,
            actor_label=admin.email or "",
            action=action,
            target_user_id=user.id,
            target_label=entry.external_id,
            detail={"result": "failed"},
        )
        return str(exc)
    await record_event(
        session,
        actor_type=IdentityEventActor.USER,
        actor_user_id=admin.id,
        actor_label=admin.email or "",
        action=action,
        target_user_id=user.id,
        target_label=entry.external_id,
    )
    return None


@router.patch("/users/{user_id}", response_model=UserAdminResponse)
async def update_user(
    user_id: uuid.UUID,
    payload: UserUpdateRequest,
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    secrets: SecretsDep,
) -> UserAdminResponse:
    """Deactivate a user, make one an administrator, or edit their profile.

    **The console is authoritative for admin, for every account** (ADR 0069):
    the flag is written here and nothing strips it at the next login, because
    provisioning no longer derives it from any claim or group. The machinery
    this replaces — granting a manual membership of an admin group so a login
    would not undo the flag — existed only because login used to *own* the
    flag; with the directory out of the authorisation business the workaround
    has nothing left to work around, and a group named "administrators" stops
    being the thing that decides anything.

    **The console becomes authoritative for any profile field it writes.**
    ``email``, ``display_name`` and ``username`` used to be refresh-only: a
    login re-asserted whatever the token carried, so a correction an
    administrator made here reverted at that person's next sign-in. Each edit
    is now recorded in ``users.admin_edited_fields``, and provisioning skips a
    listed field — the directory keeps syncing everything the console has not
    touched, which is the same split ADR 0057 drew for memberships. Clearing a
    field records the edit too: "no display name" is a decision, and the
    directory disagreeing would undo it. For a *local* account none of this
    matters (the local door touches no profile field), but a local account a
    directory later adopts (ADR 0056) keeps its administrator's values for
    exactly this reason.

    A directory's revocation of *authentication* still lands — a disabled
    account is refused on every path — but its group claims never touch roles.
    """
    user = (
        await session.execute(
            select(User)
            .where(User.id == user_id)
            .options(selectinload(User.memberships).selectinload(Membership.group))
        )
    ).scalar_one_or_none()
    if user is None:
        raise NotFoundError(f"No user with id {user_id}.")

    fields = payload.model_dump(exclude_unset=True)
    # ADR 0093 §5.4: an invite is not a grant. A pending user (§3.1) has never
    # signed in, so nothing has verified they are who the console typed in —
    # the only way to become admin ahead of that is break-glass, which is a
    # host-side recovery, not this route.
    if fields.get("is_admin") and user.issuer == PENDING_USER_ISSUER:
        raise BadRequestError(
            "This account has not signed in yet. Grant admin after their first sign-in."
        )
    was_admin, was_active = user.is_admin, user.is_active
    currently_active_admin = was_admin and was_active and user.issuer != PENDING_USER_ISSUER
    loses_admin_or_active = fields.get("is_admin") is False or fields.get("is_active") is False
    # The guard (ADR 0093 §5.5), self included: it is checked before anything
    # is written, so a refused PATCH changes nothing at all, not "everything
    # except the one field that would have locked everyone out".
    if (
        currently_active_admin
        and loses_admin_or_active
        and not await other_active_admin_exists(session, excluding=user.id)
    ):
        await record_event(
            session,
            actor_type=IdentityEventActor.USER,
            actor_user_id=admin.id,
            actor_label=admin.email or "",
            action=IdentityEventAction.ADMIN_REFUSED_LAST,
            target_user_id=user.id,
            target_label=user.email or "",
            reason="would leave no active administrator",
        )
        await session.commit()
        raise LastAdminError(
            "This would leave no active administrator. Make another account an administrator first."
        )

    for field, value in fields.items():
        setattr(user, field, value)
    # Provenance (ADR 0088): what the console sets is the console's, so a
    # provider deciding admin by claim can never undo it — and a console
    # reactivation clears a directory deactivation.
    if "is_admin" in fields:
        user.admin_source = "manual"
    if "is_active" in fields:
        user.deactivated_by = None if fields["is_active"] else "manual"
    # A new list every time: SQLAlchemy does not see in-place mutation of a
    # JSON attribute, and an append the unit-of-work never flushes would make
    # the override exist only until the request ended — the edit would revert
    # at the next login exactly as if the column were not there.
    if edited := [field for field in _PROFILE_FIELDS if field in fields]:
        user.admin_edited_fields = list(dict.fromkeys([*(user.admin_edited_fields or []), *edited]))

    # The audit trail (ADR 0093 §3.1): recorded from what actually changed,
    # not from the request shape, so a PATCH that sets `is_admin` to the value
    # it already held writes nothing.
    if "is_admin" in fields and fields["is_admin"] != was_admin:
        admin_action = (
            IdentityEventAction.ADMIN_GRANT
            if fields["is_admin"]
            else IdentityEventAction.ADMIN_REVOKE
        )
        await record_event(
            session,
            actor_type=IdentityEventActor.USER,
            actor_user_id=admin.id,
            actor_label=admin.email or "",
            action=admin_action,
            target_user_id=user.id,
            target_label=user.email or "",
        )
        if fields["is_admin"]:
            await mark_bootstrap_consumed(session)
    authelia_sync_error: str | None = None
    if "is_active" in fields:
        target_active = fields["is_active"]
        if target_active != was_active:
            active_action = (
                IdentityEventAction.USER_ENABLE
                if target_active
                else IdentityEventAction.USER_DISABLE
            )
            await record_event(
                session,
                actor_type=IdentityEventActor.USER,
                actor_user_id=admin.id,
                actor_label=admin.email or "",
                action=active_action,
                target_user_id=user.id,
                target_label=user.email or "",
            )
            if not target_active:
                await _revoke_sessions_and_credentials(session, admin, user)
        # Attempted every time `is_active` is named, changed or not: this is
        # what makes a previous Authelia-side failure retryable by sending
        # the same PATCH again, with no other field having to change first.
        authelia_sync_error = await _sync_bundled_login(
            session, admin, secrets, user, disabled=not target_active
        )
    await session.commit()

    # Not by re-reading the listing and picking a row out of it: the listing is
    # a page now, and the user just edited may not be on the page.
    response = (await _user_responses(session, [user], chat_enabled=settings.chat.enabled))[0]
    if authelia_sync_error is not None:
        verb = "disabled" if fields["is_active"] is False else "enabled"
        response = response.model_copy(
            update={
                "authelia_sync": "failed",
                "authelia_sync_message": (
                    f"The account is {verb} here, but its Authelia login could not be "
                    f"updated: {authelia_sync_error}. Retry, or run the action again."
                ),
            }
        )
    return response


def _confirm_matches(user: User, confirm: str) -> bool:
    """§7.1: "confirm must equal the source's email, or its id when it has
    none." Compared exactly, not casefolded -- an operator copies this from
    the preview they are looking at, so there is no directory-address
    normalisation question here the way there is for an automatic match."""
    expected = user.email or str(user.id)
    return confirm == expected


@router.get("/users/{user_id}/merge-preview", response_model=MergePreviewResponse)
async def merge_preview(
    user_id: uuid.UUID, into: uuid.UUID, admin: AdminUserDep, session: SessionDep
) -> MergePreviewResponse:
    try:
        preview = await compute_merge_preview(
            session, source_id=user_id, target_id=into, actor_id=admin.id
        )
    except MergeNotFound as exc:
        raise NotFoundError(str(exc)) from exc
    except MergeRefused as exc:
        raise BadRequestError(str(exc)) from exc
    return MergePreviewResponse(
        source_id=preview.source_id,
        target_id=preview.target_id,
        counts=preview.counts,
        identities_moving=[
            IdentityRef(issuer=i.issuer, subject=i.subject) for i in preview.identities_moving
        ],
        identities_dropped=[
            IdentityRef(issuer=i.issuer, subject=i.subject) for i in preview.identities_dropped
        ],
        resulting_is_admin=preview.resulting_is_admin,
        bundled_logins_disabled=preview.bundled_logins_disabled,
        duplicate_rules_dropped=preview.duplicate_rules_dropped,
        chat_note=preview.chat_note,
    )


@router.post("/users/{user_id}/merge", response_model=MergeResponse)
async def merge_user(
    user_id: uuid.UUID,
    body: MergeRequest,
    admin: AdminUserDep,
    session: SessionDep,
    secrets: SecretsDep,
) -> MergeResponse:
    """Irreversible (ADR 0093 §7.1): moves every table `gateway.merge`
    knows about onto `body.into`, deletes `user_id`, and stamps the target's
    `merged_at`/`sessions_valid_after` so both people's console sessions end
    cleanly. The typed confirmation is checked against the source *before*
    the transaction starts, on the same row the preview read, so a stale
    preview (the source's email changed since) fails here rather than
    confirming the wrong person.
    """
    source = await session.get(User, user_id)
    if source is None:
        raise NotFoundError(f"No user with id {user_id}.")
    if not _confirm_matches(source, body.confirm):
        raise BadRequestError(
            "Type the source account's email (or its id, if it has none) to confirm."
        )

    try:
        summary = await merge_users(
            session,
            source_id=user_id,
            target_id=body.into,
            actor_id=admin.id,
            actor_label=admin.email or "",
            reason=body.reason.strip(),
        )
    except MergeNotFound as exc:
        await session.rollback()
        raise NotFoundError(str(exc)) from exc
    except MergeRefused as exc:
        await session.rollback()
        raise BadRequestError(str(exc)) from exc
    await session.commit()

    if summary.login_to_disable is not None:
        provider_id, external_id = summary.login_to_disable
        await disable_dropped_bundled_login(
            session,
            secrets,
            provider_id=provider_id,
            external_id=external_id,
            target_id=summary.target_id,
            actor_id=admin.id,
            actor_label=admin.email or "",
        )

    return MergeResponse(
        target_id=summary.target_id,
        counts=summary.counts,
        identities_dropped=[
            IdentityRef(issuer=i.issuer, subject=i.subject) for i in summary.identities_dropped
        ],
        bundled_logins_disabled=summary.bundled_logins_disabled,
        duplicate_rules_dropped=summary.duplicate_rules_dropped,
    )


#: A plain delete's own reading of the merge registry (ADR 0093 §9.2): every
#: table whose rule means "this row is this person's and disappears with
#: them" -- as opposed to `REASSIGN`/`SCOPE_ID_USER`, which describe a
#: *merge*'s "move it to someone else" and have nothing to say about a solo
#: delete, where rows simply survive, orphaned (`SET NULL`) or inert
#: (`scope_id` unresolvable). One registry, so a table added to it for the
#: merge guard is counted here too without a second list to keep in step.
_DELETE_REMOVES = frozenset(
    {
        MergeRuleKind.DELETE,
        MergeRuleKind.KEEP_TARGET_DELETE_SOURCE,
        MergeRuleKind.UNION_MEMBERSHIPS,
        MergeRuleKind.UNION_MODEL_ACCESS,
        MergeRuleKind.IDENTITIES,
    }
)


async def _gateway_delete_counts(session: AsyncSession, user_id: uuid.UUID) -> dict[str, int]:
    counts: dict[str, int] = {}
    for rule in MERGE_RULES:
        if rule.kind not in _DELETE_REMOVES:
            continue
        table = Base.metadata.tables[rule.table]
        stmt = select(func.count()).select_from(table).where(table.c[rule.column] == user_id)
        counts[rule.table] = (await session.execute(stmt)).scalar_one()
    return counts


def _chat_shared_resources(chat_preview: dict[str, Any] | None) -> list[ChatSharedResource]:
    """The chat preview's own `shared` list, typed -- an unreachable chat (or
    one running before this list existed) reports none, which is exactly
    "nothing known to be shared" rather than a distinct case to handle."""
    raw = (chat_preview or {}).get("shared")
    if not isinstance(raw, list):
        return []
    resources: list[ChatSharedResource] = []
    for item in raw:
        if isinstance(item, dict):
            resources.append(ChatSharedResource(**item))
    return resources


async def _user_identities_for_erasure(session: AsyncSession, user: User) -> list[dict[str, str]]:
    """Every ``(issuer, subject)`` naming this person, the primary pair
    included -- what the chat's own resolution needs, since an account it
    never finished keying to ``gatewayUserId`` is only findable this way."""
    linked = (
        (await session.execute(select(UserIdentity).where(UserIdentity.user_id == user.id)))
        .scalars()
        .all()
    )
    return [{"issuer": user.issuer, "subject": user.subject}] + [
        {"issuer": row.issuer, "subject": row.subject} for row in linked
    ]


def _has_chat(settings: Settings) -> bool:
    """Whether there is a chat whose data a delete must reach. A chat's URL or its
    sign-in client counts even without ``enabled``: it says that users have a chat
    somewhere (a satellite), and a delete that skipped it would silently leave
    their chats behind."""
    return settings.chat.enabled or bool(
        settings.chat.erasure_url or settings.chat.url or settings.oidc.chat_client_id
    )


@router.get("/users/{user_id}/delete-preview", response_model=DeletePreviewResponse)
async def delete_preview(
    user_id: uuid.UUID,
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    http: ControlHttpDep,
) -> DeletePreviewResponse:
    user = await session.get(User, user_id)
    if user is None:
        raise NotFoundError(f"No user with id {user_id}.")

    gateway_counts = await _gateway_delete_counts(session, user.id)
    bundled = await _bundled_entry_for(session, user)
    identities = await _user_identities_for_erasure(session, user)

    chat_preview = await preview_chat_erasure(
        settings, http, gateway_user_id=user.id, identities=identities
    )
    chat_counts = chat_preview.get("counts") if chat_preview else None
    legacy = chat_preview.get("unattributed_legacy_shares") if chat_preview else 0
    shared = _chat_shared_resources(chat_preview)

    return DeletePreviewResponse(
        user_id=user.id,
        gateway_counts=gateway_counts,
        bundled_login=bundled[1].external_id if bundled else None,
        chat_counts=chat_counts if isinstance(chat_counts, dict) else None,
        chat_reachable=chat_preview is not None,
        has_chat=_has_chat(settings),
        shared=shared,
        shared_with_others=bool(shared) or bool(legacy),
        chat_unattributed_legacy_shares=int(legacy or 0),
    )


@router.delete("/users/{user_id}", response_model=DeleteUserResponse)
async def delete_user(
    user_id: uuid.UUID,
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    http: ControlHttpDep,
    secrets: SecretsDep,
    body: DeleteUserRequest = DeleteUserRequest(),
) -> DeleteUserResponse | Response:
    """Delete an account everywhere (ADR 0093 §9.2, §9.3): the gateway's own
    rows in one transaction with the ``chat_erasures`` row that records the
    chat still owes an answer, then — after that commits — the bound
    Authelia login, then one inline try at the chat itself. Anything short
    of that inline try succeeding is not a failure of this request: the
    retry loop has the row, and it does not give up. A gateway with no chat
    queues nothing (`_has_chat`).

    What dies with the gateway row: keys, memberships, refresh credentials
    and the local password — all ``CASCADE``. What survives on purpose:

    * **The ledger.** ``usage_records.user_id`` is ``ON DELETE SET NULL``, so
      historical spend is never lost — the rows keep their amounts and groups,
      losing only this account's name in the per-user breakdown. The same
      trade deleting an API key makes, at account scale.
    * **Their rules.** Quota rules and redaction rules scoped to this user
      keep their ``scope_id`` and simply stop matching anyone. They render as
      inert in their listings, and deleting them is the administrator's next
      decision, not a side effect of this one.
    """
    if user_id == admin.id:
        raise BadRequestError(
            "You cannot delete the account you are signed in with. Sign in as "
            "another administrator first."
        )

    user = await session.get(User, user_id)
    if user is None:
        raise NotFoundError(f"No user with id {user_id}.")

    # The self-delete rule above already makes this unreachable — the caller
    # is themselves an active administrator and never the target, so deleting
    # one admin always leaves at least one. It is added anyway (ADR 0093
    # §5.5): the guard has one implementation, shared with PATCH, the CLI, and
    # the rule-driven revocations, rather than "this route doesn't need it".
    if (
        user.is_admin
        and user.is_active
        and user.issuer != PENDING_USER_ISSUER
        and not await other_active_admin_exists(session, excluding=user.id)
    ):
        await record_event(
            session,
            actor_type=IdentityEventActor.USER,
            actor_user_id=admin.id,
            actor_label=admin.email or "",
            action=IdentityEventAction.ADMIN_REFUSED_LAST,
            target_user_id=user.id,
            target_label=user.email or "",
            reason="would leave no active administrator",
        )
        await session.commit()
        raise LastAdminError(
            "This would leave no active administrator. Make another account an administrator first."
        )

    if user.issuer == PENDING_USER_ISSUER:
        # Never signed in: no chat data was ever attached to it, so there is
        # nothing to erase and no queue row to leave behind — just the row,
        # its memberships (CASCADE) and, for a user created with a password,
        # the bundled login.
        bundled = await _bundled_entry_for(session, user)
        await record_event(
            session,
            actor_type=IdentityEventActor.USER,
            actor_user_id=admin.id,
            actor_label=admin.email or "",
            action=IdentityEventAction.USER_DELETE,
            target_user_id=user.id,
            target_label=user.email or "",
            detail={"pending": True},
        )
        await session.delete(user)
        await session.commit()
        await _remove_bundled_login(session, bundled, secrets)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    published = await _published_by(session, user_id)
    if published:
        # Not a block on erasure — that would be a compliance bug rather than a
        # safeguard — but a refusal that names what is in the way (ADR 0066).
        # Their bases and agents CASCADE, correctly, since they are that
        # person's content. A *published* one is different: an unbounded and
        # unknowable set of people rely on it, and removing it as a side effect
        # of an unrelated administrative act is how a deployment loses a corpus
        # nobody realised was one person's.
        #
        # Named rather than counted, deliberately. "2 resources" sends an
        # administrator hunting through a listing where somebody else's
        # published base appears under its own name with nothing marking it as
        # theirs.
        raise BadRequestError(
            "This account has published "
            + ", ".join(published)
            + " to everyone. Unpublish or transfer to the deployment first, then "
            "delete the account — erasing it now would take them away from "
            "everybody using them."
        )

    has_chat = _has_chat(settings)
    if has_chat and (
        not settings.chat.erasure_url or not settings.chat.erasure_token.get_secret_value()
    ):
        # A URL with no token is exactly as unusable as no URL at all: every
        # call would be refused with 401, forever, by design — so this is
        # the same refusal, not a distinct one, however the deployment ended
        # up in the state. The deploy kit sets the URL unconditionally on any
        # preset that runs a local chat; the token is what an unconfigured
        # deployment (an .env from before `./configure` minted one) lacks.
        raise BadRequestError("this deployment's chat is not reachable from the gateway")

    identities = await _user_identities_for_erasure(session, user)
    chat_preview = await preview_chat_erasure(
        settings, http, gateway_user_id=user.id, identities=identities
    )
    shared = bool(_chat_shared_resources(chat_preview)) or bool(
        (chat_preview or {}).get("unattributed_legacy_shares")
    )
    if shared and not body.confirm_shared_loss:
        raise BadRequestError(
            "This account has content shared with others. Confirm you understand it will "
            "disappear for them (confirm_shared_loss) to proceed."
        )

    bundled = await _bundled_entry_for(session, user)

    await record_event(
        session,
        actor_type=IdentityEventActor.USER,
        actor_user_id=admin.id,
        actor_label=admin.email or "",
        action=IdentityEventAction.USER_DELETE,
        target_user_id=user.id,
        target_label=user.email or "",
    )
    # The ledger survives the person (``ON DELETE SET NULL``); the reply text
    # kept on it for a suspended client does not. It is their content, so it
    # goes in this transaction rather than at the next retention sweep.
    await session.execute(
        update(UsageRecord)
        .where(UsageRecord.user_id == user.id, UsageRecord.assistant_text.is_not(None))
        .values(assistant_text=None)
    )
    # Self-imposed quotas go before the user's private (BYOK) catalogue: a self-
    # imposed quota can reference a private provider or model with ON DELETE
    # RESTRICT, so removing the rules first keeps erasure clean.
    await delete_self_imposed_rules(session, user_id=user.id)
    # Their private (BYOK) models and providers, and the keys on them, go with
    # them: explicitly and in this order (see `byok.delete_owned_catalogue`).
    await delete_owned_catalogue(session, user.id)
    await session.delete(user)
    erasure = (
        await queue_erasure(session, gateway_user_id=user.id, identities=identities)
        if has_chat
        else None
    )
    await session.commit()

    await _remove_bundled_login(session, bundled, secrets)

    if erasure is None:
        return DeleteUserResponse(erasure_id=None, chat_erasure_done=None)
    done = await attempt_erasure(session, settings, http, erasure)
    return DeleteUserResponse(erasure_id=erasure.id, chat_erasure_done=done)


@router.get("/erasures/pending", response_model=PendingErasuresResponse)
async def pending_erasures(admin: AdminUserDep, session: SessionDep) -> PendingErasuresResponse:
    """The Users page's own banner (ADR 0093 §9.3): "N erasures waiting for
    the chat", shown while this is above zero."""
    count = await session.scalar(
        select(func.count())
        .select_from(ChatErasure)
        .where(ChatErasure.status == ChatErasureStatus.PENDING)
    )
    return PendingErasuresResponse(pending=count or 0)
