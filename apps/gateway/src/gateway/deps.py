"""Request-scoped dependencies: authentication and shared services."""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Any

from fastapi import Depends, Request
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from gateway import metrics
from gateway.accounting import TokenEstimator
from gateway.capabilities import (
    Capabilities,
    default_flags,
    effective_capabilities,
    holds_byok,
    holds_console,
)
from gateway.catalogue import Catalogue
from gateway.catalogue_state import CatalogueState
from gateway.config import Settings
from gateway.db import release_connection
from gateway.errors import (
    AgentsNotAllowedError,
    ApiKeysNotAllowedError,
    AuthenticationError,
    ConsoleNotAllowedError,
    OutsideAccessGroupsError,
    PermissionError_,
)
from gateway.identity_registry import list_providers
from gateway.introspection import (
    Candidate,
    IntrospectionCache,
    credentials_for,
    introspect,
    public_clients_for,
)
from gateway.join_gate import holds_required_group, provider_label, refusal_text
from gateway.models import ApiKey, Group, GroupSync, User
from gateway.oidc import OIDCClient, OIDCError, sync_user_from_claims
from gateway.oidc_policy import OIDCPolicy
from gateway.providers import ProviderRegistry
from gateway.quota import QuotaEngine, QuotaSubject
from gateway.redaction import Redactor
from gateway.secrets import SecretBox
from gateway.security import (
    extract_prefix,
    looks_like_jwt,
    parse_authorization_header,
    verify_api_key,
)
from gateway.types import utcnow

logger = logging.getLogger(__name__)

# last_used_at is a convenience for humans auditing keys, not part of any
# decision, so it is written at most this often to avoid a write per request.
_LAST_USED_RESOLUTION = timedelta(seconds=60)


@dataclass(slots=True)
class Principal:
    """An authenticated caller and the group its usage is billed to.

    ``billing_group`` is ``None`` for exactly one kind of caller: a user who holds
    the bring-your-own-key capability and has no billing group that resolves
    (none set, the default disabled, or no longer a member). Their own private
    models bill nothing, so a group is not needed to use them; every deployment
    model still needs one, and asks for it through :meth:`require_billing_group`,
    which refuses with the very sentence :func:`resolve_billing_group` would
    have refused the request with at authentication. Anyone else without a group
    is still refused at authentication, as before.
    """

    user: User
    billing_group: Group | None
    api_key: ApiKey | None = None
    #: Why ``billing_group`` is ``None``: the refusal a deployment model gets.
    billing_refusal: str | None = None

    def require_billing_group(self) -> Group:
        """The group that pays for a deployment model, or the refusal that applies."""
        if self.billing_group is None:
            raise PermissionError_(
                self.billing_refusal
                or "No billing group is set for this key or user. Set a default billing "
                "group in the management API before making requests."
            )
        return self.billing_group

    @property
    def quota_subject(self) -> QuotaSubject:
        # The key counts too: a rule scoped to an API key (an administrator's, or one
        # a user set on their own key, ADR 0148) matches only when the subject names it.
        return QuotaSubject(
            user_id=self.user.id,
            group_id=self.require_billing_group().id,
            api_key_id=self.api_key.id if self.api_key is not None else None,
        )


@dataclass(slots=True)
class AuthenticatedCaller:
    """A caller identified, and nothing more (ADR 0093 to-do item 2).

    ``Principal`` always carries a billing group because every metered
    ``/v1`` route needs one to charge and is right to refuse a caller who has
    none. ``/v1/me`` and ``/v1/me/identities`` answer "who is this" — a
    question a bundled-Authelia user with no membership at all can still
    ask, and answering it must not run into the same refusal a chat
    completion would. Kept as its own type rather than making
    ``Principal.billing_group`` optional: every other consumer of
    ``Principal`` (quotas, accounting, redaction scoping, ``x-bill-to``)
    reads that field assuming it resolved, and Optional-ing it there would
    trade one clear refusal for a null check scattered through all of them.
    """

    user: User
    api_key: ApiKey | None = None
    #: Same pin-or-default resolution as `Principal.billing_group`, just
    #: never refused: null for a caller with nothing billable, where
    #: `resolve_billing_group` would have raised instead.
    billing_group: Group | None = None


