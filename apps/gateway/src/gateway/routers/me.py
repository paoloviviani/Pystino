"""Self-service API: a user's own identity, billing group, API keys and spend.

Everything here acts on the caller's own account and needs no special role.
Administration of models, prices, group access and limits lives in
``routers/admin.py``.

Group *membership* is deliberately not editable anywhere: the identity provider
owns it (see :func:`gateway.oidc.provision_user`), and offering an edit that the
next login silently reverts would be worse than offering none.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import math
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Request, Response, status
from fastapi.responses import PlainTextResponse
from sqlalchemy import Select, and_, func, or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import selectinload, undefer

from gateway.caller_usage import caller_group_usage, caller_limits, caller_usage
from gateway.capabilities import effective_capabilities, reported_flags
from gateway.deps import (
    ManagementUserDep,
    QuotaDep,
    SecretsDep,
    SessionDep,
    SessionUserDep,
    SettingsDep,
)
from gateway.directory.authelia_users import (
    LoginDisabledError,
    UsersFileError,
    UsersFileLockedError,
    WrongPasswordError,
)
from gateway.directory.password_digests import UnsupportedDigestError
from gateway.directory.service import bundled_entry_for, bundled_users_file
from gateway.errors import (
    ApiKeysNotAllowedError,
    BadRequestError,
    NotFoundError,
    PermissionError_,
    ServiceUnavailableError,
    TooManyRequestsError,
)
from gateway.identity_events import record_event
from gateway.models import (
    ApiKey,
    Group,
    IdentityEvent,
    IdentityEventAction,
    IdentityEventActor,
    LimitRule,
    LimitScope,
    LocalCredential,
    UsageStatus,
    User,
)
from gateway.pagination import Page, PageDep, count_of
from gateway.quota.notifications import replace_thresholds
from gateway.reporting import (
    GroupBy,
    ReportFilter,
    build_report,
    report_to_csv,
    resolve_period,
)
from gateway.request_log import RequestLogFilter, list_requests, requests_to_csv
from gateway.schemas import (
    ApiKeyCreatedResponse,
    ApiKeyCreateRequest,
    ApiKeyResponse,
    ApiKeySecretResponse,
    CallerUsageResponse,
    ChangePasswordRequest,
    GroupSummary,
    MeResponse,
    MyLimitResponse,
    MyNotificationThresholdsRequest,
    RequestLogRow,
    SetDefaultBillingGroupRequest,
    UsageReport,
    UsageSummaryResponse,
)
from gateway.secrets import SecretDecryptionError
from gateway.security import generate_api_key, hash_api_key
from gateway.self_quotas import delete_self_imposed_rules
from gateway.session_cookie import set_session_cookie
from gateway.session_revocation import revoke_sessions_and_credentials
from gateway.stored_keys import PROOF_COOKIE, PROOF_PATH, read_show_proof
from gateway.types import utcnow

router = APIRouter(prefix="/api", tags=["self-service"])

logger = logging.getLogger(__name__)

#: ADR 0043's length-only policy, with a ceiling so hashing stays cheap.
_MIN_PASSWORD = 10
_MAX_PASSWORD = 256
#: Looser than the new one: a password set elsewhere may be longer than ours.
_MAX_CURRENT_PASSWORD = 1024
#: Wrong current passwords per user before attempts are refused.
_MAX_FAILED_CHANGES = 5
_FAILED_CHANGE_WINDOW = timedelta(minutes=15)
_NOT_CHANGED = "The password could not be changed right now."
_SESSIONS_NOT_ENDED = (
    "Your password was changed, but your other sessions could not be ended. "
    "To try again, change it once more."
)

# Deliberately narrower than the admin surface: see my_usage_report.
MyGroupBy = Literal["model", "provider", "day", "group", "api_key", "total"]
# No "user": pinned to the caller it could only ever be one series.
MySplitBy = Literal["group", "model", "provider", "api_key"]


def _group_summary(group: Group | None) -> GroupSummary | None:
    if group is None:
        return None
    return GroupSummary(id=group.id, name=group.name, description=group.description)


def _key_response(key: ApiKey, *, has_copy: bool = False) -> ApiKeyResponse:
    """``has_copy`` is passed in: the column is deferred, and a listing asks for
    all of them in its own query."""
    return ApiKeyResponse(
        id=key.id,
        name=key.name,
        prefix=key.prefix,
        billing_group=_group_summary(key.billing_group),
        created_at=key.created_at,
        expires_at=key.expires_at,
        revoked_at=key.revoked_at,
        last_used_at=key.last_used_at,
        can_be_shown=has_copy and key.is_issued_key and key.is_usable(),
    )


@router.get("/me", response_model=MeResponse)
async def me(user: SessionUserDep, session: SessionDep, settings: SettingsDep) -> MeResponse:
    groups = [membership.group for membership in user.memberships]
    default = next((group for group in groups if group.id == user.default_billing_group_id), None)
    # ADR 0096 (amended): the person's memberships, already loaded by
    # `get_management_user` — no query. The console's key page reads
    # `api_keys` to decide whether to offer minting.
    capabilities = reported_flags(user, settings)
    bundled = await bundled_entry_for(session, user)
    return MeResponse(
        bundled_login=bundled[1].external_id if bundled else None,
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        is_admin=user.is_admin,
        groups=[summary for group in groups if (summary := _group_summary(group))],
        default_billing_group=_group_summary(default),
        issuer=user.issuer,
        has_password=(
            await session.scalar(
                select(LocalCredential.user_id).where(LocalCredential.user_id == user.id)
            )
            is not None
        ),
        capabilities=capabilities,
        chat_enabled=settings.chat.enabled,
        chat_url=settings.chat.url,
        api_keys_can_be_shown=settings.show_api_keys,
    )


@router.put("/me/default-billing-group", response_model=MeResponse)
async def set_default_billing_group(
    payload: SetDefaultBillingGroupRequest,
    user: ManagementUserDep,
    session: SessionDep,
    settings: SettingsDep,
) -> MeResponse:
    """Users pick their own default billing group, from their own groups only."""
    if payload.group_id not in user.group_ids():
        raise PermissionError_("You are not a member of that group.")

    user.default_billing_group_id = payload.group_id
    await session.commit()
    await session.refresh(user)
    return await me(user, session, settings)


# -- own password (bundled Authelia) ------------------------------------------


def own_row_lock(user_id: uuid.UUID) -> Select[tuple[uuid.UUID]]:
    """One password attempt at a time per user, so that parallel guesses cannot
    all count the failures before any of them has recorded one.

    NOWAIT on purpose: a request that waited here would hold a pooled database
    connection while it did. FOR NO KEY UPDATE, so that rows referencing the
    user (every metered request inserts one) are not blocked for the length of
    a hash. `of=User` for the reason given in `merge.py`. SQLite ignores all of
    it, so there the limit holds only for attempts made one after another.
    """
    return (
        select(User.id)
        .where(User.id == user_id)
        .with_for_update(of=User, nowait=True, key_share=True)
    )


def is_lock_not_available(exc: DBAPIError) -> bool:
    """PostgreSQL's answer to NOWAIT (55P03), and no other database error."""
    return getattr(exc.orig, "sqlstate", None) == "55P03"


