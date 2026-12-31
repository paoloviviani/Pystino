"""Typed configuration, loaded from the environment.

Every knob the brief calls "configurable" is here, and nothing reads os.environ
directly anywhere else. Env vars are prefixed ``GATEWAY_`` and nested groups use
a double underscore, e.g. ``GATEWAY_OIDC__ISSUER``.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

if TYPE_CHECKING:
    # Annotation-only: `from __future__ import annotations` means the dataclass
    # field below never evaluates it at runtime.
    import uuid


logger = logging.getLogger(__name__)


def _split_csv(value: str) -> list[str]:
    """A comma-separated `.env` value as a list (ADR 0093 §1).

    Not a `list[str]`-typed field with pydantic-settings' own env parsing:
    that decodes a list env var as JSON, so a plain `a,b,c` fails to parse
    rather than splitting — see `secret_key_list` below, which predates this
    and solves it the same way, string field plus a reader.
    """
    return [item.strip() for item in value.split(",") if item.strip()]


class UpstreamSettings(BaseModel):
    """Transport tuning for upstream calls, plus the bootstrap endpoint.

    Since ADR 0027 the endpoint and credentials of a *running* request come from
    the ``providers`` table, not from here: ``base_url`` and ``api_key`` are read
    once, by migration 0003, to create the ``default`` provider so an upgrade
    changes nothing. With no ``base_url`` a fresh database gets no provider.

    Everything else on this model is still live. Timeouts and pool sizes are
    properties of this gateway's HTTP client rather than of any provider, so they
    stay global and apply to every provider's client.
    """

    # Empty means no upstream is configured: nothing is seeded, and an admin
    # adds providers in the console.
    base_url: str = ""
    api_key: SecretStr = SecretStr("")
    # Sent to the upstream as-is. Useful for provider-specific routing headers.
    extra_headers: dict[str, str] = Field(default_factory=dict)
    # httpx's default read timeout is 5s, which silently kills long streams.
    # Read must be None; connect must stay finite so a dead provider fails fast.
    # See ADR 0013
    connect_timeout_seconds: float = 10.0
    write_timeout_seconds: float = 30.0
    pool_timeout_seconds: float = 10.0
    max_connections: int = 200
    max_keepalive_connections: int = 50
    # A private (bring-your-own-key) provider is a host a member chose, so its
    # replies are bounded, which a deployment provider's are not (audit
    # 2026-11): the longest silence tolerated between reads, and the most
    # bytes one reply may carry (64 MiB, the /v1 body limit: a base64 image
    # reply is the large case).
    byok_read_timeout_seconds: float = Field(default=300.0, gt=0)
    byok_max_response_bytes: int = Field(default=64 * 1024 * 1024, gt=0)

    @field_validator("base_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")


class AccessSettings(BaseModel):
    """Who holds each capability by default (ADR 0096, amended).

    A capability is only a per-group flag now: a person holds it as an
    administrator, or through an active membership in an active flagged
    group. This setting is the DEFAULT new groups are created with — `on`
    (the default, so an upgrade changes nothing) or `off` — decided per
    field by the console's `oidc_config` row when it names one, else this
    baseline. The old `everyone`/`groups` spellings still parse (`everyone`
    is `on`, `groups` is `off`) for one release, with a deprecation warning;
    the "groups"-as-a-rule is gone.
    """

    #: The /code panel and the machine links that serve it.
    code_agents: Literal["on", "off"] = "on"
    #: Minting and using ``gwk_`` API keys.
    api_keys: Literal["on", "off"] = "on"
    #: Local MCP connectors: a connectors-only machine (galopin) that serves
    #: the person's own MCP servers to the chat, signed in with the same
    #: machine client as an agent machine but with no model access.
    local_connectors: Literal["on", "off"] = "on"
    #: Bring your own key: a member adds their own providers and models (their
    #: own API key) and uses them privately. Unlike the others the default is
    #: **off**: it lets a person send traffic, with their own credential, to a
    #: host of their choosing, which is a decision for the deployment.
    byok: Literal["on", "off"] = "off"
    #: Console access: whether a member may use the gateway's web console
    #: (their keys, usage, limits, requests). Off for a group means its members
    #: use the chat only and see their quotas there. Default **on**, so nothing
    #: changes until an administrator turns it off. Administrators always have
    #: the console. BYOK is managed in the console, so it needs this too.
    console: Literal["on", "off"] = "on"
    #: Lifts the network guard on private providers' base URLs. Off: a
    #: private provider's host must resolve only to public addresses, so a user
    #: cannot steer the gateway at loopback, RFC 1918 ranges, the cloud
    #: metadata address or this deployment's own services. Turn it on only when
    #: users legitimately run endpoints on your network (a lab's vLLM).
    byok_private_networks: bool = False

    @field_validator(
        "code_agents", "api_keys", "local_connectors", "byok", "console", mode="before"
    )
    @classmethod
    def _legacy_modes_still_parse(cls, value: object) -> object:
        # One release only: a deployment that set the 0.7.x vocabulary keeps
        # its behaviour (`everyone` was the default-allow, `groups` the
        # default-deny), loudly, until it re-spells the variable.
        if value == "everyone":
            logger.warning(
                "GATEWAY_ACCESS__*='everyone' is deprecated: use 'on'. It still "
                "means on for one release."
            )
            return "on"
        if value == "groups":
            logger.warning(
                "GATEWAY_ACCESS__*='groups' is deprecated: use 'off'. It still "
                "means off for one release."
            )
            return "off"
        return value


class OIDCSettings(BaseModel):
    """OIDC for the management API, and — when an audience is named — for ``/v1``.

    ``/v1`` authenticates with API keys by default. Setting
    ``access_token_audience`` additionally accepts OIDC **access** tokens there,
    which is what lets a first-party application (the chat app, the ``opencode``
    device flow) call the gateway as the human using it without minting and
    storing a key per user. See ADR 0040.
    """

    enabled: bool = False
    issuer: str = ""
    client_id: str = ""
    client_secret: SecretStr = SecretStr("")
    # Absolute URL of this gateway's callback route.
    redirect_uri: str = ""
    scopes: list[str] = Field(default_factory=lambda: ["openid", "profile", "email"])

    # The group claim is configurable because every IdP puts groups somewhere
    # different: Keycloak uses "realm_access.roles", Entra ID "groups", others
    # "https://example.org/claims/groups". Dotted paths are resolved against
    # nested objects; a literal dot in a claim name can be escaped with "\.".
    groups_claim: str = "groups"
    # Some IdPs only return groups on the userinfo endpoint, not in the ID token.
    fetch_userinfo: bool = True
    # If set, only these claimed group names are considered at all: a
    # pre-filter on what the IdP reports (plumbing, not meaning). It vouches
    # for nothing by itself — a listed name still reaches a local group only
    # through a mapping. Empty means every reported name is considered.
    # Comma-separated or a JSON list: `NoDecode` because pydantic-settings
    # would otherwise insist on JSON, and refuse even an empty value, which a
    # compose passthrough of an unset variable produces.
    group_allowlist: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # What a claimed group name that nothing maps does at a login. A name
    # reaches a local group only through a mapping (oidc_config.group_mappings):
    # `manual` (the default) records an unmapped name as *seen* — the console's
    # Groups page lists it, to map or dismiss — and creates nothing; `auto`
    # maps each new name to a local group of the same name (creating the group
    # and the self-mapping), which is what keeps the old "every name becomes a
    # group" behaviour inside the rule. A name the group gate requires is
    # never auto-mapped: the console maps those. Manual is the default because
    # a real directory reports every group a person is in: one GitLab sign-in
    # created 67 groups.
    group_import: Literal["manual", "auto"] = "manual"
    # The older spelling of the same switch, still honoured: a deployment that
    # set it keeps its behaviour (`true` is `auto`, `false` is `manual`).
    # Unset (None) leaves `group_import` to decide.
    auto_create_groups: bool | None = None
    # The group every person joins at their first sign-in here (and every
    # existing person at their next one): what makes a brand-new account
    # usable, with a group to bill, when nothing its directory says has been
    # imported. It grants no model by itself — models are granted per group
    # or public. The bundled Authelia's `users` group is this one by default.
    # Empty turns it off.
    default_group: str = "users"

    @field_validator("group_allowlist", "required_groups", mode="before")
    @classmethod
    def _allowlist_from_text(cls, value: object) -> object:
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("["):
                return json.loads(text)
            return _split_csv(text)
        return value

    # ADR 0095: one "join mode" answers who may join, for any issuer. `open`
    # signs a stranger up at once; `approval` creates their account disabled
    # for an administrator to enable; `invite` refuses anyone not
    # pre-registered (or directory-created); `group` admits only carriers of a
    # required group, on every sign-in and every `/v1` call. The console's
    # `oidc_config` row decides per field when it names one; this is the
    # baseline it folds onto, and the value for a deployment that never
    # touches the console — `open`, which is what `auto_provision` unset always
    # meant.
    join_mode: Literal["open", "approval", "invite", "group"] = "open"
    # The local group names `group` mode admits. Local, never IdP names: the
    # gate reads memberships the bearer path already loaded, so it costs no
    # query. A directory name must first be imported or mapped to one of
    # these. Same comma-or-JSON spelling as `group_allowlist`.
    required_groups: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # What a stranger without a required group gets in `group` mode: refused,
    # or an inactive account waiting for approval.
    group_fallback: Literal["refuse", "approval"] = "refuse"

    @model_validator(mode="after")
    def _join_mode_needs_its_groups(self) -> OIDCSettings:
        if self.join_mode == "group" and not self.required_groups:
            raise ValueError(
                "GATEWAY_OIDC__JOIN_MODE=group needs GATEWAY_OIDC__REQUIRED_GROUPS: "
                "a group gate with no groups refuses everyone who is not an "
                "administrator, including the account that would fix it. Name "
                "at least one local group, or pick another join mode."
            )
        return self

    @model_validator(mode="after")
    def _group_import_from_legacy(self) -> OIDCSettings:
        if self.auto_create_groups is None:
            return self
        legacy: Literal["manual", "auto"] = "auto" if self.auto_create_groups else "manual"
        if "group_import" in self.model_fields_set and self.group_import != legacy:
            # Two settings saying opposite things is a mistake to surface, not
            # a precedence rule for the operator to guess.
            raise ValueError(
                f"GATEWAY_OIDC__AUTO_CREATE_GROUPS={str(self.auto_create_groups).lower()} "
                f"contradicts GATEWAY_OIDC__GROUP_IMPORT={self.group_import}: delete "
                "AUTO_CREATE_GROUPS, the older spelling, and keep GROUP_IMPORT."
            )
        self.group_import = legacy
        return self

    # Off by default, and turning it on is always an explicit operator act —
    # never a consequence of upgrading (ADR 0056): a deployment that had no
    # such variable keeps two accounts, exactly as before. Set, a directory
    # login adopts the local account sharing its *verified* email rather than
    # provisioning a second row. This is the shape a bundled-IdP install uses so
    # the operator's one local admin (`gateway passwd <email> --admin`) and
    # their SSO login are a single account, with the local password left as the
    # break-glass door. Mirrored to the seeded provider row and the pre-seed
    # fallback in identity_registry; the console's per-provider switch is the
    # same fact for a deployment that configures providers there instead.
    link_local_by_email: bool = False

    @field_validator("link_local_by_email")
    @classmethod
    def _link_local_by_email_was_removed(cls, value: bool) -> bool:
        # `false` is the untouched default and is ignored, not refused: an
        # upgrade that never used it must not start failing over a variable it
        # never set. `true` is the only value with anything to say, and what it
        # said was "adopt a local password account by email", a door that has
        # not existed since ADR 0088 D3 (ADR 0093 §1).
        if value:
            raise ValueError(
                "GATEWAY_OIDC__LINK_LOCAL_BY_EMAIL was removed (ADR 0093): linking is "
                "GATEWAY_OIDC__LINK_BY_EMAIL now, which links across issuers by verified "
                "email rather than adopting a local password account. Delete the "
                "variable and set GATEWAY_OIDC__LINK_BY_EMAIL instead."
            )
        return value

    # Where this server reaches the issuer, when that is not the issuer URL
    # itself — the bundled Authelia at http://authelia:9091/authelia. Discovery,
    # token, JWKS and userinfo go there, carrying X-Forwarded-Proto/Host for the
    # public issuer so the IdP still mints tokens whose `iss` is public; the
    # browser keeps the public authorization and logout endpoints. Without it,
    # server-to-server calls hairpin through the proxy's public TLS listener,
    # which is what the CA trust bundle existed to paper over. Empty means
    # "the issuer URL is reachable from here", the external-IdP case.
    internal_base_url: str = ""

    # What kind of directory the environment's provider is (ADR 0088):
    # `authelia` for the bundled one, which OIDC_KIND in .env writes (ADR
    # 0091: deploy/.env.example, or the deploy kit's ./configure). It only
    # matters when the first provider row is seeded from here — that row then
    # gets the users-file sync adapter and the console's user management.
    kind: str = "generic"

    # Removed as a setting by ADR 0069 and kept only as a tripwire: the field
    # exists so that a deployment still setting GATEWAY_OIDC__ADMIN_GROUPS gets
    # a startup error naming the removal instead of a silent no-op. An
    # administrator is made in the console or by `gateway passwd --admin`,
    # never by a group claim — the directory authenticates and never
    # administers.
    admin_groups: list[str] = Field(default_factory=list)

    @field_validator("admin_groups")
    @classmethod
    def _admin_groups_was_removed(cls, value: list[str]) -> list[str]:
        if value:
            raise ValueError(
                "GATEWAY_OIDC__ADMIN_GROUPS was removed (ADR 0069): authorisation is a "
                "gateway fact. Make an administrator in the console or with "
                "`pystino admin grant <email>`, and delete the variable."
            )
        return value

    # Naming an audience is what enables OIDC access tokens on `/v1`; empty means
    # API keys only, which is the behaviour every deployment had before this
    # existed. One knob rather than two, because an `enabled` flag without an
    # audience would accept any token the issuer ever issued to anybody — the
    # audience *is* the security property, so it is also the switch.
    #
    # Verified against a live provider on 2026-08-28 and not guessed:
    # some providers' access tokens (Keycloak among them) carry **no `aud` claim at all** unless an
    # audience mapper puts one there, only `azp` naming the client that asked
    # for it. So the value here must match a mapper configured on every client
    # permitted to call `/v1` — see docs/oidc-generic-provider.md for the
    # per-provider notes. Matching `azp` instead was rejected: `azp` says who
    # requested the token, not who it is *for*, so a token minted for any other
    # purpose by a permitted client would be accepted at the API.
    access_token_audience: str = ""

    # Clock skew tolerance when validating ID token exp/iat/nbf.
    leeway_seconds: int = 60
    # JWKS documents are cached for this long.
    jwks_cache_seconds: int = 3600

    @field_validator("issuer")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @field_validator("kind")
    @classmethod
    def _known_kind(cls, value: str) -> str:
        # identity_policy.KINDS, spelled here: importing it would be a cycle.
        kinds = ("generic", "authelia", "entra", "okta", "authentik", "google")
        value = value.strip().lower() or "generic"
        if value == "keycloak":
            # Withdrawn kind (ADR 0088): an existing .env must still boot.
            # Keycloak is an ordinary external OIDC provider now.
            value = "generic"
        if value not in kinds:
            raise ValueError(f"GATEWAY_OIDC__KIND must be one of {', '.join(kinds)}")
        return value

    # Overrides the provider's own end_session_endpoint for signing out (ADR
    # 0093 §1). This was a row-only field (`IdentityProvider.logout_url`,
    # migration 0046); `reseed_from_env` writes it onto the row from here, once
    # the re-seed lands. Authelia 4.39 publishes no end_session_endpoint at
    # all, which used to leave its SSO session alive after a sign-out.
    logout_url: str = ""

    # ADR 0093 §5.1: grants admin at every sign-in to whichever of these
    # addresses the IdP verifies (the literal boolean `true`, not a truthy
    # string). Comma-separated, because a `list[str]` field cannot be set from
    # a plain `.env` string — pydantic-settings decodes a list env var as JSON,
    # and a bare CSV string is not JSON. `admin_email_list()` is what reads it.
    admin_emails: str = ""

    # ADR 0093 §5.2: the existing claim-rule shape (`AdminRule`), fed from here
    # instead of a provider row once `apply_env_admin_rules` lands. A dotted
    # path, as for `groups_claim` (e.g. `groups`, `realm_access.roles`).
    admin_claim: str = ""
    #: Comma-separated; any one value matches. See `admin_emails` for why this
    #: is a string and not a `list[str]`.
    admin_claim_values: str = ""

    # ADR 0093 §6: off by default, and turning it on is always an explicit
    # operator act, the same reasoning `link_local_by_email` was given — a
    # first sign-in from an unknown identity attaches to the existing account
    # with the same *verified* email instead of provisioning a second one.
    # Read and warned about only in this stage; the linking rule itself, at
    # the two sign-in doors, is stage (c).
    link_by_email: bool = False

    # ADR 0093 §1: how far the directory's answer about groups reaches, fed
    # from here once the re-seed lands (`GroupSync` in `gateway.models` is the
    # same three values, spelled out again here for the reason `_known_kind`
    # gives for `kind`: importing it would be a cycle).
    group_sync: Literal["every_login", "first_login", "never"] = "every_login"

    # ADR 0093 §2: a bearer token carrying `azp` (or `client_id`) must name one
    # of these to be accepted — the console, the chat and galopin's machine
    # client. Compose fills this from `OIDC_CONSOLE_CLIENT_ID`,
    # `OIDC_CHAT_CLIENT_ID` and `OIDC_MACHINE_CLIENT_ID`; see `accepted_client_list`
    # for why this is a string. Enforced on `/v1` once the re-seed lands.
    accepted_clients: str = ""

    # ADR 0096: which of `accepted_clients` is the machine client, specifically.
    # The code_agents gate keys on it: a bearer token whose `azp`/`client_id`
    # names this client is a coding agent's credential, and a person without
    # the code_agents capability is refused 403 `agents_not_allowed` when it is
    # presented (see `gateway.capabilities`). `opencode-enrollment` is the
    # default because that is the client id Cerea's deploy kit and galopin's
    # enrollment flow use; a deployment that renamed it sets this to match.
    machine_client_id: str = "opencode-enrollment"

    # ADR 0093 §4.1: which of `accepted_clients` is the chat, specifically.
    # `POST /v1/session/announce` is the chat's own sign-in door and refuses a
    # token whose `azp` (or `client_id`) names anything else — the console or
    # galopin's machine client are accepted *callers of `/v1`*, but neither is
    # entitled to run the sign-in sequence a login triggers. Compose fills
    # this from `OIDC_CHAT_CLIENT_ID`, the same variable that feeds this
    # gateway's slot in `accepted_clients`.
    chat_client_id: str = ""
    # The chat client's secret, for one purpose only: introspecting (RFC 7662)
    # the chat's access tokens at a provider whose tokens are opaque rather
    # than JWTs (GitLab). Doorkeeper answers `active: true` only to the client a
    # token was issued to, so the console's credentials cannot vouch for a
    # chat token. Empty everywhere the chat's tokens are JWTs. Compose fills
    # it from `OIDC_CHAT_CLIENT_SECRET`, the secret the chat itself signs in
    # with.
    chat_client_secret: SecretStr = SecretStr("")

    def admin_email_list(self) -> list[str]:
        return _split_csv(self.admin_emails)

    def admin_claim_value_list(self) -> list[str]:
        return _split_csv(self.admin_claim_values)

    def accepted_client_list(self) -> list[str]:
        return _split_csv(self.accepted_clients)


class SmtpSettings(BaseModel):
    """The stack's one mail setting (ADR 0093 §1, review correction 8).

    Was ``local_auth.password_reset`` (ADR 0049), nested there because mail
    arrived with the local door's password reset. That door is long gone
    (ADR 0088 D3), but mail outlived it: quota notifications and the
    console's "send test" both read this, and (through the deploy kit, a
    different repo) Authelia's own notifier feeds its self-service reset
    from the same values. None of that is "password reset" any more, so it
    moved to the top level and took a name that says what it actually is.

    ``security`` is new: ``starttls`` (the only thing ``mail.py`` used to
    do — connect plain, then upgrade if the server offers it), ``tls``
    (connect already encrypted, port 465 by convention), or ``none`` (never
    encrypt, for a mail sink with no certificate on a private network).
    """

    enabled: bool = False
    host: str = ""
    port: int = Field(default=587, gt=0)
    username: str = ""
    password: SecretStr = SecretStr("")
    from_address: str = ""
    security: Literal["starttls", "tls", "none"] = "starttls"


class ChatSettings(BaseModel):
    """The chat this gateway serves: whether there is one, and the erasure call (ADR 0093 §9.3).

    ``erasure_token`` is a service credential minted once by
    the deploy kit's ``./configure`` (Cerea's ``kit/``), used for nothing else, and never
    reaches the edge (the Caddyfile answers 404 for the path first; the chat
    refuses it again itself if a proxy header is present regardless).

    Deleting a user depends on whether there is a chat at all. ``enabled`` false
    with ``erasure_url``, ``url`` and ``oidc.chat_client_id`` empty means there is
    none (a Pystino-only install): the gateway deletes its own data and queues
    nothing. Any of them set means there is one, and then a missing erasure URL
    or token makes delete refuse, since the user's chats would silently be left
    behind.
    """

    #: True on a full chat + Pystino deployment (the Cerea kit sets it whenever
    #: the chat profile is active). Code agents and local connectors are chat
    #: concepts: when this is false (standalone Pystino) their group flags are
    #: hidden in the console, refused by the admin API, left out of `/v1/me`,
    #: and the machine-client gate does not apply. The columns exist either
    #: way, so flipping this later needs no migration.
    enabled: bool = False
    #: Where members reach the chat in a browser (`GATEWAY_CHAT__URL`). Optional:
    #: the console links back to it, in its top bar and on the "your account is
    #: managed through the chat" page; empty means no link.
    url: str = ""
    erasure_url: str = ""
    erasure_token: SecretStr = SecretStr("")


class _RemovedPasswordResetSettings(BaseModel):
    """``GATEWAY_LOCAL_AUTH__PASSWORD_RESET__*`` — removed (ADR 0093 §1).

    A tripwire, the same shape as `LocalAuthSettings.enabled`: the fields
    exist only so that a deployment still setting one of these old variables
    gets a startup error naming `SmtpSettings` instead of configuring mail
    that nothing reads any more.
    """

    enabled: bool = False
    smtp_host: str = ""
    smtp_port: int = Field(default=587, gt=0)
    smtp_username: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_from: str = ""

    @model_validator(mode="after")
    def _was_removed(self) -> _RemovedPasswordResetSettings:
        if (
            self.enabled
            or self.smtp_host
            or self.smtp_username
            or self.smtp_password.get_secret_value()
            or self.smtp_from
            or self.smtp_port != 587
        ):
            raise ValueError(
                "GATEWAY_LOCAL_AUTH__PASSWORD_RESET__* was removed (ADR 0093): mail "
                "settings are GATEWAY_SMTP__* now, and feed quota notifications, the "
                "console's \"send test\" and (through the deploy kit) Authelia's own "
                "reset flow. Delete the variable and set GATEWAY_SMTP__HOST etc. "
                "instead (the deploy kit, Cerea's kit/: ./configure --smtp-host ...)."
            )
        return self


class LocalAuthSettings(BaseModel):
    """Local email + password sign-in — removed (ADR 0088, decision D3).

    Every person signs in through an OpenID Connect provider; the break-glass
    for a deployment with no administrator is `pystino admin grant <email>`
    inside the gateway container. Kept only as a tripwire, per ADR 0065's
    rule: a deployment still asking for the password door gets a startup error
    naming the change, not a silent absence.
    """

    enabled: bool = False
    password_reset: _RemovedPasswordResetSettings = Field(
        default_factory=_RemovedPasswordResetSettings
    )

    @field_validator("enabled")
    @classmethod
    def _local_auth_was_removed(cls, value: bool) -> bool:
        if value:
            raise ValueError(
                "GATEWAY_LOCAL_AUTH__ENABLED was removed (ADR 0088): people sign in through "
                "an OIDC provider, and the break-glass is `pystino admin grant <email>`. "
                "Delete the variable."
            )
        return value


class IdPSettings(BaseModel):
    """The house identity provider — removed (ADR 0088; it superseded ADR 0068).

    The bundled Authelia (COMPOSE_PROFILES=authelia in deploy/.env.example, or
    the deploy kit's `./configure --idp authelia`) or any OIDC provider replaces
    it. A tripwire, like LocalAuthSettings: GATEWAY_IDP__ENABLED=true refuses
    to start with a message saying what to do instead.
    """

    enabled: bool = False

    @field_validator("enabled")
    @classmethod
    def _idp_was_removed(cls, value: bool) -> bool:
        if value:
            raise ValueError(
                "GATEWAY_IDP__ENABLED was removed (ADR 0088): the house identity provider is "
                "gone. Use the bundled Authelia (deploy/.env.example: COMPOSE_PROFILES=authelia) "
                "or any OIDC provider, and delete the GATEWAY_IDP__* variables."
            )
        return value


class EntityMode(StrEnum):
    """What happens to one kind of detected entity.

    Two independent questions, and collapsing them into one switch is what makes
    a redaction screen confusing: *what does the model see*, and *what does the
    reader get back*. Four combinations are useful and the fifth
    (opaque upstream, real value back) is not — an opaque label cannot be mapped
    to anything, which is the whole point of choosing it.

    Ordered weakest to strongest, which is also the order the console lists them
    and the order ``weakens`` compares by.
    """

    #: Detected and left alone. For things that are context rather than identity
    #: — a news site's domain, today's date — where redacting destroys the
    #: request and protects nobody.
    OFF = "off"
    #: Found and counted, **never hidden** (ADR 0113, section 0c). For a policy that only
    #: decides ("this text has at least 3 of these"): the item counts toward a
    #: condition and the text goes on unchanged. Lowest in the order above ``off``, so
    #: the strictest-mode fold and the tighten-only user rules both still hold: it can
    #: never lower another policy's mode.
    DETECT_ONLY = "detect_only"
    #: Stable placeholder upstream, real value restored in the answer. The
    #: default, and the only mode where the reader never sees the machinery.
    ANONYMISE_RESTORE = "anonymise_restore"
    #: Stable placeholder upstream and in the answer. For values that must not
    #: re-enter text this deployment stores or displays, where the model still
    #: needs to tell one from another.
    ANONYMISE = "anonymise"
    #: ``<PERSON>``, with no derived token. Lossiest of the substitutions: two
    #: people in one prompt become the same label, so the model cannot tell them
    #: apart.
    REDACT = "redact"
    #: The request is refused before it reaches a provider. Last in the order, so
    #: it composes with the fold in :meth:`RedactionPolicy.combine` for free.
    #: For values whose presence is itself the incident — a pasted API key —
    #: where silently replacing it tells nobody it happened.
    BLOCK = "block"


class PlaceholderStyle(StrEnum):
    """How a placeholder is written, for the modes that write a derived one.

    Applies to ``anonymise_restore`` and ``anonymise``; ``redact`` writes the
    bare label and has no token to shape.
    """

    #: ``<LABEL_TOKEN>``: the form the model is told about, whatever the value's
    #: own length. The default, and the one that reveals nothing about the value.
    TAGGED = "tagged"
    #: ``#TOKEN#`` with exactly the length of the original, for forms and
    #: fixed-width fields where a stand-in of the wrong width is refused. Best
    #: effort: a value shorter than 8 characters, or one whose stand-in would
    #: collide, gets the tagged form. It does tell the provider how long the
    #: value is, which is why a scope cannot loosen it (see ``combine``).
    SAME_LENGTH = "same_length"


class EntityItem(BaseModel):
    """A type a policy looks for: how sure the detector must be, how a stand-in is written.

    What a policy stores (ADR 0114): no mode. What to *do* with what it finds is the
    rule's (``EntityPolicy`` is this item with a mode stamped on, for the request path).
    """

    model_config = ConfigDict(extra="forbid")

    placeholder: PlaceholderStyle = PlaceholderStyle.TAGGED
    threshold: float | None = Field(default=None, ge=0.0, le=1.0)


class EntityPolicy(BaseModel):
    """How one entity type is treated, and how sure the detector must be."""

    mode: EntityMode = EntityMode.ANONYMISE_RESTORE
    #: How the placeholder is written. See :class:`PlaceholderStyle`.
    placeholder: PlaceholderStyle = PlaceholderStyle.TAGGED
    #: Overrides ``score_threshold`` for this type alone. ``PERSON`` at 0.85 and
    #: ``URL`` at 0.5 are not the same judgement, and one global number forces
    #: them to be. None means the global value applies.
    threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    #: Set by ``RedactionPolicy.combine``: one of the policies folded into this entry had no
    #: threshold, so the deployment default also votes. Never stored or sent.
    _or_default: bool = PrivateAttr(default=False)


class PatternItem(BaseModel):
    """A regex an operator wrote, treated as one more entity type.

    ``name`` becomes the entity label, so a match is substituted, restored and
    counted by exactly the machinery every other type uses — and shows up in the
    ledger's entity count without a second concept.

    Evaluated in the gateway rather than sent to the detection service: no
    contract change, works for any engine, and it keeps one deployment's regexes
    out of a service every deployment shares. Also outside the detection cache,
    since a regex is cheap and deterministic and would otherwise fragment the key.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    regex: str = Field(min_length=1, max_length=512)
    #: How the placeholder is written. See :class:`PlaceholderStyle`.
    placeholder: PlaceholderStyle = PlaceholderStyle.TAGGED

    @field_validator("regex")
    @classmethod
    def _compilable(cls, value: str) -> str:
        """Refuse at save time what would otherwise fail per request.

        RE2 rather than :mod:`re`, and the reason is measured:
        ``re.search(r"(a+)+$", "a"*26 + "!")`` takes **10.8 seconds** on Python's
        engine, which has no timeout, so one pattern of that shape written by
        accident hangs a worker. RE2 cannot backtrack — the same call returns in
        microseconds — so the hang is structurally impossible rather than
        merely unlikely (ADR 0038).

        What that costs, and it is worth knowing before writing a pattern:
        RE2 has no backreferences and no lookaround. Its own parser message is
        passed through, because "invalid escape sequence: \\1" tells an author
        exactly which construct it refused.
        """
        import re2

        try:
            compiled = re2.compile(value)
        except Exception as exc:  # re2 raises its own error type
            raise ValueError(f"this pattern cannot be used: {exc}") from exc
        # A pattern matching the empty string matches at every position, so it
        # would replace the whole text with placeholders. Refused here rather
        # than discovered on the first prompt.
        if compiled.search("") is not None:
            raise ValueError("this pattern matches the empty string, so it would match everywhere")
        return value

    @field_validator("name")
    @classmethod
    def _label(cls, value: str) -> str:
        # Same alphabet the placeholder scheme coerces to, checked here so the
        # console refuses it rather than the substitution silently renaming it.
        cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", value).strip("_").upper()
        if not cleaned:
            raise ValueError("a pattern name needs at least one letter or digit")
        return cleaned


class CustomPattern(PatternItem):
    """A pattern with a mode stamped on, as the request path holds it."""

    model_config = ConfigDict(extra="ignore")

    #: Defaults to the strongest substitution rather than to the gentlest: a pattern somebody
    #: wrote by hand is a value they went out of their way to name.
    mode: EntityMode = EntityMode.REDACT


#: The NER engines a policy may choose (ADR 0113, section 0c). The redaction service
#: says which of them it has installed; the console offers only those.
NER_ENGINES = ("spacy", "gliner")
NerEngine = Literal["spacy", "gliner"]

#: The model-backed types of the first service, which is how a stored policy that
#: predates the two groups (one ``entities`` table) is split: these are NER, every
#: other name is a built-in pattern format. The service's own partition says the
#: same (``MODEL_BACKED_ENTITIES``), and a name it does not list counts as a pattern.
LEGACY_NER_TYPES = frozenset({"PERSON", "LOCATION", "NRP", "ORGANIZATION"})

#: Bounds on a keyword list. A list is held in memory on every worker and is
#: searched on every request, so it is bounded rather than trusted.
MAX_KEYWORDS = 1000
MAX_KEYWORD_LENGTH = 100
MAX_KEYWORD_TOKENS = 6


def _label(value: str, what: str) -> str:
    # Same alphabet the placeholder scheme coerces to, checked here so the
    # console refuses it rather than the substitution silently renaming it.
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", value).strip("_").upper()
    if not cleaned:
        raise ValueError(f"{what} needs at least one letter or digit")
    return cleaned


class KeywordItem(BaseModel):
    """A comma-separated list of words and phrases, found as whole words (ADR 0113, section 0c).

    One more pattern type, beside the built-in formats and the regular expressions
    an operator writes: fast, deterministic, evaluated in the gateway. ``name``
    becomes the entity label exactly as a :class:`CustomPattern`'s does, so a hit is
    substituted, counted and logged by the machinery every other type uses.

    Matching is by whole words, on letters and digits; spacing and punctuation
    between the words of a phrase do not matter. Unless ``case_sensitive``, case is
    ignored **and accents are folded** ("Perche" finds "perché"). It is linear in
    the text (``gateway.redaction.keywords``): no regular expression is ever built
    from what an administrator typed.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    words: list[str] = Field(min_length=1)
    case_sensitive: bool = False
    placeholder: PlaceholderStyle = PlaceholderStyle.TAGGED

    @field_validator("words", mode="before")
    @classmethod
    def _split(cls, value: object) -> object:
        if isinstance(value, str):
            return value.split(",")
        return value

    @field_validator("words")
    @classmethod
    def _clean(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        for raw in value:
            word = " ".join(raw.split())
            if not word:
                continue
            if len(word) > MAX_KEYWORD_LENGTH:
                raise ValueError(f"a keyword is longer than {MAX_KEYWORD_LENGTH} characters")
            tokens = re.findall(r"\w+", word)
            if not tokens:
                raise ValueError(f"'{word}' has no letter or digit to look for")
            if len(tokens) > MAX_KEYWORD_TOKENS:
                raise ValueError(f"'{word}' is more than {MAX_KEYWORD_TOKENS} words long")
            if word not in out:
                out.append(word)
        if not out:
            raise ValueError("a keyword list needs at least one word")
        if len(out) > MAX_KEYWORDS:
            raise ValueError(f"a keyword list has at most {MAX_KEYWORDS} words")
        return out

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return _label(value, "a keyword list name")


class KeywordList(KeywordItem):
    """A keyword list with a mode stamped on, as the request path holds it."""

    model_config = ConfigDict(extra="ignore")

    mode: EntityMode = EntityMode.REDACT


class CustomEntityItem(BaseModel):
    """An entity type the NER engine finds from a description (GLiNER) (ADR 0113, section 0c).

    ``name`` is the entity label (UPPER_SNAKE) and ``label`` the natural-language
    description the model is given at inference ("project code name"). Only an
    engine that accepts labels (``custom_labels`` in the service's health) can use
    one; a policy that names one with another engine is refused when saved.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=80)
    placeholder: PlaceholderStyle = PlaceholderStyle.TAGGED
    threshold: float | None = Field(default=None, ge=0.0, le=1.0)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return _label(value, "an entity name")

    @field_validator("label")
    @classmethod
    def _label_text(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("an entity needs a short description for the model")
        return cleaned


class CustomEntity(CustomEntityItem):
    """A custom entity with a mode stamped on, as the request path holds it."""

    model_config = ConfigDict(extra="ignore")

    mode: EntityMode = EntityMode.ANONYMISE_RESTORE
    _or_default: bool = PrivateAttr(default=False)


@dataclass(frozen=True, slots=True)
class NerAsk:
    """One call to the redaction service: an engine, what to look for, the labels to give it.

    ``engine`` None is the deployment's default engine. ``types`` None asks for
    everything the engine knows. Policies that choose different engines make one
    ask each, and their spans are merged (``EffectivePolicy.asks``).
    """

    engine: str | None
    types: tuple[str, ...] | None
    labels: tuple[tuple[str, str], ...] = ()


def hides(mode: EntityMode) -> bool:
    """Whether a mode changes the text (``off`` and ``detect_only`` do not)."""
    return mode not in (EntityMode.OFF, EntityMode.DETECT_ONLY)


class RedactionPolicy(BaseModel):
    """What to find in a text, and what to do about it (ADR 0037, 0113 section 0c).

    The items come in two groups that are never mixed, here, in the API or in the
    editor:

    * **Patterns** (fast, deterministic): ``formats`` (the service's built-in
      formats, checksummed where one exists), ``patterns`` (regular expressions an
      operator wrote, evaluated here with RE2) and ``keywords`` (word lists,
      evaluated here in linear time).
    * **Entities** (NER, probabilistic): ``entities``, the types of the policy's
      ``engine``, each with a mode and a confidence threshold, and
      ``custom_entities``, types a label-taking engine (GLiNER) finds from a
      description.

    Every item has a mode, ``detect_only`` among them: found and counted for a
    condition, never hidden.

    ``default_mode`` is the answer for a type nobody has listed, and it is **off**:
    a policy is a statement about the types it lists and silent about the rest.
    Any other default would mean a rule about `IBAN_CODE` quietly deciding for
    `PERSON` too, and — folded across scopes by `max` — a narrow rule could raise
    the floor for everything (ADR 0037, which this reverses on purpose).
    """

    #: The NER engine that finds the entity types. None: the deployment's default.
    engine: NerEngine | None = None
    default_mode: EntityMode = EntityMode.OFF
    #: Built-in pattern formats of the service (``pattern_entities``).
    formats: dict[str, EntityPolicy] = Field(default_factory=dict)
    #: NER entity types of ``engine`` (``ner_engines[].entities``).
    entities: dict[str, EntityPolicy] = Field(default_factory=dict)
    custom_entities: list[CustomEntity] = Field(default_factory=list, max_length=30)
    #: Operator-written regexes, unioned across scopes when policies combine:
    #: adding a pattern can only find more, so union is the tightening direction.
    patterns: list[CustomPattern] = Field(default_factory=list)
    keywords: list[KeywordList] = Field(default_factory=list)
    #: Values never redacted, whatever a detector says about them. Compared
    #: case-insensitively against the matched text, exactly — a substring rule
    #: would let "it" allow every Italian domain. This is the answer to a
    #: detector that is right about the shape and wrong about the meaning: a
    #: corporate domain *is* a URL, and it identifies nobody.
    allow_list: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _legacy_shape(cls, data: object) -> object:
        """A policy written before the two groups: one ``entities`` table, split by name."""
        if (
            isinstance(data, dict)
            and "formats" not in data
            and isinstance(data.get("entities"), dict)
        ):
            ner: dict[str, object] = {}
            formats: dict[str, object] = {}
            for key, value in data["entities"].items():
                (ner if str(key).upper() in LEGACY_NER_TYPES else formats)[key] = value
            return {**data, "entities": ner, "formats": formats}
        return data

    @field_validator("default_mode")
    @classmethod
    def _default_acts(cls, value: EntityMode) -> EntityMode:
        if value is EntityMode.DETECT_ONLY:
            raise ValueError("the default mode cannot be detect_only: name the types to look for")
        return value

    @field_validator("formats", "entities")
    @classmethod
    def _upper(cls, value: dict[str, EntityPolicy]) -> dict[str, EntityPolicy]:
        # Entity labels are free-form strings from whatever engine is installed
        # (ADR 0026), and case is the one difference that is never meaningful.
        return {key.upper(): policy for key, policy in value.items()}

    @model_validator(mode="after")
    def _distinct_names(self) -> RedactionPolicy:
        seen: set[str] = set()
        for group, names in (
            ("a format", self.formats),
            ("an entity type", self.entities),
            ("a custom entity", [c.name for c in self.custom_entities]),
            ("a pattern", [p.name for p in self.patterns]),
            ("a keyword list", [k.name for k in self.keywords]),
        ):
            for name in names:
                if name in seen and group in ("a custom entity", "a keyword list"):
                    raise ValueError(f"the name {name} is used twice in this policy ({group})")
                seen.add(name)
        return self

    # -- what a name means ----------------------------------------------------

    def service_types(self) -> dict[str, EntityPolicy]:
        """Every type the redaction service is asked for: formats, entities, custom entities."""
        out: dict[str, EntityPolicy] = {**self.formats, **self.entities}
        for custom in self.custom_entities:
            out[custom.name] = EntityPolicy(
                mode=custom.mode, placeholder=custom.placeholder, threshold=custom.threshold
            )
        return out

    def _named(self, name: str) -> tuple[EntityMode, PlaceholderStyle, float | None] | None:
        """What this policy says about *name*: the strictest mode over every table naming it.

        A name can sit in several tables at once (a keyword list called LOCATION next to
        an entity LOCATION, a pattern PERSON next to the entity PERSON). When policies
        combine, a quieter statement in one table (``detect_only`` or ``off``) must never
        lower a stricter one in another, so the mode is the strictest across all of them
        and the placeholder style and threshold come from the entry that set it.
        """
        name = name.upper()
        found: list[tuple[EntityMode, PlaceholderStyle, float | None]] = []
        for table in (self.entities, self.formats):
            entry = table.get(name)
            if entry is not None:
                found.append((entry.mode, entry.placeholder, entry.threshold))
        found.extend(
            (c.mode, c.placeholder, c.threshold) for c in self.custom_entities if c.name == name
        )
        found.extend((p.mode, p.placeholder, None) for p in self.patterns if p.name == name)
        found.extend((k.mode, k.placeholder, None) for k in self.keywords if k.name == name)
        if not found:
            return None
        order = list(EntityMode)
        return max(found, key=lambda entry: order.index(entry[0]))

    def mode_for(self, entity_type: str) -> EntityMode:
        found = self._named(entity_type)
        return found[0] if found is not None else self.default_mode

    def placeholder_style_for(self, entity_type: str) -> PlaceholderStyle:
        """How a placeholder for this type is written; resolved like the mode."""
        found = self._named(entity_type)
        return found[1] if found is not None else PlaceholderStyle.TAGGED

    def threshold_for(self, entity_type: str, default: float) -> float:
        """The lowest threshold any acting entry for this type asks for, else ``default``.

        Every acting entry (not off) in every table that names the type votes: its own
        threshold, or the deployment ``default`` when it has none (a pattern or keyword
        list, or an entity left at the default). An entry that stands for several policies
        of which one deferred to the default (``combine``) votes the default as well. So an
        entry with no threshold can never be loosened by another's higher one.
        """
        name = entity_type.upper()
        votes: list[float] = []
        for table in (self.entities, self.formats):
            entry = table.get(name)
            if entry is not None and entry.mode is not EntityMode.OFF:
                votes.append(default if entry.threshold is None else entry.threshold)
                if entry._or_default:
                    votes.append(default)
        for custom in self.custom_entities:
            if custom.name == name and custom.mode is not EntityMode.OFF:
                votes.append(default if custom.threshold is None else custom.threshold)
                if custom._or_default:
                    votes.append(default)
        votes.extend(
            default for p in self.patterns if p.name == name and p.mode is not EntityMode.OFF
        )
        votes.extend(
            default for k in self.keywords if k.name == name and k.mode is not EntityMode.OFF
        )
        return min(votes) if votes else default

    def allows(self, text: str) -> bool:
        return text.strip().casefold() in self._allowed

    @property
    def _allowed(self) -> set[str]:
        return {item.strip().casefold() for item in self.allow_list if item.strip()}

    # -- what to ask the service ----------------------------------------------

    def detected_types(self, *, acting: bool = True) -> list[str] | None:
        """What to ask the detector for, or None for "everything it knows".

        Only a narrowing: when the default is on, the set cannot be enumerated —
        an engine's entity list is its own and may grow — so everything is
        requested and the disabled types are dropped here. When the default is
        off, the enabled set *is* enumerable, and sending it saves the detector
        the work. ``acting`` leaves out the ``detect_only`` items, which redaction
        does not need and a condition does.
        """
        if self.default_mode is not EntityMode.OFF:
            return None
        keep = hides if acting else (lambda mode: mode is not EntityMode.OFF)
        return sorted(name for name, entry in self.service_types().items() if keep(entry.mode))

    def ner_asks(self, *, acting: bool = True) -> list[NerAsk]:
        """The one call this policy needs: its engine, its types, its custom labels."""
        keep = hides if acting else (lambda mode: mode is not EntityMode.OFF)
        labels = tuple((c.name, c.label) for c in self.custom_entities if keep(c.mode))
        types = self.detected_types(acting=acting)
        return [NerAsk(self.engine, tuple(types) if types is not None else None, labels)]

    def is_active(self) -> bool:
        """Whether this policy would do anything to a prompt at all."""
        return (
            self.default_mode is not EntityMode.OFF
            or any(hides(entry.mode) for entry in self.service_types().values())
            or any(hides(pattern.mode) for pattern in self.patterns)
            or any(hides(item.mode) for item in self.keywords)
        )

    def finds_anything(self) -> bool:
        """Whether it looks for anything at all (a ``detect_only`` item counts)."""
        return (
            self.default_mode is not EntityMode.OFF
            or any(e.mode is not EntityMode.OFF for e in self.service_types().values())
            or any(p.mode is not EntityMode.OFF for p in self.patterns)
            or any(k.mode is not EntityMode.OFF for k in self.keywords)
        )

    def protects(self) -> set[str]:
        """Entity types this policy does something about. Used to compare two."""
        return {name for name, entry in self.service_types().items() if hides(entry.mode)}

    @classmethod
    def combine(cls, policies: Sequence[RedactionPolicy]) -> RedactionPolicy:
        """Fold an applicable set into the one policy that governs a request.

        The whole safety property of scoping is in the choice of combiners, and
        it is deliberately not a validation rule: **adding a scope can only
        tighten, by construction**. A rule saved wrong is inert rather than
        dangerous, which is the difference between a bug and an incident.

        * **mode** is ``max`` by rank **over the policies that name the type**.
          A policy contributes where it speaks; its ``default_mode`` applies only
          to types *nobody* names. That distinction was found by a test: with the
          default falling through, a group rule about `IBAN_CODE` alone silently
          switched `URL` back on, because the rule's own default outranked the
          deployment's deliberate "off" — reintroducing the exact bug ADR 0037
          exists to fix. An operator who writes a rule about one type has said
          nothing about the others, and the fold now reads it that way.
        * **threshold** is ``min`` over the policies that act on that type. A
          lower threshold catches more spans, so ``min`` is the strict
          direction — and it stops a group rule setting ``PERSON`` to 0.95,
          hiding names the deployment wanted caught at 0.5 while looking like
          it was tightening.
        * **patterns** and **keyword lists** are the union. One more regex or word
          can only find more.
        * **allow_list** is taken from the *first* policy alone, which is always
          the deployment's. It is the one field that weakens, and neither
          combiner is safe: union lets a user exempt what an admin redacts, and
          intersection silently voids the deployment's own exemptions the moment
          any scoped rule carries an empty list. So it is not a per-scope field
          (ADR 0038).
        * **engine** is not folded: policies that choose different engines are
          asked of the service one engine at a time (``EffectivePolicy.asks``) and
          their spans merge, so the folded policy only says what each type's mode is.
        """
        if not policies:
            return cls()
        first, *rest = policies
        if not rest:
            return first

        order = list(EntityMode)

        def fold(tables: Sequence[dict[str, EntityPolicy]]) -> dict[str, EntityPolicy]:
            named = {name for table in tables for name in table}
            out: dict[str, EntityPolicy] = {}
            for name in named:
                # Only the policies that name it. A policy that is silent about a
                # type is silent, not voting for its own default.
                speaking = [table[name] for table in tables if name in table]
                mode = max((entry.mode for entry in speaking), key=order.index)
                acting = [entry for entry in speaking if entry.mode is not EntityMode.OFF]
                thresholds = [entry.threshold for entry in acting if entry.threshold is not None]
                defers = any(entry.threshold is None or entry._or_default for entry in acting)
                # Same-length only if every policy that speaks asks for it: it tells
                # the provider how long the value is, so any scope can veto it and
                # none can impose it.
                style = (
                    PlaceholderStyle.SAME_LENGTH
                    if all(entry.placeholder is PlaceholderStyle.SAME_LENGTH for entry in speaking)
                    else PlaceholderStyle.TAGGED
                )
                folded = EntityPolicy(
                    mode=mode, threshold=min(thresholds) if thresholds else None, placeholder=style
                )
                # An acting entry with no threshold means "the default", which a higher
                # threshold of another policy must not loosen.
                folded._or_default = bool(thresholds) and defers
                out[name] = folded
            return out

        entities = fold([p.entities for p in policies])
        formats = fold([p.formats for p in policies])

        customs: dict[tuple[str, str], CustomEntity] = {}
        for policy in policies:
            for custom in policy.custom_entities:
                key = (custom.name, custom.label)
                held = customs.get(key)
                if held is None:
                    customs[key] = custom
                    continue
                thresholds = [t for t in (held.threshold, custom.threshold) if t is not None]
                defers = (
                    held.threshold is None
                    or custom.threshold is None
                    or held._or_default
                    or custom._or_default
                )
                customs[key] = held.model_copy(
                    update={
                        "mode": max(held.mode, custom.mode, key=order.index),
                        "threshold": min(thresholds) if thresholds else None,
                        "placeholder": (
                            PlaceholderStyle.SAME_LENGTH
                            if held.placeholder
                            is custom.placeholder
                            is PlaceholderStyle.SAME_LENGTH
                            else PlaceholderStyle.TAGGED
                        ),
                    }
                )
                customs[key]._or_default = bool(thresholds) and defers

        patterns: list[CustomPattern] = []
        seen: dict[tuple[str, str], int] = {}
        for policy in policies:
            for pattern in policy.patterns:
                key = (pattern.name, pattern.regex)
                if key not in seen:
                    seen[key] = len(patterns)
                    patterns.append(pattern)
                else:
                    # The same pattern written twice: the stricter mode holds, and the
                    # tagged placeholder vetoes.
                    held_pattern = patterns[seen[key]]
                    patterns[seen[key]] = held_pattern.model_copy(
                        update={
                            "mode": max(held_pattern.mode, pattern.mode, key=order.index),
                            "placeholder": (
                                PlaceholderStyle.TAGGED
                                if PlaceholderStyle.TAGGED
                                in (held_pattern.placeholder, pattern.placeholder)
                                else PlaceholderStyle.SAME_LENGTH
                            ),
                        }
                    )

        keywords: dict[tuple[str, tuple[str, ...], bool], KeywordList] = {}
        for policy in policies:
            for item in policy.keywords:
                ident = (item.name, tuple(item.words), item.case_sensitive)
                held_kw = keywords.get(ident)
                if held_kw is None:
                    keywords[ident] = item
                else:
                    keywords[ident] = held_kw.model_copy(
                        update={
                            "mode": max(held_kw.mode, item.mode, key=order.index),
                            "placeholder": (
                                PlaceholderStyle.SAME_LENGTH
                                if held_kw.placeholder
                                is item.placeholder
                                is PlaceholderStyle.SAME_LENGTH
                                else PlaceholderStyle.TAGGED
                            ),
                        }
                    )

        return cls.model_construct(
            engine=first.engine,
            default_mode=max((p.default_mode for p in policies), key=order.index),
            formats=formats,
            entities=entities,
            custom_entities=list(customs.values()),
            patterns=patterns,
            keywords=list(keywords.values()),
            allow_list=list(first.allow_list),
        )

    def weakens(self, previous: RedactionPolicy, known: Collection[str] | None = None) -> bool:
        """Whether moving from *previous* to this one protects strictly less.

        The direction that has to be explained. Turning protection *on* needs no
        justification — a prompt with no reader trains people to type "x"
        (ADR 0033) — but turning it off, or downgrading a mode, is a decision a
        later review asks about.
        """
        order = list(EntityMode)
        if order.index(self.default_mode) < order.index(previous.default_mode):
            return True
        # `known` matters as much as the named ones: a default downgrade hides
        # exactly where nobody has written a rule, so a caller passes the
        # detector's own list and the comparison covers types neither policy
        # mentions.
        names = (
            set(self.service_types())
            | set(previous.service_types())
            | {k.name for k in self.keywords}
            | {k.name for k in previous.keywords}
            | set(known or ())
        )
        for name in names:
            if order.index(self.mode_for(name)) < order.index(previous.mode_for(name)):
                return True
            # A raised threshold catches fewer spans, so it weakens even though
            # the mode is unchanged — the failure this whole check exists for,
            # dressed as a tightening.
            if self.threshold_for(name, 0.0) > previous.threshold_for(name, 0.0):
                return True
            # A same-length stand-in tells the provider how long the value is.
            if (
                self.placeholder_style_for(name) is PlaceholderStyle.SAME_LENGTH
                and previous.placeholder_style_for(name) is PlaceholderStyle.TAGGED
            ):
                return True
        # Exempting more values is the same decision by another route: an
        # allow-list entry means "never redact this", whatever the detector says.
        return not set(self.allow_list).issubset(previous.allow_list)


class PolicyDefinition(BaseModel):
    """What a policy stores and the API shows: what to look for, never what to do (ADR 0114).

    The two groups stay apart as ever (patterns: ``formats``, ``patterns``, ``keywords``;
    entities: ``entities``, ``custom_entities``, ``engine``), with the detection settings
    (thresholds, placeholder style, allow-list). The **mode** (what to do with what is
    found) belongs to a rule of a pipeline: :meth:`stamp` writes it onto a copy, which is
    the :class:`RedactionPolicy` the request path and the redaction service already speak.
    """

    model_config = ConfigDict(extra="forbid")

    engine: NerEngine | None = None
    formats: dict[str, EntityItem] = Field(default_factory=dict)
    entities: dict[str, EntityItem] = Field(default_factory=dict)
    custom_entities: list[CustomEntityItem] = Field(default_factory=list, max_length=30)
    patterns: list[PatternItem] = Field(default_factory=list)
    keywords: list[KeywordItem] = Field(default_factory=list)
    allow_list: list[str] = Field(default_factory=list)

    @field_validator("formats", "entities")
    @classmethod
    def _upper(cls, value: dict[str, EntityItem]) -> dict[str, EntityItem]:
        return {key.upper(): item for key, item in value.items()}

    @model_validator(mode="after")
    def _distinct_names(self) -> PolicyDefinition:
        for group, names in (
            ("a custom entity", [c.name for c in self.custom_entities]),
            ("a keyword list", [k.name for k in self.keywords]),
        ):
            if len(set(names)) != len(names):
                raise ValueError(f"a name is used twice in this policy ({group})")
        return self

    def names(self) -> set[str]:
        """Every type or label this policy looks for (what an override may name)."""
        return {
            *self.formats,
            *self.entities,
            *(c.name for c in self.custom_entities),
            *(p.name for p in self.patterns),
            *(k.name for k in self.keywords),
        }

    def stamp(
        self, mode: EntityMode, overrides: Mapping[str, EntityMode] | None = None
    ) -> RedactionPolicy:
        """This policy with *mode* on every item, and a rule's per-type overrides on top."""
        over = {k.upper(): v for k, v in (overrides or {}).items()}

        def pick(name: str) -> EntityMode:
            return over.get(name.upper(), mode)

        return RedactionPolicy.model_construct(
            engine=self.engine,
            default_mode=EntityMode.OFF,
            formats={
                n: EntityPolicy(mode=pick(n), placeholder=i.placeholder, threshold=i.threshold)
                for n, i in self.formats.items()
            },
            entities={
                n: EntityPolicy(mode=pick(n), placeholder=i.placeholder, threshold=i.threshold)
                for n, i in self.entities.items()
            },
            custom_entities=[
                CustomEntity(
                    name=c.name,
                    label=c.label,
                    mode=pick(c.name),
                    placeholder=c.placeholder,
                    threshold=c.threshold,
                )
                for c in self.custom_entities
            ],
            patterns=[
                CustomPattern(
                    name=p.name, regex=p.regex, mode=pick(p.name), placeholder=p.placeholder
                )
                for p in self.patterns
            ],
            keywords=[
                KeywordList(
                    name=k.name,
                    words=k.words,
                    case_sensitive=k.case_sensitive,
                    mode=pick(k.name),
                    placeholder=k.placeholder,
                )
                for k in self.keywords
            ],
            allow_list=list(self.allow_list),
        )

    @classmethod
    def from_stored(cls, raw: Mapping[str, Any]) -> PolicyDefinition:
        """A stored policy, tolerating a row written before modes moved to rules."""
        return cls.model_validate(_without_modes(dict(raw)))


def _without_modes(raw: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in raw.items() if k != "default_mode"}
    for table in ("formats", "entities"):
        if isinstance(out.get(table), dict):
            out[table] = {
                k: {a: b for a, b in v.items() if a != "mode"} if isinstance(v, dict) else v
                for k, v in out[table].items()
            }
    for table in ("custom_entities", "patterns", "keywords"):
        if isinstance(out.get(table), list):
            out[table] = [
                {a: b for a, b in v.items() if a != "mode"} if isinstance(v, dict) else v
                for v in out[table]
            ]
    return out


@dataclass(frozen=True, slots=True)
class HidingRule:
    """One matching rule's hiding, in the order the rules apply (ADR 0114).

    ``parts`` are the rule's policies, each stamped with the rule's mode and overrides:
    every part keeps its own thresholds and allow-list, so what one policy exempts is
    exempt in that policy only.
    """

    id: uuid.UUID | None
    name: str
    #: ``admin`` or ``user``: who wrote the rule.
    owner: str
    parts: tuple[RedactionPolicy, ...]
    part_names: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EffectivePolicy:
    """The policy governing one request, and the rule to record against it.

    Lives here rather than beside the resolver that produces it, because the
    redactor that consumes it must not import the resolver — and a shared type in
    the module both already depend on is cheaper than a protocol.
    """

    policy: RedactionPolicy
    #: The narrowest scope whose rule contributed, or None when only the
    #: deployment policy applied.
    scope: str | None = None
    rule_id: uuid.UUID | None = None
    #: Every rule that took part in the fold, widest first, administrators'
    #: before the user's own. Only read after detection, to say which rule
    #: decided a type (the redaction log and the per-response summary).
    contributors: tuple[Contributor, ...] = ()
    #: The matching rules that hide, in the order they apply (administrators first). When
    #: present the redactor claims spans rule by rule (first to hide a span decides how)
    #: and ``policy`` is only the strictest-mode fold of them, which the system note reads.
    rules: tuple[HidingRule, ...] = ()
    #: Every hiding rule *in scope* (matched or not) folded into one policy, which only the
    #: system note reads: the note must not come and go with a rule's conditions, or the
    #: provider's prompt cache is lost. None: the note follows ``policy``.
    note_policy: RedactionPolicy | None = None

    def hiding_rules(self) -> tuple[HidingRule, ...]:
        """The rules the redactor applies: the request's own, or the policy as one rule."""
        if self.rules:
            return self.rules
        return (HidingRule(None, "", "admin", (self.policy,)),)

    def needs_observed(self) -> bool:
        """Whether some rule only records what it finds (``detect_only``), so it is asked for."""
        return any(
            e.mode is EntityMode.DETECT_ONLY
            for rule in self.rules
            for part in rule.parts
            for e in part.service_types().values()
        ) or any(
            p.mode is EntityMode.DETECT_ONLY
            for rule in self.rules
            for part in rule.parts
            for p in (*part.patterns, *part.keywords)
            if isinstance(p, (CustomPattern, KeywordList))
        )

    def user_pattern_keys(self) -> frozenset[tuple[str, str]]:
        """``(name, regex)`` of the patterns only a user's own rules supply.

        A pattern an administrator also wrote is theirs, not the user's, so it
        keeps its place in overlap resolution.
        """
        mine = {
            (p.name, p.regex)
            for c in self.contributors
            if c.owner == "user"
            for p in c.policy.patterns
        }
        if not mine:
            return frozenset()
        theirs = {
            (p.name, p.regex)
            for c in self.contributors
            if c.owner != "user"
            for p in c.policy.patterns
        }
        return frozenset(mine - theirs)

    def decider_for(self, entity_type: str) -> Contributor | None:
        """The rule whose answer became this type's mode.

        With rules (ADR 0114) it is the first rule, in order, that names the type with a
        mode that hides or blocks: the one that claims it.
        """
        if self.rules:
            name = entity_type.upper()
            for rule in self.rules:
                for part in rule.parts:
                    if hides(part.mode_for(name)) or part.mode_for(name) is EntityMode.DETECT_ONLY:
                        return Contributor(rule.id, rule.name, rule.owner, part, rule.name)
            return None
        return self._decider_folded(entity_type)

    def _decider_folded(self, entity_type: str) -> Contributor | None:
        """The rule whose answer became this type's mode (a plain fold of policies).

        Mirrors :meth:`RedactionPolicy.combine`: a policy that *names* the type
        votes by its mode and the strictest wins; failing that the pattern of
        that name; failing that the strictest default. A tie goes to the
        earliest contributor, which is the administrator's, so a user rule is
        only ever named when it actually tightened something.
        """
        name = entity_type.upper()
        order = list(EntityMode)
        named = [c for c in self.contributors if name in c.policy.service_types()]
        if named:
            return max(named, key=lambda c: order.index(c.policy.service_types()[name].mode))
        for contributor in self.contributors:
            if any(pattern.name == name for pattern in contributor.policy.patterns) or any(
                item.name == name for item in contributor.policy.keywords
            ):
                return contributor
        defaults = [c for c in self.contributors if c.policy.default_mode is not EntityMode.OFF]
        if defaults:
            return max(defaults, key=lambda c: order.index(c.policy.default_mode))
        return None

    def asks(self, *, acting: bool = True) -> list[NerAsk]:
        """The calls to the redaction service this request needs, one per engine.

        Each contributing policy asks for its own engine and types. Policies of
        the same engine share one call; formats (patterns) go with every call,
        because which engine finds a format can depend on the model (DATE_TIME is
        spaCy's). The redactor merges the spans of the calls, and the folded
        policy's strictest mode applies to each span.
        """
        if not self.contributors:
            return self.policy.ner_asks(acting=acting)
        keep = hides if acting else (lambda mode: mode is not EntityMode.OFF)
        per_engine: dict[str | None, tuple[set[str] | None, dict[str, str]]] = {}
        formats: set[str] = set()
        for contributor in self.contributors:
            policy = contributor.policy
            formats.update(n for n, e in policy.formats.items() if keep(e.mode))
            labels = {c.name: c.label for c in policy.custom_entities if keep(c.mode)}
            types: set[str] = {n for n, e in policy.entities.items() if keep(e.mode)} | set(labels)
            held_types, held_labels = per_engine.get(policy.engine, (set(), {}))
            if policy.default_mode is not EntityMode.OFF:
                per_engine[policy.engine] = (None, {**held_labels, **labels})
            elif types:
                merged = None if held_types is None else held_types | types
                per_engine[policy.engine] = (merged, {**held_labels, **labels})
        if not per_engine:
            return [NerAsk(None, tuple(sorted(formats)), ())]
        asks: list[NerAsk] = []
        for engine in sorted(per_engine, key=lambda e: (e is not None, e or "")):
            wanted, labels = per_engine[engine]
            # Formats go with every call, not only the first: some are backed by the NER
            # model itself (DATE_TIME is spaCy's, and GLiNER maps it from its own label),
            # so which engine finds one depends on the call. The spans merge by range
            # and type, so asking twice costs a little and never double counts.
            ask_types = None if wanted is None else tuple(sorted(wanted | formats))
            asks.append(NerAsk(engine, ask_types, tuple(sorted(labels.items()))))
        return asks

    def policies_of_engine(self, engine: str | None) -> list[str]:
        """Names of the policies that chose this engine (for the 503 that names them)."""
        return [c.name for c in self.contributors if c.policy.engine == engine]


@dataclass(frozen=True, slots=True)
class Contributor:
    """One rule that took part in a request's fold, for attribution.

    ``id`` is None for the deployment's own policy (no rule row behind it).
    """

    id: uuid.UUID | None
    name: str
    #: ``admin`` or ``user``: who wrote the rule.
    owner: str
    policy: RedactionPolicy
    #: The privacy rule's own name, when it differs from ``name`` (the policy's).
    rule_name: str | None = None


#: What a deployment redacts before anybody has written a rule: **nothing**.
#:
#: This reverses ADR 0037, deliberately, and the reasoning is in ADR 0039. That
#: version shipped a policy that protected everything the engine found except
#: four noisy types, on the argument that the failure direction must be
#: over-protection. Two things were wrong with it. It made the deployment policy
#: a *special* object — not a rule, edited on its own screen, folded in ahead of
#: the rules — so "what applies here" had two answers with different shapes. And
#: a filter nobody chose is a filter nobody has thought about: the measured
#: outcome was ordinary Italian requests arriving at the provider with the verb
#: replaced by a placeholder.
#:
#: Redaction is now off until somebody says otherwise, and *saying otherwise* is
#: one thing — writing a rule. A deployment that wants everything protected
#: writes one rule, scoped to `all`, and can see it on the screen next to every
#: other rule.
DEFAULT_REDACTION_POLICY = RedactionPolicy()


class ExtractorSettings(BaseModel):
    """The local document extraction service (`/v1/ocr`'s local backend).

    Its own section rather than a field on the redaction settings, even though
    both are served by one image today: they are two services that happen to
    share a build, and a deployment scaling one without the other should not
    have to edit the other's address.
    """

    #: Where the service is. A provider row's own Base URL wins over this, so a
    #: deployment can run more than one extractor; this is the default the
    #: plugin's rows fall back to.
    endpoint: str = "http://extractor:8080"

    #: How long one document may take to read, in seconds
    #: (``GATEWAY_EXTRACTOR__TIMEOUT_SECONDS``). Deliberately its own setting and
    #: far longer than the 10 s the control-plane client allows OIDC discovery
    #: and the like: markitdown reads a 50-page PDF in 20-30 s, and a client
    #: that gives up at 10 s turns a successful extraction into a 502. When it
    #: fires, the gateway logs a WARN naming this setting and the elapsed time.
    timeout_seconds: float = Field(default=180.0, gt=0)


class TranscriptionSettings(BaseModel):
    """Speech to text (`POST /v1/audio/transcriptions`, ``/translations``).

    An upload is spooled by the web layer (to memory up to 1 MB, then to a
    temporary file), copied into memory as bytes for the provider call, and
    dropped when the request ends. So a request holds up to
    ``max_upload_bytes`` in memory for as long as the provider takes (25 MB by
    default; concurrent requests multiply it), and the disk holds at most that
    plus the form framing while it is received. These settings are the bounds
    that keep one upload from holding a worker, and the one policy switch
    redaction needs (docs/redaction.md).
    """

    #: Largest file accepted, in bytes (``GATEWAY_TRANSCRIPTION__MAX_UPLOAD_BYTES``).
    #: 413 beyond it. 25 MB is OpenAI's own limit, which is what clients are
    #: written against; a provider that accepts more can have it raised here.
    max_upload_bytes: int = Field(default=25 * 1024 * 1024, gt=0)
    #: How long the provider may take, in seconds
    #: (``GATEWAY_TRANSCRIPTION__TIMEOUT_SECONDS``). The shared upstream client
    #: has no read timeout at all, because a stream idles between tokens; a
    #: transcription is one long silent request, so it gets its own.
    timeout_seconds: float = Field(default=300.0, gt=0)
    #: Whether a caller under an *active* redaction rule may transcribe at all
    #: (``GATEWAY_TRANSCRIPTION__ALLOWED_UNDER_REDACTION``). Audio cannot be
    #: screened before it reaches the provider, so for such a caller the route
    #: delivers the one thing the rule exists to prevent. True by default, so
    #: nothing changes on upgrade; an operator who needs the guarantee sets
    #: false and the route refuses those callers with 403.
    allowed_under_redaction: bool = True


class SpeechSettings(BaseModel):
    """Bounds for text to speech (``POST /v1/audio/speech``).

    Synthesis is a non-streamed provider call. The shared upstream client has
    no read timeout for streams, so speech gets its own total deadline and a
    character limit before any provider work or accounting reservation.
    """

    #: Most input characters accepted in one request
    #: (``GATEWAY_SPEECH__MAX_INPUT_CHARACTERS``).
    max_input_characters: int = Field(default=10_000, gt=0)
    #: How long the provider may take, in seconds
    #: (``GATEWAY_SPEECH__TIMEOUT_SECONDS``).
    timeout_seconds: float = Field(default=300.0, gt=0)

    @model_validator(mode="before")
    @classmethod
    def _empty_means_default(cls, data: object) -> object:
        """A variable set to "" (a compose passthrough of an unset one) is not set."""
        if isinstance(data, dict):
            return {name: value for name, value in data.items() if value != ""}
        return data


class RequestLimitSettings(BaseModel):
    """How large a request body may be, refused with 413 before it is parsed.

    Enforced ahead of authentication, so these also bound what a caller with no
    valid credentials can make a worker buffer (audit 2026-11, M9).
    """

    #: ``/v1`` JSON routes (``GATEWAY_REQUEST_LIMITS__MAX_V1_BODY_BYTES``). Chat
    #: and embeddings carry base64 images and long documents, so this is large.
    max_v1_body_bytes: int = Field(default=64 * 1024 * 1024, gt=0)
    #: ``/api``, ``/auth`` and ``/scim`` (``GATEWAY_REQUEST_LIMITS__MAX_API_BODY_BYTES``):
    #: management calls, whose biggest body is a group import.
    max_api_body_bytes: int = Field(default=4 * 1024 * 1024, gt=0)


class RerankSettings(BaseModel):
    """Reranking (`POST /v1/rerank`): the bounds on one call.

    A reranker scores every document against the query, so cost and latency
    grow with what is sent; these keep one request from monopolising an
    upstream. Both are refused with a 400 naming the limit.
    """

    #: Most documents per call (``GATEWAY_RERANK__MAX_DOCUMENTS``). 1000 is
    #: Cohere's ceiling, which is what clients are written against.
    max_documents: int = Field(default=1000, gt=0)
    #: Most text per call, query and documents together, in UTF-8 bytes
    #: (``GATEWAY_RERANK__MAX_TOTAL_BYTES``). 2 MiB by default.
    max_total_bytes: int = Field(default=2 * 1024 * 1024, gt=0)


class RedactionSettings(BaseModel):
    """Redaction/guardrail layer.

    Phase 1 ships ``noop``. ``http`` calls an out-of-process detection service
    (Presidio in Phase 2) — never in-process, because spaCy inference is
    CPU-bound and synchronous and would stall every concurrent stream on the
    worker. See ADR 0012
    """

    # Not a Literal: third-party engines register through the `llmp.redactors`
    # entry point and their names cannot be enumerated here (ADR 0026). Validated
    # at startup by the registry, which refuses an unknown name and lists what is
    # installed — rather than falling back to noop.
    engine: str = "noop"
    endpoint: str = ""
    #: How long the gateway waits for the detection service. NER over a large tool
    #: result (a LaTeX file, say) takes well over the old 5 s, and a timeout refuses
    #: the request, so the default is generous.
    timeout_seconds: float = 30.0
    #: The Detectors tab's per-engine switches. None: not decided, ``presidio_ner`` applies.
    #: False makes an ask that needs that engine fail closed (503 naming the policy).
    spacy_enabled: bool | None = None
    gliner_enabled: bool | None = None

    # Keyed HMAC secret for placeholder derivation. Must be stable for as long as
    # the transcripts it labelled are kept: rotating it re-labels every entity.
    placeholder_key: SecretStr = SecretStr("")

    # When the detection service errors or times out: fail_open forwards the
    # unredacted prompt, fail-closed returns 502. Default closed, because a
    # redaction layer that silently stops redacting is worse than an outage.
    fail_open: bool = False

    language: str = "en"
    score_threshold: float = 0.5
    # Nullable because the detector's deployment default remains authoritative
    # until an administrator makes an explicit console decision.
    presidio_pattern_matching: bool | None = None
    presidio_ner: bool | None = None
    #: Superseded by ``policy`` and kept because deployments set it. When
    #: present it *is* the policy: exactly these types, anonymised and restored,
    #: everything else off. One rule rather than two mechanisms that can
    #: disagree — and the console shows the result either way.
    entity_types: list[str] | None = None
    #: Per-entity policy: which types are acted on, how, and how sure the
    #: detector must be (ADR 0037). Overridden by the newest ``redaction_config``
    #: row when the console has set one; this is the deployment's fallback.
    policy: RedactionPolicy = Field(
        default_factory=lambda: DEFAULT_REDACTION_POLICY.model_copy(deep=True)
    )

    # Swap placeholders back to real values in the response. See the asymmetry
    # note in llmp_shared.redaction.
    restore_in_response: bool = True
    # Also restore inside a tool call's arguments, so a tool the model calls
    # receives the real value it was told about by placeholder. Only in effect
    # while ``restore_in_response`` is on: arguments are part of the response.
    restore_in_tool_arguments: bool = True

    # Detection results cached per process, keyed by a hash of the text. On turn
    # 40 the client resends all 40 messages; without this, inference re-runs over
    # the whole history every turn. Safe as a pure optimisation — detection is a
    # function of the text, and placeholders are derived afterwards. 0 disables.
    cache_size: int = 2048

    @field_validator("endpoint")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @model_validator(mode="after")
    def _entity_types_become_the_policy(self) -> RedactionSettings:
        """``GATEWAY_REDACTION__ENTITY_TYPES`` still means what it always did.

        Translated into a policy rather than consulted beside one: two
        mechanisms deciding the same question is how a deployment ends up
        redacting something the screen says it does not.
        """
        if self.entity_types is not None and "policy" not in self.model_fields_set:
            self.policy = RedactionPolicy(
                default_mode=EntityMode.OFF,
                entities={name: EntityPolicy() for name in self.entity_types},
            )
        return self

    @model_validator(mode="after")
    def _check_http_engine(self) -> RedactionSettings:
        if self.engine == "http":
            if not self.endpoint:
                raise ValueError("redaction.endpoint is required when engine='http'")
            if not self.placeholder_key.get_secret_value():
                raise ValueError("redaction.placeholder_key is required when engine='http'")
        return self


class AccountingSettings(BaseModel):
    """Whether this deployment keeps a ledger at all.

    Off, the gateway is a plain proxy with model discovery, access control and
    redaction, and it writes no ``usage_records``. That is a real deployment
    shape — somebody who wants routing and key management and has no interest
    in what anything cost — and pretending otherwise meant they paid for two
    writes per request to fill a table nobody would read.

    **Off is not "record zero".** No row is written, because a row saying a
    request cost nothing is indistinguishable from one where the arithmetic
    failed, and this project's whole posture on money is that a gap must be
    visible as a gap. Reports say metering is off rather than showing an empty
    table that looks like an idle week.

    The one thing it cannot coexist with is quotas — see
    :meth:`Settings._check_accounting`.
    """

    enabled: bool = True


class QuotaSettings(BaseModel):
    enabled: bool = True

    # Sliding windows are approximated with fixed buckets. The window edge is
    # accurate to one bucket, and a window is covered by at most
    # window/granularity keys, read in a single MGET. See
    # ADR 0009
    min_bucket_seconds: int = 1
    max_buckets_per_window: int = 60

    # Reserve-then-settle: what we assume a request may cost before we know.
    # Too low and concurrent requests can collectively overshoot a limit; too
    # high and users are refused while under budget.
    default_max_output_tokens: int = 4096
    # Prompt tokens are counted locally before the call, so only the completion
    # needs assuming.
    # The same question for server-side web search, which is charged per search
    # on top of tokens (ADR 0058). Used when a request asks for the tool
    # without capping it — and, on the surfaces whose tool definition has a cap
    # field, *written into* the outgoing request, so the number reserved is a
    # bound that actually holds rather than a guess that looks like one.
    default_max_web_searches: int = 5

    # Valkey is a rebuildable cache, never the ledger. If it is unreachable we
    # fall back to exact PostgreSQL aggregates: slower, but correct, and the
    # gateway keeps serving. ADR 0006.
    fallback_to_database: bool = True
    # If both stores fail: refuse (safe for the budget) or allow (safe for
    # availability).
    fail_open: bool = False


class MetricsSettings(BaseModel):
    """``GET /metrics``, Prometheus text format (docs/metrics.md).

    Off by default. On, the one access rule is a bearer token: the route is
    not behind the console's session or an API key, because a scraper has
    neither. The token is required rather than optional so that switching the
    endpoint on can never publish it: the proxy reaches the gateway, and the
    world reaches the proxy.
    """

    enabled: bool = False
    #: The bearer token a scraper sends (``Authorization: Bearer <token>``).
    token: str = ""
    #: Where prometheus_client keeps one file per worker process, so that a
    #: scrape reports the whole container rather than the worker that happened
    #: to answer. Empty means ``PROMETHEUS_MULTIPROC_DIR`` if set, else a fresh
    #: temporary directory. Emptied at every start of ``gateway serve``, so it
    #: must be a directory nothing else uses.
    multiproc_dir: str = ""
    #: How often a worker refreshes the gauges that are sampled rather than
    #: counted (pool use, dependency health, active callers).
    sample_seconds: float = Field(default=10.0, gt=0)

    @model_validator(mode="after")
    def _token_with_enabled(self) -> MetricsSettings:
        if self.enabled and len(self.token) < 16:
            raise ValueError(
                "GATEWAY_METRICS__ENABLED needs GATEWAY_METRICS__TOKEN, at least 16 "
                "characters (openssl rand -hex 32): the endpoint is never served open."
            )
        return self


class AnthropicSettings(BaseModel):
    """How chat completions are served by an Anthropic provider.

    A model behind the ``anthropic`` plugin is called on Anthropic's native
    ``/v1/messages`` and the exchange is translated both ways
    (``gateway.translate``), because Anthropic's own OpenAI-compatible endpoint
    has no prompt caching, no thinking signatures and no PDFs.
    """

    #: ``auto`` puts up to four cache breakpoints on the request (the last tool,
    #: the last system block and the last two user-role turns); ``off`` adds none
    #: and forwards only ``cache_control`` the client wrote itself. Cache writes
    #: are billed above the input rate (1.25x for the 5-minute TTL, 2x for 1
    #: hour) and reads far below it (0.1x on most models), so ``auto`` pays off
    #: from the second request inside the TTL and costs a little extra on a
    #: prompt that is never repeated.
    prompt_cache: Literal["auto", "off"] = "auto"
    #: Lifetime of the automatic breakpoints. ``1h`` suits long agent loops and
    #: bills the write at 2x; the ledger has one cache-write price per model, so
    #: price it for the TTL in use.
    prompt_cache_ttl: Literal["5m", "1h"] = "5m"
    #: ``max_tokens`` is mandatory on Anthropic. When the caller sent none and
    #: the model row has no ``max_output_tokens``, this is used.
    default_max_tokens: int = 8192
    #: How long the thinking blocks of a tool-calling reply are kept so that the
    #: next request of the loop can send them back (Anthropic requires it).
    thinking_ttl_seconds: int = 3600


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="GATEWAY_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment: Literal["dev", "staging", "production"] = "dev"
    log_level: str = "INFO"
    log_json: bool = True

    # The first administrator of an OIDC-only deployment (ADR 0088 draft).
    # The first browser sign-in whose *verified* email is this address, while
    # no active administrator exists, is made one. Inert once any administrator
    # exists, so leaving it set is harmless; PYSTINO_BOOTSTRAP_ADMIN_EMAIL in
    # .env writes it. It replaces `gateway passwd --admin`, which needed the
    # local-password door.
    bootstrap_admin_email: str = ""

    # The operator directory of the provider catalogue (backlog P4): YAML files
    # that override the built-in entries field by field and may add providers.
    # Empty means "the default, /etc/pystino/providers.d, if it exists"; a value
    # that is set must exist, so a typo in the mount stops the gateway rather
    # than quietly serving the built-in catalogue. Read once at startup.
    providers_dir: str = ""

    # Serve `/docs` and `/openapi.json` (``GATEWAY_DOCS_ENABLED``). Off: the
    # schema names every management route and would be public. For development.
    docs_enabled: bool = False

    database_url: str = "postgresql+asyncpg://gateway:gateway@localhost:5432/gateway"
    database_pool_size: int = 10
    database_max_overflow: int = 20
    database_echo: bool = False

    # Valkey (BSD-3, LF). Wire-compatible with Redis, so the redis-py client and
    # the redis:// scheme are still what you use. ADR 0006.
    valkey_url: str = "redis://localhost:6379/0"

    # Calendar boundaries for billing periods and calendar quotas are computed in
    # this timezone, not UTC. An organisation's January starts at midnight locally, and
    # a UTC boundary misallocates an hour of spend at each end of every month.
    # One implementation serves both, which is what makes a monthly budget and a
    # monthly report agree (ADR 0024, ADR 0025).
    billing_timezone: str = "Europe/Rome"

    # All money is denominated in this currency. Prices in any other currency are
    # rejected rather than silently converted, because a wrong exchange rate
    # produces plausible-looking wrong invoices. ADR 0008.
    billing_currency: str = "EUR"

    # Encrypts provider API keys at rest (ADR 0027). Comma-separated: the first
    # value encrypts, any of them decrypts, which is what makes rotation a
    # rolling restart rather than re-entering every provider credential.
    #
    # Deliberately separate from session_secret: rotating session signing must
    # not destroy stored provider keys.
    secret_key: SecretStr = SecretStr("")

    # `GATEWAY_SHOW_API_KEYS`: a new API key is also stored encrypted with
    # `secret_key`, and its owner can see it again in the console after signing
    # in again (stored_keys.py). Off by default because it changes what a leak
    # costs: with the hash alone, the database and the encryption key together
    # still give no usable key. The hash stays the only thing that authenticates.
    show_api_keys: bool = False

    # Signs management session cookies.
    session_secret: SecretStr = SecretStr("")
    session_ttl_seconds: int = 8 * 3600
    session_cookie_name: str = "gw_session"
    session_cookie_secure: bool = True
    # Other applications' session cookies on this same origin that signing out
    # here also expires — the chat's, on the Pystino stack — so that signing
    # out of one never leaves the other signed in (`name` or `name:path`).
    logout_also_clear_cookies: list[str] = []

    api_key_prefix: str = "gwk"

    # -- console (ADR 0023) ---------------------------------------------------
    #
    # Two independent gates, deliberately. The image may be built without the
    # console at all (`ARG INCLUDE_CONSOLE=false`), in which case there are no
    # assets to serve; and an operator may want it off on an image that has them,
    # without a rebuild. Neither gate can half-open: no assets means no route,
    # whatever the flag says.
    console_enabled: bool = True
    # Where the built SPA lives inside the image. Empty means "look next to the
    # package", which is where the Dockerfile puts it.
    console_dir: str = ""

    # How often the in-flight assistant text is flushed to the database while
    # streaming. Mobile clients get suspended mid-generation; a response that
    # only ever existed in the stream is lost. ADR 0007.
    transcript_flush_seconds: float = 2.0
    transcript_flush_chars: int = 2048
    persist_transcripts: bool = True
    # How long a finished reply's text is kept on its usage row. The text is
    # there so a suspended client can recover an answer, which is a matter of
    # minutes; the row itself (tokens, cost) is kept regardless. 0 keeps the
    # text forever, which is the behaviour before this setting existed.
    transcript_retention_hours: float = Field(default=24.0, ge=0)
    transcript_sweep_seconds: float = Field(default=600.0, gt=0)

    request_id_header: str = "x-request-id"

    upstream: UpstreamSettings = Field(default_factory=UpstreamSettings)
    oidc: OIDCSettings = Field(default_factory=OIDCSettings)
    access: AccessSettings = Field(default_factory=AccessSettings)
    smtp: SmtpSettings = Field(default_factory=SmtpSettings)
    chat: ChatSettings = Field(default_factory=ChatSettings)
    local_auth: LocalAuthSettings = Field(default_factory=LocalAuthSettings)
    idp: IdPSettings = Field(default_factory=IdPSettings)
    redaction: RedactionSettings = Field(default_factory=RedactionSettings)
    extractor: ExtractorSettings = Field(default_factory=ExtractorSettings)
    transcription: TranscriptionSettings = Field(default_factory=TranscriptionSettings)
    speech: SpeechSettings = Field(default_factory=SpeechSettings)
    request_limits: RequestLimitSettings = Field(default_factory=RequestLimitSettings)
    rerank: RerankSettings = Field(default_factory=RerankSettings)
    quota: QuotaSettings = Field(default_factory=QuotaSettings)
    accounting: AccountingSettings = Field(default_factory=AccountingSettings)
    anthropic: AnthropicSettings = Field(default_factory=AnthropicSettings)
    metrics: MetricsSettings = Field(default_factory=MetricsSettings)

    @model_validator(mode="after")
    def _check_accounting(self) -> Settings:
        """Quotas without a ledger are limits that can never fire.

        The counter store is a cache, not the record: it is rebuilt from
        ``usage_records`` (which is why flushing Valkey alone does not reset a
        limit). With accounting off there is nothing to rebuild from, so every
        counter would come back at zero and every ceiling would silently pass —
        a quota that refuses nobody, which is worse than no quota at all
        because somebody configured it and believes it works.

        Refused at startup rather than warned about, for the reason ground rule
        3 exists: this is the accounting path, and a wrong answer here is a
        wrong invoice or an unenforced limit rather than a stack trace.
        """
        if self.quota.enabled and not self.accounting.enabled:
            raise ValueError(
                "quota.enabled requires accounting.enabled: quota counters are rebuilt "
                "from usage_records, so with no ledger every limit would silently "
                "never fire. Set GATEWAY_QUOTA__ENABLED=false as well to run "
                "unmetered."
            )
        return self

    @field_validator("billing_currency")
    @classmethod
    def _upper(cls, value: str) -> str:
        return value.upper()

    def secret_key_list(self) -> list[str]:
        """Encryption keys, newest first. Empty when none is configured."""
        raw = self.secret_key.get_secret_value()
        return [part.strip() for part in raw.split(",") if part.strip()]

    @model_validator(mode="after")
    def _shown_keys_need_an_encryption_key(self) -> Settings:
        """Refused in every environment: without a key, creating an API key
        would fail at the moment a user asks for one."""
        if self.show_api_keys and not self.secret_key_list():
            raise ValueError(
                "GATEWAY_SHOW_API_KEYS is on but GATEWAY_SECRET_KEY is empty: the "
                "stored copies of API keys are encrypted with it. Set "
                "GATEWAY_SECRET_KEY, or set GATEWAY_SHOW_API_KEYS=false."
            )
        return self

    @model_validator(mode="after")
    def _production_requires_secrets(self) -> Settings:
        if self.environment == "production":
            missing: list[str] = []
            if not self.session_secret.get_secret_value():
                missing.append("GATEWAY_SESSION_SECRET")
            # Provider credentials live in the database from ADR 0027 onwards,
            # and they cannot be stored without this.
            if not self.secret_key.get_secret_value():
                missing.append("GATEWAY_SECRET_KEY")
            if missing:
                raise ValueError(f"missing required settings in production: {', '.join(missing)}")
        return self

    @model_validator(mode="after")
    def _admin_claim_pair(self) -> Settings:
        """ADR 0093 §1.1, refusal 2: half a claim pair is certainly a typo."""
        has_claim = bool(self.oidc.admin_claim)
        has_values = bool(self.oidc.admin_claim_values)
        if has_claim != has_values:
            raise ValueError(
                "GATEWAY_OIDC__ADMIN_CLAIM and GATEWAY_OIDC__ADMIN_CLAIM_VALUES must be "
                "set together, or not at all: set both, or delete both."
            )
        return self

    @model_validator(mode="after")
    def _production_requires_an_admin_rule(self) -> Settings:
        """ADR 0093 §1.1, refusal 1: an external IdP with no admin rule locks
        everyone out at the first sign-in — refused here, not found at 2am.

        Gated to production for the reason `_production_requires_secrets` is:
        `OIDCSettings()`'s own defaults (`kind="generic"`, no rule set) are
        exactly what hundreds of unrelated unit tests construct, and none of
        them are a deployment.
        """
        if (
            self.environment == "production"
            and self.oidc.kind != "authelia"
            and not self.oidc.admin_email_list()
            and not (self.oidc.admin_claim and self.oidc.admin_claim_values)
        ):
            raise ValueError(
                "an external identity provider needs an admin rule: set "
                "OIDC_ADMIN_EMAIL, or OIDC_ADMIN_CLAIM with OIDC_ADMIN_CLAIM_VALUE, "
                "in .env (./configure --admin-email / --admin-claim)"
            )
        return self

    @model_validator(mode="after")
    def _production_requires_accepted_clients(self) -> Settings:
        """ADR 0093 §1.1, refusal 6: an audience with no client allowlist would
        accept a token minted for any purpose by any client that can reach the
        issuer — the `azp`/`client_id` check this backs (ADR 0093 §2) has
        nothing to check against otherwise."""
        if (
            self.environment == "production"
            and self.oidc.access_token_audience
            and not self.oidc.accepted_client_list()
        ):
            raise ValueError(
                "GATEWAY_OIDC__ACCEPTED_CLIENTS must name the clients allowed to use "
                "GATEWAY_OIDC__ACCESS_TOKEN_AUDIENCE (the console, chat and machine "
                "client ids) when an audience is set. Compose fills this from "
                "OIDC_CONSOLE_CLIENT_ID, OIDC_CHAT_CLIENT_ID and "
                "OIDC_MACHINE_CLIENT_ID; a hand-run gateway sets "
                "GATEWAY_OIDC__ACCEPTED_CLIENTS itself."
            )
        return self

    @model_validator(mode="after")
    def _no_mode_to_read_any_more(self) -> Settings:
        """ADR 0096 (amended): the capability mode is gone as a rule.

        The 0.7.x baseline refusal ("env baseline `groups` + machine client
        not accepted") read a mode that no longer gates anything — the
        setting is the default new groups are created with now, so a
        baseline mismatch could not make a restriction fail silently. What
        stands is the folded-default machinery and, for a machine client the
        deployment does not accept, the startup warning below and the
        resolver's once-per-change ERROR when an active group has the flag
        off (`oidc_policy.refresh_once`)."""
        return self


@lru_cache
def get_settings() -> Settings:
    """Process-wide settings singleton.

    Cached so that importing modules can call it freely. Tests clear the cache
    via the ``settings`` fixture rather than mutating the object.
    """
    return Settings()


#: The two composes' conventional console and chat client ids. `startup_warnings`
#: falls back to these when the deployment did not name its own: without them
#: a default Pystino-only stack (accepted `pystino-console`, console id unset)
#: would warn on every start about a machine client it was never given.
_CONSOLE_CLIENT_FALLBACK = "pystino-console"
_CHAT_CLIENT_FALLBACK = "cerea"


def startup_warnings(settings: Settings) -> list[str]:
    """Advisory only (ADR 0093 §1.1, refusal 7) — logged by the caller, at
    every start; nothing here refuses to start. Kept as a pure function of
    ``settings`` rather than a model validator, so the messages are testable
    without capturing a logger, and so a `Settings()` built for a unit test
    never has to see them.
    """
    warnings: list[str] = []
    if settings.oidc.link_by_email:
        warnings.append(
            "OIDC_LINK_BY_EMAIL is on: a first sign-in with a verified email will "
            "attach to the existing non-admin account with that address. Turn it "
            "off when the transition is done."
        )
    if settings.bootstrap_admin_email and settings.oidc.kind != "authelia":
        warnings.append(
            "PYSTINO_BOOTSTRAP_ADMIN_EMAIL is set but OIDC_KIND is not authelia: the "
            "bootstrap admin is honoured only with the bundled Authelia, so this "
            "variable is ignored. Grant admin with OIDC_ADMIN_EMAIL, OIDC_ADMIN_CLAIM, "
            "the console, or `pystino admin grant`."
        )
    if settings.oidc.access_token_audience and not settings.oidc.chat_client_id:
        warnings.append(
            "GATEWAY_OIDC__ACCESS_TOKEN_AUDIENCE is set but GATEWAY_OIDC__CHAT_CLIENT_ID "
            "is not: POST /v1/session/announce refuses every token until it is set, "
            "which means every chat login fails closed."
        )
    machine = settings.oidc.machine_client_id
    accepted = settings.oidc.accepted_client_list()
    # ADR 0096: a likely misnamed machine client. The allowlist holds a
    # client that is neither the console's nor the chat's — the GitLab-uid
    # shape, where the audience list names the machine's app but nothing told
    # the gateway which accepted client the machine is — while the machine
    # client itself is not accepted. The code_agents restriction then cannot
    # reach machine tokens. Advisory only: a deployment without machines
    # starts clean, and the folded-`groups` cases fail loudly elsewhere.
    console_id = settings.oidc.client_id or _CONSOLE_CLIENT_FALLBACK
    chat_id = settings.oidc.chat_client_id or _CHAT_CLIENT_FALLBACK
    others = [name for name in accepted if name not in (console_id, chat_id)]
    if others and machine and machine not in accepted:
        warnings.append(
            f"GATEWAY_OIDC__ACCEPTED_CLIENTS accepts {', '.join(others)} besides "
            f"the console and chat clients, but GATEWAY_OIDC__MACHINE_CLIENT_ID="
            f"{machine!r} is not accepted: likely a misnamed machine client — "
            "the code_agents restriction won't reach machine tokens until "
            "GATEWAY_OIDC__MACHINE_CLIENT_ID names the right client."
        )
    return warnings