def get_settings_dep(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_oidc_policy(request: Request) -> OIDCPolicy:
    """The identity policy in force on this worker (ADR 0048).

    Read off ``app.state`` rather than re-derived: the resolver owns the poll,
    and the login path must agree with what the admin screen reports.
    """
    policy = request.app.state.oidc_policy.policy
    assert isinstance(policy, OIDCPolicy)
    return policy


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """A session for the lifetime of one request.

    It is closed only once the response has been sent, a streamed one included.
    A route that waits on anything but the database, or opens a second session,
    calls `gateway.db.release_connection` first.
    """
    factory = request.app.state.session_factory
    async with factory() as session:
        yield session


def get_quota_engine(request: Request) -> QuotaEngine:
    engine: QuotaEngine = request.app.state.quota_engine
    return engine


def get_redactor(request: Request) -> Redactor:
    redactor: Redactor = request.app.state.redactor
    return redactor


def get_control_http(request: Request) -> Any:
    """The control-plane HTTP client, with a finite read timeout.

    Distinct from the upstream client, which has ``read=None`` so long streams
    survive. Anything that is not a model stream — OIDC discovery, fetching a
    provider catalogue — must use this one, or a hung dependency hangs the request
    forever.
    """
    return request.app.state.control_http


def get_byok_http(request: Request) -> Any:
    """The control-plane client for a **private** provider: guarded (netguard.py)."""
    return request.app.state.byok_http


def get_secrets(request: Request) -> SecretBox:
    """The box that encrypts provider credentials at rest (ADR 0027)."""
    secrets: SecretBox = request.app.state.secrets
    return secrets


def get_providers(request: Request) -> ProviderRegistry:
    """The per-provider upstream clients.

    Replaces the single shared upstream: which endpoint a request reaches now
    depends on the model it named (ADR 0027).
    """
    registry: ProviderRegistry = request.app.state.providers
    return registry


def get_catalogue(request: Request) -> Catalogue:
    """The provider catalogue read at startup (backlog P4)."""
    catalogue: Catalogue = request.app.state.catalogue
    return catalogue


def get_catalogue_state(request: Request) -> CatalogueState:
    state: CatalogueState = request.app.state.catalogue_state
    return state


def get_estimator(request: Request) -> TokenEstimator:
    estimator: TokenEstimator = request.app.state.token_estimator
    return estimator


class _NoSuchKey(AuthenticationError):
    """No key here has this credential's prefix — the one case in which a
    non-JWT credential may be an IdP's opaque access token instead.

    Same message as every other key failure, so nothing a caller sees
    changes; only the bearer fallback (:func:`_may_be_opaque_token`)
    tells it apart. A credential that *does* match a stored prefix is ours
    and is never sent to an identity provider, wrong or not.
    """


async def resolve_api_key(session: AsyncSession, secret: str) -> ApiKey:
    """Look up and verify a presented key.

    Every failure path raises the same error with the same message: distinguishing
    "no such key" from "revoked key" from "wrong key" would tell an attacker which
    of their guesses was structurally correct.
    """
    prefix = extract_prefix(secret)
    if prefix is None:
        raise _NoSuchKey("Invalid API key provided.")

    # `joinedload` for the two many-to-one relations, not `selectinload`.
    #
    # This runs on every single request, so its round trips are multiplied by
    # everything the gateway does. `selectinload` issues one SELECT per
    # relation — four in total here — where a join fetches the key, its user and
    # its billing group in one. Memberships stay `selectinload` because they are
    # to-many: joining them would multiply the key row by the membership count
    # and make the result set quadratic in a user's group count.
    #
    # Measured: four selects to authenticate became two. See
    # apps/gateway/tests/test_query_counts.py, which pins it.
    stmt = (
        select(ApiKey)
        .where(ApiKey.prefix == prefix)
        .options(
            joinedload(ApiKey.user).selectinload(User.memberships),
            joinedload(ApiKey.billing_group),
        )
    )
    api_key = (await session.execute(stmt)).scalar_one_or_none()
    if api_key is None:
        raise _NoSuchKey("Invalid API key provided.")

    if not verify_api_key(secret, api_key.key_hash):
        raise AuthenticationError("Invalid API key provided.")

    if not api_key.is_usable():
        raise AuthenticationError("Invalid API key provided.")

    if not api_key.user.is_active:
        raise AuthenticationError("Invalid API key provided.")

    return api_key


def _refuse_key_outside_groups(request: Request, user: User) -> None:
    """ADR 0095: an API key's owner meets the group gate too.

    The key resolved with the owner's memberships already loaded
    (`selectinload`, groups joined), so this costs no query and writes
    nothing — the same no-write, no-audit rule as the bearer path. Without
    claims only the admin flag can exempt; refused with 403, never the 401
    that would make Cerea revoke the machine permanently.
    """
    resolver = getattr(request.app.state, "oidc_policy", None)
    policy = resolver.policy if resolver is not None else None
    if (
        policy is not None
        and policy.join_mode == "group"
        and user.is_active
        and not user.is_admin
        and not holds_required_group(user, frozenset(policy.required_groups))
    ):
        raise OutsideAccessGroupsError(refusal_text("group_lost", email=None, provider=""))


def _refuse_key_without_api_keys(user: User) -> None:
    """ADR 0096: an API key from a person without the api_keys capability.

    Refused, never deleted — the key stops working until a group flag
    restores its owner's capability, and comes back the moment it does, so
    a temporary loss is not a re-mint. Reads the memberships the key's
    resolution already loaded, so it costs no query and writes nothing.
    """
    if not effective_capabilities(user).api_keys:
        raise ApiKeysNotAllowedError(
            "This account may not use API keys on this deployment. Ask an "
            "administrator to grant the capability."
        )


def capability_defaults(request: Request) -> Capabilities:
    """The flags a newly created group carries (ADR 0096, amended): the
    folded default off the worker's policy, so creation costs no query. The
    row's answer wins when it names one, else the environment baseline, else
    on — a deployment that never decides creates groups exactly as usable
    as before."""
    resolver = getattr(request.app.state, "oidc_policy", None)
    policy = resolver.policy if resolver is not None else None
    return default_flags(policy)


def _refuse_machine_without_code_agents(
    request: Request, claims: dict[str, Any], user: User
) -> None:
    """ADR 0096: a machine-client token from a person without the code_agents
    capability is refused (only when `GATEWAY_CHAT__ENABLED`) on every `/v1`
    route — `/v1/me` included — unless the person holds local_connectors,
    which admits the machine client to `/v1/me` alone (a connectors-only machine; no model access).

    Matched on the token's `azp`/`client_id` exactly as the accepted-clients
    check does, against the configured machine client (``opencode-enrollment``
    by default, ``GATEWAY_OIDC__MACHINE_CLIENT_ID``). Chat-client tokens are
    untouched. Refused with 403, never 401: the token is valid and the loss is
    one a group flag restores, so a 401 would make Cerea's machine
    revalidation revoke the device permanently. No audit write — the bearer
    path stays write-free, like the join gate. On `/v1/me` the body still
    carries `capabilities`, so Cerea can tell why.
    """
    settings: Settings = request.app.state.settings
    if not settings.chat.enabled:
        # No chat to pair a machine with (standalone Pystino): code agents and
        # local connectors are not capabilities here, so nothing gates on
        # them. Simpler and safer than half-keeping a restriction the console
        # cannot show or change.
        return
    machine_client = settings.oidc.machine_client_id
    if not machine_client:
        return
    client = claims.get("azp") or claims.get("client_id")
    if client != machine_client:
        return
    capabilities = effective_capabilities(user)
    on_me = request.url.path.rstrip("/") == "/v1/me"
    if capabilities.code_agents:
        return
    # Local connectors (Cerea ADR 0102): a connectors-only machine signs in
    # with this same client but must never reach a model. It may identify
    # itself (`/v1/me`, which tells Cerea which capability it holds); every
    # other `/v1` route stays refused, exactly as for a person with neither.
    if capabilities.local_connectors and on_me:
        return
    extra_payload = None
    if on_me:
        extra_payload = {
            "capabilities": {
                "code_agents": capabilities.code_agents,
                "api_keys": capabilities.api_keys,
                "local_connectors": capabilities.local_connectors,
            }
        }
    raise AgentsNotAllowedError(
        "This account may not use coding agents on this deployment. Ask an "
        "administrator to grant the capability.",
        extra_payload=extra_payload,
    )


def resolve_billing_group(user: User, *, pinned: Group | None = None) -> Group:
    """Decide which group pays, and check the caller may still charge it.

    A key may pin a group; a bearer caller may ask for one per request with the
    ``x-bill-to`` header. Otherwise the user's current default applies. Every
    route through here re-checks membership rather than trusting it from when
    the key was minted or the token issued, so leaving a group immediately stops
    you billing it — which is also what makes the header safe to honour.

    Note what the header is *not*: a new capability. It can only name a group
    the caller is a member of right now, and any such group could already be
    billed by changing the default through ``PUT /api/me/default-billing-group``.
    It removes a round trip through the management API, nothing more. That is
    the whole security argument, and it rests on the membership check below
    rather than on anything the caller is trusted about.
    """
    group = pinned or user.default_billing_group

    if group is None:
        raise PermissionError_(
            "No billing group is set for this key or user. Set a default billing "
            "group in the management API before making requests."
        )

    if not group.is_active:
        raise PermissionError_(f"Billing group {group.name!r} is disabled.")

    if group.id not in user.group_ids():
        raise PermissionError_(f"You are not a member of billing group {group.name!r}.")

    return group


def resolve_billing_group_or_none(user: User, *, pinned: Group | None = None) -> Group | None:
    """Like :func:`resolve_billing_group`, but reports rather than refuses.

    ``/v1/me`` and ``/v1/me/identities`` (ADR 0093 to-do item 2) authenticate
    a caller with nothing billable at all and must still answer 200 — this
    is the same pin-or-default resolution, minus the raise, so a pinned
    ``x-bill-to`` group still reports back exactly as it would for a metered
    route (see ``test_v1_me.py``'s ``test_it_reports_the_group_the_request_chose``),
    and only the "nothing resolved" case turns into ``None`` instead of a 403.
    """
    group = pinned or user.default_billing_group
    if group is None or not group.is_active or group.id not in user.group_ids():
        return None
    return group


def principal_for(user: User, *, pinned: Group | None, api_key: ApiKey | None = None) -> Principal:
    """The ``/v1`` principal for an authenticated user, billing group resolved.

    A user with no billing group that resolves is refused here, exactly as
    :func:`resolve_billing_group` always did, **unless** they hold the
    bring-your-own-key capability: their own models bill nothing and need no
    group, so they authenticate with ``billing_group=None`` and a deployment
    model's request is refused later, at the point it needs the group, with the
    same sentence (:meth:`Principal.require_billing_group`).
    """
    try:
        group = resolve_billing_group(user, pinned=pinned)
    except PermissionError_ as exc:
        if not holds_byok(user):
            raise
        metrics.observe_caller(user.id, api_key.id if api_key else None)
        return Principal(
            user=user, billing_group=None, api_key=api_key, billing_refusal=exc.message
        )
    metrics.observe_caller(user.id, api_key.id if api_key else None)
    return Principal(user=user, billing_group=group, api_key=api_key)


async def _touch_last_used(session: AsyncSession, api_key: ApiKey) -> None:
    now = utcnow()
    if api_key.last_used_at is not None and now - api_key.last_used_at < _LAST_USED_RESOLUTION:
        return
    try:
        await session.execute(
            update(ApiKey).where(ApiKey.id == api_key.id).values(last_used_at=now)
        )
        await session.commit()
        api_key.last_used_at = now
    except Exception:
        # Never fail a request over bookkeeping.
        await session.rollback()
        logger.debug("could not update last_used_at", exc_info=True)


# Lowercase and with no vendor segment, matching `x-filename` and
# `x-request-id`, the two request headers this gateway already defines. The
# deliberate contrast is HuggingFace's `X-HF-Bill-To`, which chat-ui sends
# today: a client that had to name a product in order to say "bill this to that
# account" is a client welded to one server. The concept is not vendor-specific
# and neither is the spelling, so a second gateway could honour it unchanged.
BILL_TO_HEADER = "x-bill-to"


def requested_billing_group(request: Request) -> str | None:
    """The group this request asks to be billed to, if it asked.

    A name, not an id: the caller is a person's browser choosing from a list of
    group names, and ids appear nowhere in that conversation.
    """
    value = request.headers.get(BILL_TO_HEADER)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _pin_from_header(user: User, requested: str) -> Group:
    """Resolve a requested group name against this user's effective memberships.

    Resolved from the memberships rather than by querying groups by name, which
    is not an optimisation: a name that exists but is not one of this user's
    groups must be indistinguishable from a name that does not exist, or the
    header becomes a way to enumerate the deployment's groups.
    """
    for membership in user.memberships:
        group = membership.group
        if group is not None and group.name == requested:
            return group
    raise PermissionError_(f"You are not a member of billing group {requested!r}.")


async def get_principal(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Principal:
    """Authenticate a ``/v1`` caller via API key."""
    secret = parse_authorization_header(request.headers.get("authorization"))
    if not secret:
        # Some clients send the key in this header instead.
        secret = request.headers.get("api-key")
    if not secret:
        raise AuthenticationError(
            "You didn't provide an API key. Supply it in an Authorization header: "
            "'Authorization: Bearer <key>'."
        )

    if looks_like_jwt(secret):
        return await _bearer_principal(request, session, secret)

    try:
        api_key = await resolve_api_key(session, secret)
    except _NoSuchKey:
        if not _may_be_opaque_token(request, secret):
            raise
        return await _bearer_principal(request, session, secret)
    requested = requested_billing_group(request)
    if requested is not None and api_key.is_issued_key:
        # Refused, not ignored, and refused for *every* issued key rather than
        # only a pinned one. A key already carries its answer — the group it
        # pins, or the user's default at request time — and that is a property
        # of the credential an administrator issued. Letting a request override
        # it is a separate decision with its own blast radius, and it is not
        # the one being made here.
        #
        # Ignoring the header instead was the alternative and is worse: a caller
        # who asked to bill one group and was quietly billed another finds out
        # from an invoice.
        #
        # A *minted* credential is the other kind of row in that table and the
        # reason this is a property, not a shape test: the house IdP's access
        # tokens are opaque gwa keys stored exactly here (`routers/idp.py`),
        # so "authenticated with an OIDC token" and "authenticated with an API
        # key" cannot be told apart by looking at the bearer. They are told
        # apart by provenance — a minted credential is the proof of who is
        # calling and steers like the JWT it stands in for (same membership
        # check, below); a standing key bills what it was issued with.
        raise PermissionError_(
            "'x-bill-to' applies to callers authenticated with an OIDC token. An issued "
            "API key bills the group it pins, or your default; mint a key for the group "
            "you mean, or change your default billing group."
        )
    # Annotated because mypy reads the variable's type from the first branch:
    # a standing key may pin nothing (`billing_group` is nullable), and
    # `resolve_billing_group` takes None as "fall back to the default". Found
    # while verifying the Jina backend against a cold mypy cache — the live
    # checkout's warm one had been answering green.
    pinned: Group | None
    if requested is not None:
        pinned = _pin_from_header(api_key.user, requested)
    else:
        pinned = api_key.billing_group
    _refuse_key_outside_groups(request, api_key.user)
    _refuse_key_without_api_keys(api_key.user)
    principal = principal_for(api_key.user, pinned=pinned, api_key=api_key)
    await _touch_last_used(session, api_key)
    return principal


async def get_optional_principal(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Principal | None:
    """Authenticate a ``/v1`` caller if it presented a credential; ``None`` if not.

    Exists for the one route that stays reachable with no credential at all —
    ``GET /v1/models`` (ADR 0081) — so an anonymous client can see the catalogue
    before it has a key. Everywhere else keeps using :func:`get_principal`, which
    refuses a missing credential outright. A credential that *is* presented and
    does not check out still 401s here, by falling through to the same function:
    presenting a bad key is not the same as presenting none, and silently
    downgrading a rejected key to "anonymous" would hide the failure from a
    caller who thinks they are authenticated.
    """
    secret = parse_authorization_header(request.headers.get("authorization"))
    if not secret:
        secret = request.headers.get("api-key")
    if not secret:
        return None
    return await get_principal(request, session)


def _may_be_opaque_token(request: Request, secret: str) -> bool:
    """May a credential that is neither a JWT nor a stored key be an IdP's
    opaque access token, worth asking the provider about?

    Not when this deployment accepts no access tokens at all, and not when it
    carries this deployment's key prefix: a mistyped key of ours is still a
    key of ours, and it is not sent to an identity provider.
    """
    settings: Settings = request.app.state.settings
    if not settings.oidc.access_token_audience:
        return False
    return not secret.startswith(f"{settings.api_key_prefix}_")


@dataclass(slots=True)
class BearerValidation:
    """A bearer token the gateway has validated, and who vouched for it."""

    claims: dict[str, Any]
    client: OIDCClient
    #: A `ProviderRecord`. `Any`, as `_bearer_client` has always returned it,
    #: because `oidc.sign_in` is annotated with the `IdentityProvider` row
    #: while both sign-in doors hand it a record; that mismatch predates this
    #: and is not this change's to fix.
    record: Any
    #: True when the token was opaque and introspected: `claims` then already
    #: include userinfo, fetched with the token, so callers need not fetch it
    #: again.
    introspected: bool = False


def _introspection_cache(request: Request) -> IntrospectionCache:
    cache: IntrospectionCache | None = getattr(request.app.state, "introspection_cache", None)
    if cache is None:
        cache = IntrospectionCache()
        request.app.state.introspection_cache = cache
    return cache


async def validate_bearer_token(
    request: Request, session: AsyncSession, token: str
) -> BearerValidation:
    """Validate an OIDC access token, JWT or opaque; raise ``OIDCError`` with
    the reason.

    A JWT is routed by its unverified `iss` and verified against that
    provider's keys, as it always was. Anything else is an opaque token
    (GitLab's are) and only its issuer can vouch for it: see
    ``gateway.introspection`` for how the provider is chosen and bound. Both
    branches end in claims of one shape, `iss`/`sub`/`azp`, so the
    `ACCEPTED_CLIENTS`, chat-client and user-sync steps after this do not
    know which kind arrived.

    The reason in the error is for the log only; callers answer one word.
    """
    if looks_like_jwt(token):
        client, record = await _bearer_client(request, session, token)
        if client is None or record is None:
            raise OIDCError("the token's issuer is not an enabled identity provider here")
        # Validating may fetch the provider's keys, and a caller of this may
        # fetch userinfo.
        await release_connection(session)
        return BearerValidation(await client.validate_access_token(token), client, record)

    settings: Settings = request.app.state.settings
    if not settings.oidc.access_token_audience:
        raise OIDCError(
            "access tokens are not accepted: GATEWAY_OIDC__ACCESS_TOKEN_AUDIENCE is empty"
        )
    registry = getattr(request.app.state, "oidc_providers", None)
    if registry is None:
        raise OIDCError("not a JWT, and no identity provider is configured")
    records = await list_providers(session, settings, registry._secrets, enabled_only=True)
    # The provider is asked over HTTP next, and may be slow to answer.
    await release_connection(session)
    # The environment's provider first: it is where the chat signs in, so
    # the likeliest issuer, and the one whose introspection sees the token
    # first.
    env_issuer = settings.oidc.issuer.rstrip("/")
    records.sort(key=lambda r: r.issuer.rstrip("/") != env_issuer)
    origin = str(request.base_url).rstrip("/")
    candidates = [
        Candidate(
            r,
            registry.client_for(r, origin),
            credentials_for(r, settings),
            public_clients_for(r, settings),
        )
        for r in records
    ]
    record, client, claims = await introspect(token, candidates, _introspection_cache(request))
    # The one check `validate_access_token` makes that introspection does
    # not: the client the token was issued to (`client_id` → `azp`) must be
    # one this deployment accepts. There is no audience to test: an opaque
    # token names none, and what stands in for it is that the provider
    # vouched for the token to a client registered for this deployment.
    client._check_accepted_client(claims)
    return BearerValidation(claims, client, record, introspected=True)


async def _authenticate_bearer_user(request: Request, session: AsyncSession, token: str) -> User:
    """Validate an OIDC access token and return the synced user.

    Split out of ``_bearer_principal`` (ADR 0093 to-do item 2) so
    ``get_authenticated_caller`` can share every step of this — signature,
    issuer routing, the sync that reconciles memberships — without also
    resolving a billing group, which ``/v1/me`` must not require.
    """
    settings: Settings = request.app.state.settings
    if not settings.oidc.access_token_audience:
        # Deliberately the same message a bad key gets. A deployment that does
        # not accept tokens should not confirm to a prober that it has an
        # identity provider at all.
        logger.warning(
            "access token rejected: GATEWAY_OIDC__ACCESS_TOKEN_AUDIENCE is empty, "
            "so no access token is accepted on /v1"
        )
        raise AuthenticationError("Invalid API key provided.")

    try:
        # Several providers may be configured (ADR 0051). A JWT's unverified
        # `iss` picks which one verifies — routing, not trusting: the
        # signature check against the chosen provider's keys is what decides
        # anything. An opaque token is introspected instead.
        validated = await validate_bearer_token(request, session, token)
        claims, provider = validated.claims, validated.record
        # The same policy gate the browser login answers to (ADR 0048), folded
        # with this provider's own group claim — the mappings are the global
        # policy's alone now (ADR 0093 §3.4), so there is nothing of the
        # provider's left to fold in for them.
        resolver = getattr(request.app.state, "oidc_policy", None)
        policy = resolver.policy if resolver is not None else None
        from dataclasses import replace as _dc_replace

        if policy is not None and provider is not None:
            policy = _dc_replace(policy, groups_claim=provider.groups_claim)
        user = await sync_user_from_claims(
            session,
            claims=claims,
            settings=settings.oidc,
            policy=policy,
            # Free: `_bearer_client` already resolved the row to check the
            # signature, so honouring its group policy here costs no query.
            # Without it this path would reconcile on every request for a
            # provider the operator set to leave groups alone.
            group_sync=provider.group_sync if provider is not None else GroupSync.EVERY_LOGIN,
            group_source=provider.group_source if provider is not None else "claim",
            group_mappings=policy.group_mappings if policy is not None else None,
            idp_label=provider_label(provider.kind) if provider is not None else None,
        )
    except OIDCError as exc:
        # Logged in full, returned as one word: the reason a token failed is
        # a map of the validator for anyone holding a forged one. WARNING, not
        # INFO: the audience-mismatch case (a client with no audience mapper
        # naming this gateway) fails every chat login with nothing but this
        # line to say why, and it must be visible without log-level hunting.
        logger.warning("access token rejected: %s", exc)
        raise AuthenticationError("Invalid API key provided.") from exc

    if not user.is_active:
        logger.warning("access token rejected: account %s is disabled", user.id)
        raise AuthenticationError("Invalid API key provided.")

    # Commit the identity sync before the gate below: a refused machine token
    # must not re-provision on every request — the steady-state path is
    # write-free, and the sync is identity reconciliation, not the audit the
    # gate is asked to skip.
    await session.commit()
    _refuse_machine_without_code_agents(request, claims, user)

    return user


async def _bearer_principal(request: Request, session: AsyncSession, token: str) -> Principal:
    """Authenticate a ``/v1`` caller holding an OIDC access token.

    Reached for a credential shaped like a JWT, so an API key never pays for
    the signature work, or for a non-JWT that is no key of ours (an IdP's
    opaque token, introspected; see :func:`validate_bearer_token`).

    The resulting principal is indistinguishable from a key-authenticated one
    apart from ``api_key`` being None, which is the point: quotas, model access,
    redaction scoping and the ledger all read the user and the group, and none of
    them needs to know which credential arrived.
    """
    user = await _authenticate_bearer_user(request, session, token)

    # The per-request choice (ADR 0061). Resolved after the sync above, so a
    # group the directory granted on *this* login is already billable — and
    # against the effective memberships, so one an administrator granted by hand
    # is too. Reading the token's `groups` claim instead would have refused
    # exactly the group a manual grant just added, which is the mistake
    # ADR 0057 records for `is_admin` and the default.
    requested = requested_billing_group(request)
    pinned = _pin_from_header(user, requested) if requested else None
    return principal_for(user, pinned=pinned)


async def get_authenticated_caller(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AuthenticatedCaller:
    """Authenticate a ``/v1`` caller the same way :func:`get_principal` does,
    but never resolve a billing group (ADR 0093 to-do item 2).

    Exists only for ``/v1/me`` and ``/v1/me/identities``: every other ``/v1``
    route needs a group to charge and keeps using :func:`get_principal`, which
    is right to refuse a caller with none. ``x-bill-to`` still resolves the
    same pinned group :func:`get_principal` would report — a client reading
    ``/v1/me`` to show "what would this request bill" must see the same
    answer a metered request honouring the header would act on — it just
    never turns "nothing resolved" into a 403 the way ``resolve_billing_group``
    does; :func:`resolve_billing_group_or_none` answers ``None`` instead.
    """
    secret = parse_authorization_header(request.headers.get("authorization"))
    if not secret:
        secret = request.headers.get("api-key")
    if not secret:
        raise AuthenticationError(
            "You didn't provide an API key. Supply it in an Authorization header: "
            "'Authorization: Bearer <key>'."
        )

    if not looks_like_jwt(secret):
        try:
            api_key = await resolve_api_key(session, secret)
        except _NoSuchKey:
            if not _may_be_opaque_token(request, secret):
                raise
        else:
            return await _caller_from_key(request, session, api_key)

    user = await _authenticate_bearer_user(request, session, secret)
    requested = requested_billing_group(request)
    pinned = _pin_from_header(user, requested) if requested else None
    metrics.observe_caller(user.id)
    return AuthenticatedCaller(
        user=user, billing_group=resolve_billing_group_or_none(user, pinned=pinned)
    )


async def _caller_from_key(
    request: Request, session: AsyncSession, api_key: ApiKey
) -> AuthenticatedCaller:
    requested = requested_billing_group(request)
    if requested is not None and api_key.is_issued_key:
        # Same refusal `get_principal` gives an issued key naming `x-bill-to`
        # (see there for why): a credential's own pin is its answer, and this
        # route is not the place that decision gets a second opinion.
        raise PermissionError_(
            "'x-bill-to' applies to callers authenticated with an OIDC token. An issued "
            "API key bills the group it pins, or your default; mint a key for the group "
            "you mean, or change your default billing group."
        )
    pinned = (
        _pin_from_header(api_key.user, requested)
        if requested is not None
        else api_key.billing_group
    )
    _refuse_key_outside_groups(request, api_key.user)
    _refuse_key_without_api_keys(api_key.user)
    await _touch_last_used(session, api_key)
    metrics.observe_caller(api_key.user.id, api_key.id)
    return AuthenticatedCaller(
        user=api_key.user,
        api_key=api_key,
        billing_group=resolve_billing_group_or_none(api_key.user, pinned=pinned),
    )


async def _bearer_client(
    request: Request, session: AsyncSession, token: str
) -> tuple[OIDCClient | None, Any | None]:
    """The provider whose keys must verify this token, routed by its issuer.

    The issuer is read from the token *without* verification — it is a routing
    label between configured providers, not a claim anyone is being asked to
    believe. An unknown issuer means no provider here mints tokens for it, and
    the answer is the same "invalid key" a bad signature gets.
    """
    import base64
    import json

    settings: Settings = request.app.state.settings
    registry = getattr(request.app.state, "oidc_providers", None)
    if registry is None:
        return None, None
    try:
        _header, payload, _sig = token.split(".")
        padded = payload + "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
        issuer = claims.get("iss")
    except Exception:
        return None, None
    if not isinstance(issuer, str):
        return None, None

    for record in await list_providers(session, settings, registry._secrets, enabled_only=True):
        if record.issuer.rstrip("/") == issuer.rstrip("/"):
            origin = str(request.base_url).rstrip("/")
            return registry.client_for(record, origin), record
    return None, None


async def load_user_for_management(
    session: AsyncSession, user_id: uuid.UUID, *, issued_at: datetime
) -> User:
    stmt = select(User).where(User.id == user_id).options(selectinload(User.memberships))
    user = (await session.execute(stmt)).scalar_one_or_none()
    if user is None or not user.is_active:
        raise AuthenticationError("Session is no longer valid.")
    # ADR 0093 §9.1: a disable (or a merge) stamps `sessions_valid_after`,
    # and a token minted before that instant is exactly the one a disable
    # exists to end — no second query, since the comparison is against the
    # row this function already loaded. Break-glass deliberately does NOT
    # stamp it: it never demotes or disables anyone (§10), and bearer tokens
    # from the switched-away provider are refused elsewhere, by provider
    # enablement. Console cookies minted before a switch stay valid for
    # their 8 h TTL; rotate `SESSION_SECRET` if compromise is suspected.
    if user.sessions_valid_after is not None and issued_at < user.sessions_valid_after:
        raise AuthenticationError("Session is no longer valid.")
    return user


async def get_management_user(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> User:
    """Authenticate a management-API caller from the session cookie.

    Separate from :func:`get_principal` on purpose: the management API is for
    humans in a browser and has no billing group, while ``/v1`` is for programs
    and always does.
    """
    from gateway.oidc import OIDCError, verify_session_token

    settings: Settings = request.app.state.settings
    token = request.cookies.get(settings.session_cookie_name)
    if not token:
        raise AuthenticationError("Not authenticated. Sign in at /auth/login.")

    try:
        claims = verify_session_token(token, secret=settings.session_secret.get_secret_value())
    except OIDCError as exc:
        raise AuthenticationError("Session is not valid or has expired.") from exc

    user = await load_user_for_management(session, claims.user_id, issued_at=claims.issued_at)
    # ADR 0095: the group gate on an already-open console session. The row
    # above already carries the memberships (`selectinload`, groups joined),
    # so this costs no query; without claims only the admin flag can exempt.
    resolver = getattr(request.app.state, "oidc_policy", None)
    policy = resolver.policy if resolver is not None else None
    if (
        policy is not None
        and policy.join_mode == "group"
        and user.is_active
        and not user.is_admin
        and not holds_required_group(user, frozenset(policy.required_groups))
    ):
        raise AuthenticationError("Session is no longer valid.")
    metrics.observe_caller(user.id)
    return user


async def get_admin_user(
    user: Annotated[User, Depends(get_management_user)],
) -> User:
    """Require an administrator.

    Separate from :func:`get_management_user` so that every administrative route
    is opt-in: forgetting the dependency fails closed at review time, because the
    route simply will not compile into an admin router without it.
    """
    if not user.is_admin:
        raise PermissionError_("Administrator access is required.")
    return user


async def get_console_user(
    user: Annotated[User, Depends(get_management_user)],
) -> User:
    """A management-API caller who may use the console (the ``console`` capability).

    A person in no group with console access is refused with 403
    ``console_not_allowed``: their account is managed through the chat, and
    their ``/v1`` bearer access is untouched (the chat never calls ``/api/me``).
    Administrators always pass. Only ``GET /api/me`` (which the console reads
    to learn it should show the "managed through the chat" page) and
    ``/auth/session`` take the plain session user instead.
    """
    if not holds_console(user):
        raise ConsoleNotAllowedError("Your account does not have console access.")
    return user


SessionDep = Annotated[AsyncSession, Depends(get_session)]
#: A signed-in console user: the session cookie, plus the ``console`` capability.
ManagementUserDep = Annotated[User, Depends(get_console_user)]
#: The session cookie alone, whatever the capabilities (``GET /api/me`` only).
SessionUserDep = Annotated[User, Depends(get_management_user)]
AdminUserDep = Annotated[User, Depends(get_admin_user)]
SettingsDep = Annotated[Settings, Depends(get_settings_dep)]
PrincipalDep = Annotated[Principal, Depends(get_principal)]
OptionalPrincipalDep = Annotated[Principal | None, Depends(get_optional_principal)]
AuthenticatedCallerDep = Annotated[AuthenticatedCaller, Depends(get_authenticated_caller)]
QuotaDep = Annotated[QuotaEngine, Depends(get_quota_engine)]
RedactorDep = Annotated[Redactor, Depends(get_redactor)]
ProvidersDep = Annotated[ProviderRegistry, Depends(get_providers)]
SecretsDep = Annotated[SecretBox, Depends(get_secrets)]
CatalogueDep = Annotated[Catalogue, Depends(get_catalogue)]
CatalogueStateDep = Annotated[CatalogueState, Depends(get_catalogue_state)]
ControlHttpDep = Annotated[Any, Depends(get_control_http)]
ByokHttpDep = Annotated[Any, Depends(get_byok_http)]
EstimatorDep = Annotated[TokenEstimator, Depends(get_estimator)]