def _check_new_password(current: str, new: str) -> None:
    """Refusals that are not attempts: nothing is verified or counted."""
    try:
        current.encode()
        new.encode()
    except UnicodeEncodeError:
        # A lone surrogate is valid JSON and cannot be hashed.
        raise BadRequestError("The password contains characters that cannot be used.") from None
    if len(current) > _MAX_CURRENT_PASSWORD:
        raise BadRequestError("The current password is too long.")
    if len(new) < _MIN_PASSWORD:
        raise BadRequestError(f"The new password needs at least {_MIN_PASSWORD} characters.")
    if len(new) > _MAX_PASSWORD:
        raise BadRequestError(f"The new password may have at most {_MAX_PASSWORD} characters.")
    if new == current:
        raise BadRequestError("The new password must be different from the current one.")


async def _next_second() -> datetime:
    """Wait for the clock to reach a whole second, and return it.

    A session token's `iat` counts whole seconds. A cut-off with microseconds
    would refuse the cookie issued right after it, and one truncated to the
    current second would keep the cookies issued earlier in that same second.
    Waiting gives a cut-off that is both.
    """
    boundary = math.floor(time.time()) + 1
    # The margin covers the loop's clock waking a hair before the wall clock.
    await asyncio.sleep(max(0.0, boundary - time.time()) + 0.02)
    return datetime.fromtimestamp(boundary, tz=UTC)


