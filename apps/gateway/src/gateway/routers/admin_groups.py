"""Admin: groups, groups seen at sign-in, membership and model access."""

from __future__ import annotations

import uuid
from typing import Any, cast

from fastapi import APIRouter, Request, status
from sqlalchemy import (
    CursorResult,
    delete,
    func,
    select,
    true,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.admin_audit import (
    record_audit,
)
from gateway.capabilities import new_group_flags
from gateway.config import (
    Settings,
)
from gateway.deps import (
    AdminUserDep,
    SessionDep,
    SettingsDep,
    capability_defaults,
)
from gateway.errors import (
    BadRequestError,
)
from gateway.group_import import map_seen_group
from gateway.identity_events import record_event
from gateway.models import (
    Group,
    GroupModelAccess,
    GroupSource,
    IdentityEventAction,
    IdentityEventActor,
    IdentityProvider,
    Membership,
    MembershipSource,
    ModelDef,
    ModelKind,
    SeenGroup,
    SeenGroupUser,
    User,
    UserModelAccess,
)
from gateway.oidc_policy import (
    pending_policy_row,
)
from gateway.pagination import Page, PageDep, count_of
from gateway.routers.admin_common import (
    _CAPABILITY_FLAG_COLUMNS,
    ConflictError,
    NotFoundError,
    _latest_oidc_config,
    _load_model,
    _matches,
    _pairs,
    _refresh_policy_resolver,
    _require_chat,
)
from gateway.routers.admin_users import (
    _user_responses,
)
from gateway.schemas import (
    GroupAdminResponse,
    GroupCapabilityBulkRequest,
    GroupCapabilityBulkResponse,
    GroupCreateRequest,
    GroupMemberAddRequest,
    GroupSearchBackendRequest,
    GroupUpdateRequest,
    SeenGroupImportResponse,
    SeenGroupMapRequest,
    SeenGroupPage,
    SeenGroupResponse,
    UserAdminResponse,
)
from gateway.types import utcnow

router = APIRouter(prefix="/api/admin", tags=["administration"])

# -- groups and access ------------------------------------------------------


@router.get("/groups", response_model=Page[GroupAdminResponse])
async def list_groups(
    admin: AdminUserDep, session: SessionDep, page: PageDep, q: str = ""
) -> Page[GroupAdminResponse]:
    stmt = select(Group).order_by(Group.name)
    if needle := q.strip():
        stmt = stmt.where(_matches(needle, Group.name, Group.description))
    total = await count_of(session, stmt)
    groups = (await session.execute(page.apply(stmt))).scalars().all()
    ids = [group.id for group in groups]

    counts: dict[uuid.UUID, int] = _pairs(
        (
            await session.execute(
                select(Membership.group_id, func.count(Membership.user_id))
                .where(Membership.group_id.in_(ids))
                .group_by(Membership.group_id)
            )
        ).all()
    )
    access_rows = (
        await session.execute(
            select(GroupModelAccess.group_id, ModelDef.name)
            .join(ModelDef, ModelDef.id == GroupModelAccess.model_id)
            .where(GroupModelAccess.group_id.in_(ids))
        )
    ).all()
    models: dict[uuid.UUID, list[str]] = {}
    for group_id, model_name in access_rows:
        models.setdefault(group_id, []).append(model_name)

    backend_ids = {group.search_model_id for group in groups if group.search_model_id is not None}
    backends: dict[uuid.UUID, str] = {}
    if backend_ids:
        backends = _pairs(
            (
                await session.execute(
                    select(ModelDef.id, ModelDef.name).where(ModelDef.id.in_(backend_ids))
                )
            ).all()
        )

    return page.page(
        [
            _group_admin_response(
                group,
                member_count=int(counts.get(group.id, 0)),
                models=sorted(models.get(group.id, [])),
                search_backend=(
                    backends.get(group.search_model_id)
                    if group.search_model_id is not None
                    else None
                ),
            )
            for group in groups
        ],
        total,
    )


def _group_admin_response(
    group: Group,
    *,
    member_count: int,
    models: list[str],
    search_backend: str | None,
    aliases: list[str] | None = None,
) -> GroupAdminResponse:
    """One constructor for every GroupAdminResponse, so the capability flags
    (ADR 0096) cannot drift between the list and the write answers again —
    the list once built the response by hand beside the routes that set the
    flags, and answered them always-false while the console's refetch
    snapped every toggle back.
    """
    return GroupAdminResponse(
        id=group.id,
        name=group.name,
        description=group.description,
        source=group.source.value,
        is_active=group.is_active,
        code_agents_allowed=group.code_agents_allowed,
        api_keys_allowed=group.api_keys_allowed,
        local_connectors_allowed=group.local_connectors_allowed,
        byok_allowed=group.byok_allowed,
        console_allowed=group.console_allowed,
        member_count=member_count,
        models=models,
        # Which of `models` is an alias, so the Groups page can badge them
        # (ADR 0101). Optional here and defaulting empty rather than required,
        # so a caller that does not have the set simply shows no badges — which
        # is the right answer for a response assembled before it was read.
        aliases=aliases or [],
        search_backend=search_backend,
    )


@router.post("/groups", response_model=GroupAdminResponse, status_code=status.HTTP_201_CREATED)
async def create_group(
    payload: GroupCreateRequest, admin: AdminUserDep, session: SessionDep, request: Request
) -> GroupAdminResponse:
    """Create a manual group (ADR 0050).

    Manual is not a label of convenience: a manual group is the one kind whose
    membership this screen may edit, because nobody's identity provider will
    reconcile it away. The capability flags start at the folded default (ADR
    0096, amended): a new group is as usable as the deployment's default says.
    """
    name = payload.name.strip()
    if not name:
        raise BadRequestError("A group needs a name.")
    existing = await session.execute(select(Group).where(Group.name == name))
    if existing.scalar_one_or_none() is not None:
        raise BadRequestError(f"A group named {name!r} already exists.", code="group_exists")
    defaults = capability_defaults(request)
    group = Group(
        name=name,
        description=payload.description or None,
        source=GroupSource.MANUAL,
        **new_group_flags(defaults),
    )
    session.add(group)
    await session.commit()
    return _group_admin_response(group, member_count=0, models=[], search_backend=None)


@router.get("/groups/seen", response_model=SeenGroupPage)
async def list_seen_groups(
    admin: AdminUserDep,
    session: SessionDep,
    page: PageDep,
    settings: SettingsDep,
    q: str = "",
    dismissed: bool = False,
) -> SeenGroupPage:
    """Group names a directory reported that nothing maps yet.

    Most-carried first, since that is the order an operator decides in. The
    mapping-only rule makes this the one place an unmapped name is visible —
    including a name an existing local group carries, which used to be hidden
    and resolved silently. A name that is already a mapping key is left out:
    it is decided, not waiting. ``dismissed=true`` lists the dismissed ones
    instead, to restore or map.
    """
    stored = await _latest_oidc_config(session)
    mapped_keys: list[str] = (
        [pair[0] for pair in stored.group_mappings if isinstance(pair, list) and pair]
        if stored is not None and stored.group_mappings is not None
        else []
    )
    people = (
        select(func.count(SeenGroupUser.user_id))
        .where(SeenGroupUser.seen_group_id == SeenGroup.id)
        .correlate(SeenGroup)
        .scalar_subquery()
    )
    stmt = (
        select(SeenGroup, people.label("people"))
        .where(
            SeenGroup.dismissed_at.is_not(None) if dismissed else SeenGroup.dismissed_at.is_(None),
            SeenGroup.name.not_in(mapped_keys) if mapped_keys else true(),
        )
        .order_by(people.desc(), SeenGroup.name)
    )
    if needle := q.strip():
        stmt = stmt.where(_matches(needle, SeenGroup.name))
    total = await count_of(session, stmt)
    rows = (await session.execute(page.apply(stmt))).all()
    issuers = {seen.issuer for seen, _ in rows}
    providers: dict[str, str] = {}
    if issuers:
        for name, issuer in (
            await session.execute(select(IdentityProvider.name, IdentityProvider.issuer))
        ).all():
            providers.setdefault(issuer.rstrip("/"), name)
    listing = page.page(
        [
            SeenGroupResponse(
                id=seen.id,
                name=seen.name,
                issuer=seen.issuer,
                provider=providers.get(seen.issuer.rstrip("/")),
                people=int(count or 0),
                first_seen_at=seen.first_seen_at,
                last_seen_at=seen.last_seen_at,
                dismissed=seen.dismissed_at is not None,
            )
            for seen, count in rows
        ],
        total,
    )
    return SeenGroupPage(
        **listing.model_dump(),
        group_import=settings.oidc.group_import,
        default_group=settings.oidc.default_group,
    )


async def _load_seen_group(seen_id: uuid.UUID, session: AsyncSession) -> SeenGroup:
    seen = (
        await session.execute(select(SeenGroup).where(SeenGroup.id == seen_id))
    ).scalar_one_or_none()
    if seen is None:
        raise NotFoundError(f"No seen group with id {seen_id}.")
    return seen


@router.post("/groups/seen/{seen_id}/map", response_model=SeenGroupImportResponse)
async def map_seen(
    seen_id: uuid.UUID,
    payload: SeenGroupMapRequest,
    admin: AdminUserDep,
    session: SessionDep,
    request: Request,
) -> SeenGroupImportResponse:
    """Decide what an identity provider's group name grants here.

    One endpoint, three answers to that question: ``new_same_name`` creates a
    local group of the same name (source ``oidc``), ``new_named`` creates one
    under another name, ``existing`` maps onto a group that already exists —
    the choice the ``new_*`` targets offer a 409 for. Whichever it is, the
    token's name resolves only through the mapping, so every target appends
    one: a new row on the append-only policy history, built through the same
    carry-forward helper as PUT, so the join answers ride along. Recorded
    carriers are granted now under an every-login provider (existing holders
    skipped, their membership source kept), the seen row goes, and the audit
    names both the target shape and the group.
    """
    return await _map_seen_group(seen_id, payload, admin, session, request)


@router.post(
    "/groups/seen/{seen_id}/import",
    response_model=SeenGroupImportResponse,
    deprecated=True,
)
async def import_seen(
    seen_id: uuid.UUID, admin: AdminUserDep, session: SessionDep, request: Request
) -> SeenGroupImportResponse:
    """Deprecated alias of ``map`` with ``target: "new_same_name"``.

    Kept one release so a console built before the mapping-only rule keeps
    working; remove it once no console calls it. The mapping it appends is
    not an implementation detail: under the rule the new group resolves only
    through it, so the alias is the same decision map makes.
    """
    return await _map_seen_group(
        seen_id, SeenGroupMapRequest(target="new_same_name"), admin, session, request
    )


async def _map_seen_group(
    seen_id: uuid.UUID,
    payload: SeenGroupMapRequest,
    admin: AdminUserDep,
    session: AsyncSession,
    request: Request,
) -> SeenGroupImportResponse:
    """The one implementation behind map (and, for one release, import)."""
    seen = await _load_seen_group(seen_id, session)
    name, issuer = seen.name, seen.issuer
    if payload.target == "existing":
        if payload.group_id is None:
            raise BadRequestError("target 'existing' needs the group to map onto.")
        group = (
            await session.execute(select(Group).where(Group.id == payload.group_id))
        ).scalar_one_or_none()
        if group is None:
            raise NotFoundError(f"No group with id {payload.group_id}.")
    else:
        target_name = seen.name if payload.target == "new_same_name" else payload.name
        if not target_name:
            raise BadRequestError("target 'new_named' needs the name to create.")
        if (
            await session.execute(select(Group.id).where(Group.name == target_name))
        ).scalar_one_or_none() is not None:
            raise ConflictError(
                f"A group named {target_name!r} already exists.", code="group_exists"
            )
        # A mapped-new group starts at the folded default, like a
        # console-created one (ADR 0096, amended).
        group = Group(
            name=target_name,
            source=GroupSource.OIDC,
            **new_group_flags(capability_defaults(request)),
        )
        session.add(group)
        await session.flush()

    stored = await _latest_oidc_config(session)
    # The pairs come from the stored row, never the worker's in-memory
    # policy: the poll lags a save on another worker by up to ten seconds,
    # and a mapping saved in that window must survive this one.
    current: dict[str, str] = {}
    if stored is not None and stored.group_mappings is not None:
        for pair in stored.group_mappings:
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                idp, local = pair
                if isinstance(idp, str) and isinstance(local, str) and idp and local:
                    current[idp] = local
    if name in current:
        raise BadRequestError(
            f"Group {name!r} is already mapped to {current[name]!r}. Unmap it first."
        )
    pairs = [[idp, local] for idp, local in current.items()] + [[name, group.name]]
    row = pending_policy_row(
        stored, {"group_mappings": pairs}, required_groups=None, mappings=pairs
    )
    row.reason = payload.reason.strip()
    row.created_by = admin.id
    session.add(row)

    result = await map_seen_group(session, seen, group)
    await record_event(
        session,
        actor_type=IdentityEventActor.USER,
        actor_user_id=admin.id,
        actor_label=admin.email or "",
        action=IdentityEventAction.GROUP_MAP,
        target_label=name,
        issuer=issuer,
        detail={"target": payload.target, "group": group.name},
    )
    await session.commit()
    await _refresh_policy_resolver(request)
    member_count = (
        await session.execute(
            select(func.count()).select_from(Membership).where(Membership.group_id == group.id)
        )
    ).scalar_one()
    return SeenGroupImportResponse(
        group=_group_admin_response(
            group, member_count=member_count, models=[], search_backend=None
        ),
        members_added=result.members_added,
        applied="now" if result.applied == "now" else "next_login",
    )


@router.post("/groups/seen/{seen_id}/dismiss", status_code=status.HTTP_204_NO_CONTENT)
async def dismiss_seen(seen_id: uuid.UUID, admin: AdminUserDep, session: SessionDep) -> None:
    """Stop listing a name. Sign-ins keep counting it; nothing is created."""
    seen = await _load_seen_group(seen_id, session)
    if seen.dismissed_at is None:
        seen.dismissed_at = utcnow()
        await record_event(
            session,
            actor_type=IdentityEventActor.USER,
            actor_user_id=admin.id,
            actor_label=admin.email or "",
            action=IdentityEventAction.GROUP_DISMISS,
            target_label=seen.name,
            issuer=seen.issuer,
        )
    await session.commit()


@router.post("/groups/seen/{seen_id}/restore", status_code=status.HTTP_204_NO_CONTENT)
async def restore_seen(seen_id: uuid.UUID, admin: AdminUserDep, session: SessionDep) -> None:
    """List a dismissed name again: a dismissal is a decision, not a deletion."""
    seen = await _load_seen_group(seen_id, session)
    if seen.dismissed_at is not None:
        seen.dismissed_at = None
        await record_event(
            session,
            actor_type=IdentityEventActor.USER,
            actor_user_id=admin.id,
            actor_label=admin.email or "",
            action=IdentityEventAction.GROUP_RESTORE,
            target_label=seen.name,
            issuer=seen.issuer,
        )
    await session.commit()


@router.delete("/groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_group(
    group_id: uuid.UUID, admin: AdminUserDep, session: SessionDep, request: Request
) -> None:
    """Delete a group.

    Model access rows die with it (cascade); members lose it, and anyone whose
    default billing group it was falls back to choosing at request time. A
    quota or redaction rule scoped to this group keeps its scope id and goes
    inert — the same trade deleting a user makes (ADR 0048). A group the IdP
    owns is *not* refused here, because refusing cannot stop the IdP from
    recreating it at the next login; the deletion lasts exactly as long as
    nobody from that group signs in, and the dialog says so.
    """
    group = (await session.execute(select(Group).where(Group.id == group_id))).scalar_one_or_none()
    if group is None:
        raise NotFoundError(f"No group with id {group_id}.")
    # ADR 0095: a required group is load-bearing for the join gate — deleting
    # it would fail the gate open for nobody (everyone refused) or strand the
    # policy naming a ghost. Refused until the name leaves the required list.
    # (There is no rename or deactivate endpoint to guard: this is the only
    # group mutation besides membership edits.)
    resolver = getattr(request.app.state, "oidc_policy", None)
    policy = resolver.policy if resolver is not None else None
    if policy is not None and group.name in policy.required_groups:
        raise BadRequestError(
            f"Group '{group.name}' is named in the identity policy's required "
            "groups (join_mode 'group'). Remove it from the required groups first."
        )
    await session.delete(group)
    await session.commit()


@router.patch("/groups/{group_id}", response_model=GroupAdminResponse)
async def update_group(
    group_id: uuid.UUID,
    payload: GroupUpdateRequest,
    admin: AdminUserDep,
    session: SessionDep,
    request: Request,
    settings: SettingsDep,
) -> GroupAdminResponse:
    """Flip a group's capability flags (ADR 0096, amended).

    A flag grants a capability and never withholds one, so the two toggles are
    all an administrator can change about a group in place today — the
    console's Groups page has no other edit surface, and this change is not
    the one that adds one. A capability flip takes effect at the next
    decision: the bearer path reads the group's memberships on every request.
    Switching code_agents *off* is refused while the machine client the
    deployment accepts cannot match it — a restriction whose machine-link
    half could never fire. Granting is always fine.
    """
    group = (await session.execute(select(Group).where(Group.id == group_id))).scalar_one_or_none()
    if group is None:
        raise NotFoundError(f"No group with id {group_id}.")
    fields = payload.model_dump(exclude_unset=True)
    if "code_agents_allowed" in fields or "local_connectors_allowed" in fields:
        _require_chat(settings, "Code agents and local connectors")
    if (
        fields.get("code_agents_allowed") is False
        or fields.get("local_connectors_allowed") is False
    ):
        _refuse_code_agents_off(settings)
    if "code_agents_allowed" in fields:
        group.code_agents_allowed = payload.code_agents_allowed is True
    if "api_keys_allowed" in fields:
        group.api_keys_allowed = payload.api_keys_allowed is True
    if "local_connectors_allowed" in fields:
        group.local_connectors_allowed = payload.local_connectors_allowed is True
    if "byok_allowed" in fields:
        group.byok_allowed = payload.byok_allowed is True
    if "console_allowed" in fields:
        group.console_allowed = payload.console_allowed is True
    await session.commit()
    await session.refresh(group)
    member_count = await session.scalar(
        select(func.count()).select_from(Membership).where(Membership.group_id == group.id)
    )
    rows = (
        await session.execute(
            select(ModelDef.name, ModelDef.is_alias)
            .join(GroupModelAccess, GroupModelAccess.model_id == ModelDef.id)
            .where(GroupModelAccess.group_id == group.id)
            .order_by(ModelDef.name)
        )
    ).all()
    models = [name for (name, _) in rows]
    return _group_admin_response(
        group,
        member_count=member_count or 0,
        models=models,
        aliases=[name for (name, is_alias) in rows if is_alias],
        search_backend=(
            await session.scalar(select(ModelDef.name).where(ModelDef.id == group.search_model_id))
            if group.search_model_id is not None
            else None
        ),
    )


def _refuse_code_agents_off(settings: Settings) -> None:
    """Refuse a change that would switch code_agents off somewhere while the
    machine client cannot match it (ADR 0096, amended).

    A machine token is refused before the gate runs, so the restriction's
    machine-link half could never fire — it fails silently open while the
    panel half still applies, which is the confusion this refuses. Names the
    setting to fix. Granting, and anything about api_keys, never trips it.
    """
    accepted = settings.oidc.accepted_client_list()
    machine = settings.oidc.machine_client_id
    if accepted and machine not in accepted:
        raise BadRequestError(
            "Switching code_agents or local_connectors off needs a machine client the deployment "
            f"accepts: GATEWAY_OIDC__MACHINE_CLIENT_ID={machine!r} names a "
            "client not in GATEWAY_OIDC__ACCEPTED_CLIENTS "
            f"({', '.join(accepted)}), so the restriction could never reach "
            "machine tokens."
        )


@router.post("/groups/capabilities", response_model=GroupCapabilityBulkResponse)
async def bulk_group_capabilities(
    payload: GroupCapabilityBulkRequest,
    admin: AdminUserDep,
    session: SessionDep,
    request: Request,
    settings: SettingsDep,
) -> GroupCapabilityBulkResponse:
    """Turn a capability on or off for every group, in one transaction.

    One write per group and one audit row, all inside the request's
    transaction — never a sequence of commits a crash could halve, with
    half the groups flipped and no record of which. A flip takes effect at
    the next decision: the bearer path reads the group's memberships on
    every request.

    Switching code_agents *off* is refused while the machine client the
    deployment accepts cannot match it — the same state a per-group turn-off
    refuses, because the restriction's machine-link half could never fire.
    Granting is always fine.
    """
    if payload.capability in ("code_agents", "local_connectors"):
        _require_chat(settings, "Code agents and local connectors")
    flag_column = _CAPABILITY_FLAG_COLUMNS[payload.capability]
    if payload.capability in ("code_agents", "local_connectors") and payload.value is False:
        _refuse_code_agents_off(settings)
    result = await session.execute(update(Group).values({flag_column: payload.value}))
    updated = cast(CursorResult[Any], result).rowcount or 0
    await record_event(
        session,
        actor_type=IdentityEventActor.USER,
        actor_user_id=admin.id,
        actor_label=admin.email or "",
        action=IdentityEventAction.GROUP_CAPABILITY_BULK,
        target_label=payload.capability,
        detail={"capability": payload.capability, "value": payload.value, "count": updated},
    )
    await session.commit()
    await _refresh_policy_resolver(request)
    return GroupCapabilityBulkResponse(updated=updated)


async def _load_group_for_membership(group_id: uuid.UUID, session: SessionDep) -> Group:
    """The group a membership change is aimed at.

    This used to refuse an OIDC-sourced group, and the reason it gave was
    sound at the time: "a member added here would vanish at the next sign-in —
    access granted silently, then revoked the same way, with nobody the wiser
    for either". That premise is what ADR 0057 removed. A membership added
    here is recorded as an administrator's (``MembershipSource.MANUAL``) and no
    login touches it, so the refusal now prevents nothing and blocks the thing
    it was protecting: putting somebody into a directory's group when the
    directory does not name them.

    Removal is allowed on any membership for the same reason it always was —
    it takes effect immediately. A membership the directory granted may of
    course come back at that person's next sign-in, which is what the group
    listing's source badge is for.
    """
    group = (await session.execute(select(Group).where(Group.id == group_id))).scalar_one_or_none()
    if group is None:
        raise NotFoundError(f"No group with id {group_id}.")
    return group


@router.get("/groups/{group_id}/members", response_model=Page[UserAdminResponse])
async def list_group_members(
    group_id: uuid.UUID,
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    page: PageDep,
    q: str = "",
) -> Page[UserAdminResponse]:
    """The members of one group, searched by email, name or subject."""
    stmt = (
        select(User)
        .join(Membership, Membership.user_id == User.id)
        .where(Membership.group_id == group_id)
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
    total = await count_of(session, stmt)
    users = (await session.execute(page.apply(stmt))).scalars().all()
    return page.page(
        await _user_responses(
            session, list(users), membership_in=group_id, chat_enabled=settings.chat.enabled
        ),
        total,
    )


@router.post(
    "/groups/{group_id}/members",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def add_group_member(
    group_id: uuid.UUID,
    payload: GroupMemberAddRequest,
    admin: AdminUserDep,
    session: SessionDep,
) -> None:
    group = await _load_group_for_membership(group_id, session)
    user = await session.get(User, payload.user_id)
    if user is None:
        raise NotFoundError(f"No user with id {payload.user_id}.")

    existing = await session.execute(
        select(Membership).where(Membership.group_id == group_id, Membership.user_id == user.id)
    )
    if existing.scalar_one_or_none() is not None:
        raise BadRequestError(
            f"{user.email or user.subject} is already a member of {group.name!r}."
        )

    # A user's first group becomes their default billing group, mirroring the
    # same rule in provision_user (ADR 0057) and create_user — extended here to
    # the one path that lacked it. Read before `session.add` below: `user.memberships`
    # is `lazy="selectin"` and was loaded before this membership existed, so it
    # still answers "did they have any group before this one" even though the
    # new row is about to be added in the same session (ADR 0057's stale-collection
    # trap, sidestepped rather than hit).
    is_first_group = user.default_billing_group_id is None and not user.memberships

    # An administrator's grant, and recorded as one: no login will undo it,
    # even for a user the directory manages (ADR 0057).
    session.add(Membership(user_id=user.id, group_id=group.id, source=MembershipSource.MANUAL))
    if is_first_group:
        user.default_billing_group_id = group.id
    await session.commit()


@router.delete(
    "/groups/{group_id}/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_group_member(
    group_id: uuid.UUID, user_id: uuid.UUID, admin: AdminUserDep, session: SessionDep
) -> None:
    group = await _load_group_for_membership(group_id, session)
    user = await session.get(User, user_id)
    if user is None:
        raise NotFoundError(f"No user with id {user_id}.")

    membership = (
        await session.execute(
            select(Membership).where(Membership.group_id == group_id, Membership.user_id == user.id)
        )
    ).scalar_one_or_none()
    if membership is None:
        raise NotFoundError(f"{user.email or user.subject} is not a member of {group.name!r}.")

    await session.delete(membership)
    # The default billing group is a promise to bill somewhere the user
    # belongs; a removed membership revokes the promise, and the login path's
    # own rule (clear first, adopt-after) is applied by hand here.
    if user.default_billing_group_id == group_id:
        user.default_billing_group_id = None
    await session.commit()


async def _lock_group(session: AsyncSession, group_id: uuid.UUID) -> Group | None:
    """The group's row, locked until commit, as it is now.

    Everything that reads or changes a group's search choice or its grants takes
    this lock first, so no two of them interleave. ``populate_existing`` because
    an administrator who belongs to the group already has it loaded, and the
    locking select would otherwise hand back that older copy.
    """
    stmt = (
        select(Group)
        .where(Group.id == group_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def _add_group_grant(
    session: AsyncSession, admin: User, group: Group, model: ModelDef
) -> None:
    """Grant ``model`` to ``group`` and audit it; nothing when already granted.

    The caller commits, so the grant and whatever else it does land together.
    """
    existing = await session.execute(
        select(GroupModelAccess).where(
            GroupModelAccess.group_id == group.id,
            GroupModelAccess.model_id == model.id,
        )
    )
    if existing.scalar_one_or_none() is not None:
        return
    session.add(GroupModelAccess(group_id=group.id, model_id=model.id))
    record_audit(
        session,
        admin,
        "grant.group.add",
        "grant",
        f"{group.id}:{model.id}",
        f"{group.name} -> {model.name}",
        after={"group": group.name, "model": model.name},
    )


async def _remove_group_grant(
    session: AsyncSession, admin: User, group_id: uuid.UUID, model_id: uuid.UUID
) -> None:
    """Remove a group's grant of a model and audit it; nothing when there is none."""
    removed = await session.execute(
        delete(GroupModelAccess).where(
            GroupModelAccess.group_id == group_id,
            GroupModelAccess.model_id == model_id,
        )
    )
    if not removed.rowcount:  # type: ignore[attr-defined]
        return
    group_name = await session.scalar(select(Group.name).where(Group.id == group_id))
    model_name = await session.scalar(select(ModelDef.name).where(ModelDef.id == model_id))
    record_audit(
        session,
        admin,
        "grant.group.remove",
        "grant",
        f"{group_id}:{model_id}",
        f"{group_name} -> {model_name}",
        before={"group": group_name, "model": model_name},
    )


@router.put(
    "/groups/{group_id}/models/{model_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def grant_model_access(
    group_id: uuid.UUID, model_id: uuid.UUID, admin: AdminUserDep, session: SessionDep
) -> None:
    """Let a group use a model. Idempotent."""
    group = await _lock_group(session, group_id)
    if group is None:
        raise NotFoundError(f"No group with id {group_id}.")
    granted = await _load_model(session, model_id, grantable=True)
    await _add_group_grant(session, admin, group, granted)
    await session.commit()


@router.delete(
    "/groups/{group_id}/models/{model_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def revoke_model_access(
    group_id: uuid.UUID, model_id: uuid.UUID, admin: AdminUserDep, session: SessionDep
) -> None:
    """Take the model away from a group. Idempotent, and immediate."""
    # A group's default search backend cannot lose its grant quietly: the
    # group's unified searches would start 404ing with no administrator action
    # recording why. The choice is changed where it is made, and changing it
    # removes the grant.
    group = await _lock_group(session, group_id)
    if group is not None and group.search_model_id == model_id:
        raise ConflictError(
            f"Group {group.name!r} searches with this backend. Choose another "
            "backend or Off for the group on Web search before revoking access.",
        )
    await _remove_group_grant(session, admin, group_id, model_id)
    await session.commit()


@router.put("/groups/{group_id}/search-backend", status_code=status.HTTP_204_NO_CONTENT)
async def set_group_search_backend(
    group_id: uuid.UUID,
    payload: GroupSearchBackendRequest,
    admin: AdminUserDep,
    session: SessionDep,
) -> None:
    """Choose the search backend a group searches with, or switch it off.

    One choice, not two settings (ADR 0136, amendment): choosing a backend
    also grants it to the group, and the backend it replaces loses the group's
    grant, so a group that changes vendor does not keep spending on the old one.
    Off removes the previous default's grant too. Every other grant the group
    holds is left alone: those are for programs that name a backend themselves.
    """
    group = await _lock_group(session, group_id)
    if group is None:
        raise NotFoundError(f"No group with id {group_id}.")
    model: ModelDef | None = None
    if payload.model_id is not None:
        model = await _load_model(session, payload.model_id, grantable=True)
        if model.kind != ModelKind.SEARCH:
            raise BadRequestError(
                f"{model.name!r} is a {model.kind.value} model, not a search backend.",
                code="wrong_model_kind",
            )

    previous = group.search_model_id
    chosen = model.id if model is not None else None
    if previous != chosen:
        previous_name = (
            await session.scalar(select(ModelDef.name).where(ModelDef.id == previous))
            if previous is not None
            else None
        )
        if previous is not None:
            await _remove_group_grant(session, admin, group.id, previous)
        group.search_model_id = chosen
        record_audit(
            session,
            admin,
            "group.update",
            "group",
            group.id,
            group.name,
            before={"search_backend": previous_name},
            after={"search_backend": model.name if model is not None else None},
        )
    # Also when the choice did not change: a default whose grant went missing
    # is healed by choosing it again.
    if model is not None:
        await _add_group_grant(session, admin, group, model)
    await session.commit()


@router.put("/users/{user_id}/models/{model_id}", status_code=status.HTTP_204_NO_CONTENT)
async def grant_user_model_access(
    user_id: uuid.UUID, model_id: uuid.UUID, admin: AdminUserDep, session: SessionDep
) -> None:
    """Let one person use a model, over and above their groups. Idempotent.

    Access is the **union** of group and personal grants (ADR 0027), so this adds
    and never subtracts: it cannot be used to take away something a group grants.
    """
    user = (await session.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None:
        raise NotFoundError(f"No user with id {user_id}.")
    granted = await _load_model(session, model_id, grantable=True)

    existing = (
        await session.execute(
            select(UserModelAccess).where(
                UserModelAccess.user_id == user_id,
                UserModelAccess.model_id == model_id,
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        session.add(UserModelAccess(user_id=user_id, model_id=model_id))
        record_audit(
            session,
            admin,
            "grant.user.add",
            "grant",
            f"{user_id}:{model_id}",
            f"{user.email or user.id} -> {granted.name}",
            after={"user": user.email or str(user.id), "model": granted.name},
        )
        await session.commit()


@router.delete("/users/{user_id}/models/{model_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_user_model_access(
    user_id: uuid.UUID, model_id: uuid.UUID, admin: AdminUserDep, session: SessionDep
) -> None:
    """Remove a personal grant. Idempotent.

    The person may still reach the model through a group: this removes the
    personal grant only, because there is no such thing as a denial here.
    """
    removed = await session.execute(
        delete(UserModelAccess).where(
            UserModelAccess.user_id == user_id,
            UserModelAccess.model_id == model_id,
        )
    )
    if removed.rowcount:  # type: ignore[attr-defined]
        user_label = (
            await session.execute(select(User.email).where(User.id == user_id))
        ).scalar_one_or_none() or str(user_id)
        model_name = (
            await session.execute(select(ModelDef.name).where(ModelDef.id == model_id))
        ).scalar_one_or_none()
        record_audit(
            session,
            admin,
            "grant.user.remove",
            "grant",
            f"{user_id}:{model_id}",
            f"{user_label} -> {model_name}",
            before={"user": user_label, "model": model_name},
        )
    await session.commit()