@router.post("/me/password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    response: Response,
    user: ManagementUserDep,
    session: SessionDep,
    secrets: SecretsDep,
) -> None:
    """Change one's own password in the bundled Authelia, giving the current one.

    The login is the one bound to this user's directory entry, never
    `users.username`, which an administrator can edit.
    """
    found = await bundled_entry_for(session, user)
    if found is None:
        raise NotFoundError("This account has no password to change here.")
    provider, entry = found
    current = payload.current_password.get_secret_value()
    new = payload.new_password.get_secret_value()
    _check_new_password(current, new)

    too_many = TooManyRequestsError("Too many attempts. Try again later.")
    try:
        await session.execute(own_row_lock(user.id))
    except DBAPIError as exc:
        if not is_lock_not_available(exc):
            raise
        raise TooManyRequestsError(
            "Another change to this account is in progress. Try again in a moment."
        ) from None
    failures = await session.scalar(
        select(func.count())
        .select_from(IdentityEvent)
        .where(
            IdentityEvent.target_user_id == user.id,
            IdentityEvent.action == IdentityEventAction.PASSWORD_CHANGE_FAILED,
            IdentityEvent.at > utcnow() - _FAILED_CHANGE_WINDOW,
        )
    )
    if (failures or 0) >= _MAX_FAILED_CHANGES:
        raise too_many

    async def audit(action: IdentityEventAction, detail: dict[str, bool] | None = None) -> None:
        await record_event(
            session,
            actor_type=IdentityEventActor.USER,
            actor_user_id=user.id,
            actor_label=user.email or "",
            action=action,
            target_user_id=user.id,
            target_label=user.email or "",
            detail=detail,
        )

    users_file = bundled_users_file(provider, secrets)
    try:
        # Off the event loop: two password hashes, and up to the lock's timeout.
        await asyncio.to_thread(users_file.change_password, entry.external_id, current, new)
    except WrongPasswordError:
        await audit(IdentityEventAction.PASSWORD_CHANGE_FAILED)
        # Committed although the request fails: this row is what the limit counts.
        await session.commit()
        # 400, not 401: the console reads 401 as its own session having expired.
        raise BadRequestError("The current password is wrong.", code="wrong_password") from None
    except LoginDisabledError:
        raise BadRequestError("This login is disabled.", code="login_disabled") from None
    except UnsupportedDigestError:
        raise BadRequestError(
            "The current password cannot be checked here. Ask an administrator for Reset password.",
            code="unsupported_digest",
        ) from None
    except UsersFileLockedError:
        raise ServiceUnavailableError(f"{_NOT_CHANGED} Try again in a moment.") from None
    except (OSError, UsersFileError) as exc:
        # Logged, not returned: it names paths a user has no use for.
        logger.warning("could not change a password in the bundled users file: %s", exc)
        raise ServiceUnavailableError(f"{_NOT_CHANGED} Ask an administrator.") from None

    # From here the password *is* changed, and no answer may say otherwise. The
    # audit row is committed on its own, before the wait and the revocation, so
    # that neither can take it down with them. The commit releases the row lock,
    # which has done its work; `user` stays usable (`expire_on_commit` is off).
    user_id = user.id  # a rollback expires `user`
    try:
        await audit(
            IdentityEventAction.PASSWORD_CHANGE, {"sign_out_others": payload.sign_out_others}
        )
        await session.commit()
    except Exception:
        logger.exception("password changed but not audited: user=%s", user_id)
        await session.rollback()
        if payload.sign_out_others:
            raise ServiceUnavailableError(_SESSIONS_NOT_ENDED, code="sessions_not_ended") from None
        return

    if not payload.sign_out_others:
        return
    try:
        await revoke_sessions_and_credentials(session, user, user, at=await _next_second())
        await session.commit()
    except Exception:
        logger.exception("password changed but sessions not ended: user=%s", user_id)
        await session.rollback()
        raise ServiceUnavailableError(_SESSIONS_NOT_ENDED, code="sessions_not_ended") from None
    set_session_cookie(response, request, user_id)


@router.get("/me/keys", response_model=Page[ApiKeyResponse])
async def list_keys(
    user: ManagementUserDep, session: SessionDep, settings: SettingsDep, page: PageDep
) -> Page[ApiKeyResponse]:
    """The caller's keys, newest first, revoked ones included.

    Paginated like the admin listings even though one person's keys are few:
    revoked keys are never deleted, so this grows with time, and having one
    response shape for every listing is worth more than the exception.

    Keys the gateway minted itself (ADR 0046) are not here: they are internal
    plumbing per named client, short-lived by construction, and a row in this
    list would read as something the person owns and could revoke — the
    revocation that matters for them is the client session's, not one key of
    the dozens this endpoint would otherwise show churning through.
    """
    stmt = (
        # Whether there is a copy, not the copy itself.
        select(ApiKey, ApiKey.secret_encrypted.is_not(None))
        .where(ApiKey.user_id == user.id, ApiKey.minted_by.is_(None))
        .options(selectinload(ApiKey.billing_group))
        .order_by(ApiKey.created_at.desc())
    )
    total = await count_of(session, stmt)
    rows = (await session.execute(page.apply(stmt))).all()
    shown = settings.show_api_keys
    return page.page(
        [_key_response(key, has_copy=shown and has_copy) for key, has_copy in rows], total
    )


@router.post("/me/keys", response_model=ApiKeyCreatedResponse, status_code=status.HTTP_201_CREATED)
async def create_key(
    payload: ApiKeyCreateRequest,
    user: ManagementUserDep,
    session: SessionDep,
    settings: SettingsDep,
    secrets: SecretsDep,
) -> ApiKeyCreatedResponse:
    """Mint a key. The secret is in this response; it can be had again only
    with `GATEWAY_SHOW_API_KEYS` on, from `show_key`."""
    # ADR 0096: a person without the api_keys capability may not mint. Refused
    # with 403, never silently: the console's key page reads the same fact
    # from /api/me and explains instead of offering Create.
    if not effective_capabilities(user).api_keys:
        raise ApiKeysNotAllowedError(
            "This account may not use API keys on this deployment. Ask an "
            "administrator to grant the capability."
        )

    if payload.billing_group_id is not None and payload.billing_group_id not in user.group_ids():
        raise PermissionError_("You are not a member of that group.")

    if payload.billing_group_id is None and user.default_billing_group_id is None:
        raise BadRequestError(
            "Set a default billing group, or name one for this key, before "
            "creating it — otherwise requests using it cannot be billed."
        )

    generated = generate_api_key(environment_prefix=settings.api_key_prefix)
    key = ApiKey(
        user_id=user.id,
        prefix=generated.prefix,
        key_hash=generated.key_hash,
        name=payload.name,
        billing_group_id=payload.billing_group_id,
        expires_at=(
            utcnow() + timedelta(days=payload.expires_in_days) if payload.expires_in_days else None
        ),
    )
    if settings.show_api_keys:
        key.secret_encrypted = secrets.encrypt(generated.secret)
    session.add(key)
    await session.commit()
    await session.refresh(key, attribute_names=["billing_group"])

    return ApiKeyCreatedResponse(
        **_key_response(key, has_copy=settings.show_api_keys).model_dump(),
        secret=generated.secret,
    )


@router.delete("/me/keys/{key_id}", response_model=ApiKeyResponse)
async def revoke_key(
    key_id: uuid.UUID, user: ManagementUserDep, session: SessionDep
) -> ApiKeyResponse:
    """Revoke: the key stops working, the row stays on the list.

    The softer of the two ways to kill a key, and the default: a revoked key
    remains visible with its name, prefix and last-used date, which is the
    audit trail for "what is still calling with what". Deleting is
    :func:`delete_key`.
    """
    stmt = (
        select(ApiKey)
        .where(ApiKey.id == key_id, ApiKey.user_id == user.id)
        .options(selectinload(ApiKey.billing_group))
    )
    key = (await session.execute(stmt)).scalar_one_or_none()
    if key is None:
        raise PermissionError_("No such key.")

    # In the same transaction as the revocation; also for a key already revoked.
    key.secret_encrypted = None
    if key.revoked_at is None:
        key.revoked_at = utcnow()
    await session.commit()
    await session.refresh(key)
    return _key_response(key)


_SIGN_IN_AGAIN = (
    "To see this key, sign in again. If you just did, your identity provider did not "
    "confirm it, and keys cannot be shown with it."
)
_UNREADABLE_COPY = "The stored copy of this key cannot be read. Create a new key instead."


@router.post("/me/keys/{key_id}/show", response_model=ApiKeySecretResponse)
async def show_key(
    key_id: uuid.UUID,
    request: Request,
    response: Response,
    user: ManagementUserDep,
    session: SessionDep,
    settings: SettingsDep,
    secrets: SecretsDep,
) -> ApiKeySecretResponse:
    """Show a user one of their own keys again (`GATEWAY_SHOW_API_KEYS`).

    Needs the console session *and* the proof that `/auth/login?show_key=`
    leaves after a fresh sign-in, for this user and this key. No API key or
    bearer token counts here: a leaked key must not be able to fetch another.
    """
    if not settings.show_api_keys:
        raise NotFoundError("Showing API keys again is not enabled.")
    stmt = (
        select(ApiKey)
        .where(ApiKey.id == key_id, ApiKey.user_id == user.id, ApiKey.minted_by.is_(None))
        .options(undefer(ApiKey.secret_encrypted))
    )
    key = (await session.execute(stmt)).scalar_one_or_none()
    if key is None:
        raise PermissionError_("No such key.")

    token = request.cookies.get(PROOF_COOKIE)
    proof = (
        read_show_proof(token, secret=settings.session_secret.get_secret_value()) if token else None
    )
    if (
        proof is None
        or proof.user_id != user.id
        or proof.key_id != key.id
        # A sign-in from before the sessions were ended is ended with them.
        or (user.sessions_valid_after is not None and proof.issued_at < user.sessions_valid_after)
    ):
        raise PermissionError_(_SIGN_IN_AGAIN, code="sign_in_again")
    if not effective_capabilities(user).api_keys:
        raise ApiKeysNotAllowedError("This account may not use API keys on this deployment.")
    if key.revoked_at is not None:
        raise BadRequestError("This key was revoked.", code="key_revoked")
    if not key.is_usable():
        raise BadRequestError("This key has expired.", code="key_expired")
    if key.secret_encrypted is None:
        raise NotFoundError(
            "There is no stored copy of this key. Create a new key instead.",
            code="no_stored_copy",
        )

    user_id, prefix = user.id, key.prefix
    try:
        secret = secrets.decrypt(key.secret_encrypted)
    except SecretDecryptionError:
        logger.warning("stored API key copy cannot be decrypted: key=%s user=%s", key_id, user_id)
        raise BadRequestError(_UNREADABLE_COPY, code="stored_copy_unreadable") from None
    # A copy pasted in from another row decrypts, but is not this key.
    if not hmac.compare_digest(hash_api_key(secret), key.key_hash):
        logger.warning("stored API key copy is not this key: key=%s user=%s", key_id, user_id)
        raise BadRequestError(_UNREADABLE_COPY, code="stored_copy_unreadable")

    # On record before it leaves: no audit row, no key.
    try:
        await record_event(
            session,
            actor_type=IdentityEventActor.USER,
            actor_user_id=user_id,
            actor_label=user.email or "",
            action=IdentityEventAction.API_KEY_SHOW,
            target_user_id=user_id,
            target_label=user.email or "",
            detail={"prefix": prefix},
        )
        await session.commit()
    except Exception:
        logger.exception("API key not shown, the audit row failed: key=%s", key_id)
        await session.rollback()
        raise ServiceUnavailableError("The key cannot be shown right now. Try again.") from None

    response.headers["Cache-Control"] = "no-store"
    response.delete_cookie(
        PROOF_COOKIE,
        path=PROOF_PATH,
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="strict",
    )
    return ApiKeySecretResponse(secret=secret)


@router.delete("/me/keys/{key_id}/permanent", status_code=status.HTTP_204_NO_CONTENT)
async def delete_key(key_id: uuid.UUID, user: ManagementUserDep, session: SessionDep) -> None:
    """Delete a key outright, revoked or not.

    Distinct from revoking because a list of dead keys grows without limit and
    only its owner can say which entries are still worth seeing. The ledger
    does not suffer for it: usage rows reference the key ON DELETE SET NULL,
    and they carry user and group ids of their own, so historical spend stays
    attributed to both — what is lost is only the per-key label in the "by API
    key" breakdown of rows from before the deletion, which is inherent to
    removing the key and the trade the caller is choosing.
    """
    stmt = select(ApiKey).where(ApiKey.id == key_id, ApiKey.user_id == user.id)
    key = (await session.execute(stmt)).scalar_one_or_none()
    if key is None:
        raise PermissionError_("No such key.")

    await delete_self_imposed_rules(session, api_key_id=key.id)
    await session.delete(key)
    await session.commit()


@router.get("/me/usage", response_model=CallerUsageResponse)
async def my_usage(
    user: ManagementUserDep,
    session: SessionDep,
    settings: SettingsDep,
    window_seconds: int = 86_400,
) -> CallerUsageResponse:
    if not 60 <= window_seconds <= 366 * 86_400:
        raise BadRequestError("window_seconds must be between 60 and one year.")

    return await caller_usage(
        session, user_id=user.id, settings=settings, window_seconds=window_seconds
    )


@router.get("/me/reports/usage", response_model=UsageReport)
async def my_usage_report(
    user: ManagementUserDep,
    session: SessionDep,
    settings: SettingsDep,
    period: str = "",
    start: datetime | None = None,
    end: datetime | None = None,
    group_by: MyGroupBy = "model",
    split_by: MySplitBy | None = None,
    own_keys: bool = False,
) -> UsageReport:
    """The caller's own spend over a calendar period.

    The same report the administrator surface produces, pinned to this user — one
    implementation, so the number a user sees for themselves is the number their
    group lead sees for them. Everyone can see their own spend; nobody sees
    another's from here.

    ``group_by=user`` is not offered: with the filter pinned it could only ever
    return a single row, which invites the misreading that it shows other people.

    ``own_keys=true`` reports **only** the usage on the caller's own providers
    and keys (bring your own key); by default that usage is left out, because
    it is not what their quotas and groups are charged. Never both in one
    figure.
    """
    return await build_report(
        session,
        ReportFilter(
            period=resolve_period(period, start, end, settings.billing_timezone),
            group_by=GroupBy(group_by),
            split_by=GroupBy(split_by) if split_by else None,
            user_id=user.id,
            own_keys=own_keys,
        ),
        currency=settings.billing_currency,
        timezone=settings.billing_timezone,
        metering_enabled=settings.accounting.enabled,
    )


@router.get("/me/reports/usage.csv", response_class=PlainTextResponse)
async def my_usage_report_csv(
    user: ManagementUserDep,
    session: SessionDep,
    settings: SettingsDep,
    period: str = "",
    start: datetime | None = None,
    end: datetime | None = None,
    group_by: MyGroupBy = "model",
    split_by: MySplitBy | None = None,
) -> Response:
    report = await my_usage_report(user, session, settings, period, start, end, group_by, split_by)
    filename = f"my-usage-{report.period.label}-by-{report.group_by}.csv"
    return Response(
        content=report_to_csv(report),
        media_type="text/csv; charset=utf-8",
        headers={"content-disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/me/requests", response_model=Page[RequestLogRow])
async def my_requests(
    user: ManagementUserDep,
    session: SessionDep,
    settings: SettingsDep,
    page: PageDep,
    period: str = "",
    start: datetime | None = None,
    end: datetime | None = None,
    group_id: uuid.UUID | None = None,
    model: str | None = None,
    status: UsageStatus | None = None,
    own_keys: bool = False,
) -> Page[RequestLogRow]:
    """The caller's own requests, newest first, with no prompt or completion text.

    The user filter is pinned to the caller and there is no parameter that
    changes it; ``user_id`` is not accepted here at all.
    """
    return await list_requests(
        session,
        RequestLogFilter(
            period=resolve_period(period, start, end, settings.billing_timezone),
            user_id=user.id,
            group_id=group_id,
            model=model,
            status=status,
            own_keys=own_keys,
        ),
        page,
    )


@router.get("/me/requests.csv", response_class=PlainTextResponse)
async def my_requests_csv(
    user: ManagementUserDep,
    session: SessionDep,
    settings: SettingsDep,
    period: str = "",
    start: datetime | None = None,
    end: datetime | None = None,
    group_id: uuid.UUID | None = None,
    model: str | None = None,
    status: UsageStatus | None = None,
    own_keys: bool = False,
) -> Response:
    f = RequestLogFilter(
        period=resolve_period(period, start, end, settings.billing_timezone),
        user_id=user.id,
        group_id=group_id,
        model=model,
        status=status,
        own_keys=own_keys,
    )
    return Response(
        content=await requests_to_csv(session, f),
        media_type="text/csv; charset=utf-8",
        headers={"content-disposition": f'attachment; filename="my-requests-{f.period.label}.csv"'},
    )


@router.put(
    "/me/limits/{rule_id}/notifications",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def set_my_notification_thresholds(
    rule_id: uuid.UUID,
    payload: MyNotificationThresholdsRequest,
    user: ManagementUserDep,
    session: SessionDep,
    quota: QuotaDep,
) -> None:
    """Set the percentages this person wants to be told about, for one rule.

    The rule must be one that actually constrains the caller — the same set
    the limits listing returns — because a threshold on a quota that never
    applies to you is a subscription to somebody else's budget. Replacing (not
    patching) keeps the decision whole: the UI sends the full list, the API
    stores it as the new truth, and the announcement memory for this rule
    clears so an already-crossed threshold announces on the next poll.
    """
    # The membership check is explicit rather than engine-shaped: "does this
    # rule constrain me" is exactly the query the limits route makes, and a
    # threshold on a quota that never applies to you is a subscription to
    # somebody else's budget.
    group_ids = user.group_ids()
    conditions = [LimitRule.scope == LimitScope.GLOBAL]
    for group_id in group_ids or []:
        conditions.append(and_(LimitRule.scope == LimitScope.GROUP, LimitRule.scope_id == group_id))
    conditions.append(and_(LimitRule.scope == LimitScope.USER, LimitRule.scope_id == user.id))
    applies = (
        await session.execute(
            select(LimitRule.id).where(
                LimitRule.id == rule_id, LimitRule.is_active.is_(True), or_(*conditions)
            )
        )
    ).scalar_one_or_none() is not None
    if not applies:
        raise NotFoundError(f"No quota rule {rule_id} applies to you.")

    await replace_thresholds(session, user.id, rule_id, payload.thresholds)


@router.get("/me/usage/groups", response_model=dict[str, UsageSummaryResponse])
async def my_group_usage(
    user: ManagementUserDep,
    session: SessionDep,
    settings: SettingsDep,
    window_seconds: int = 86_400,
) -> dict[str, UsageSummaryResponse]:
    """Spend per group the user belongs to, so they can see what they are charging."""
    return await caller_group_usage(
        session, group_ids=user.group_ids(), settings=settings, window_seconds=window_seconds
    )


# -- the quota rules that apply to you ---------------------------------------


@router.get("/me/limits", response_model=Page[MyLimitResponse])
async def my_limits(
    user: ManagementUserDep, session: SessionDep, quota: QuotaDep, page: PageDep
) -> Page[MyLimitResponse]:
    """The rules that constrain this caller, and how much of each is spent.

    Filtered here rather than in the browser, and that is the whole point of the
    route existing: the admin listing returns every rule in the deployment, so
    "fetch them all and hide the rest" would hand a non-admin the shape of every
    budget in the organisation.

    A rule applies if it is global, scoped to this user, or scoped to a group
    they are in. **API-key rules are excluded**: which key a request used is not
    known until the request is made, so a key rule is not a fact about the
    person and showing it beside their own consumption would suggest a ceiling
    they are not necessarily near.

    Quotas are *all rules must pass* (ADR 0009), so the list is a set of
    ceilings and the binding one is whichever is nearest. That is left to the
    reader rather than computed here: "nearest" across different metrics —
    euros, tokens, requests — is not a comparison this route can make honestly.
    """
    # The same envelope every other listing returns, though a person has a
    # handful of rules at most. Consistency is the point: a client that has to
    # remember which listings are wrapped and which are bare will get it wrong,
    # and the failure is a screen that renders nothing with no error.
    #
    # The query itself lives in `caller_usage.py` (ADR 0074): `GET
    # /v1/pystino/usage` needs the same rules for a bearer caller, and a second
    # copy of "which scopes constrain you" is a second place for that answer to
    # drift from this one.
    limits = await caller_limits(session, quota, user_id=user.id, group_ids=user.group_ids())
    return page.slice(limits)
