"""SQLAlchemy 2.0 ORM models.

Ledger design notes:

* ``usage_records`` is the ledger of record. Valkey counters are a rebuildable
  cache derived from this table, never the other way round (ADR 0006).
* A usage row is created **before** the upstream call and finalised after, so
  that a stream interrupted by a suspended mobile client still leaves both the
  accrued usage and the partial assistant text on disk (ADR 0007).
* Cost is computed and **stored** at request time, together with the id of the
  price row that produced it. Re-pricing a model must never rewrite history, and
  an auditor must be able to see which price was applied.
* Identity foreign keys are nullable with ``ON DELETE SET NULL`` so that erasing
  a user under GDPR Art. 17 does not require deleting or falsifying the
  financial ledger.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, ClassVar

import sqlalchemy as sa
from sqlalchemy import (
    DDL,
    JSON,
    Boolean,
    CheckConstraint,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    event,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from gateway.periods import PeriodKind
from gateway.types import Money, TZDateTime, utcnow

#: The prefix a private (BYOK) model carries on every /v1 surface.
MY_PREFIX = "my/"


class Base(DeclarativeBase):
    # Map bare Python annotations onto our safe column types, so that a
    # `Mapped[Decimal]` can never accidentally become a float column.
    type_annotation_map: ClassVar[dict[object, object]] = {
        Decimal: Money,
        datetime: TZDateTime,
    }


def _enum(python_type: type[enum.Enum], name: str) -> Enum:
    """Portable enum column: VARCHAR + CHECK rather than a native PG type.

    Native PostgreSQL enums need CREATE TYPE and make every future value
    addition a migration with a lock. Values here are stable identifiers, and a
    CHECK constraint gives the same protection.
    """
    return Enum(
        python_type,
        name=name,
        native_enum=False,
        length=32,
        values_callable=lambda cls: [member.value for member in cls],
        validate_strings=True,
    )


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(primary_key=True, default=uuid.uuid4)


class MembershipRole(enum.StrEnum):
    MEMBER = "member"
    ADMIN = "admin"


class GroupSource(enum.StrEnum):
    OIDC = "oidc"
    MANUAL = "manual"


class MembershipSource(enum.StrEnum):
    """Who put this person in this group (ADR 0057).

    The load-bearing distinction: a directory may take away what it granted,
    and may not take away what an administrator granted. Provenance is
    per-membership rather than per-group because both kinds occur in the same
    group — a directory grants "engineering" to forty people and an
    administrator adds the contractor who is not in the directory's copy of it.
    """

    #: Granted by an identity provider's answer, and revocable by it.
    OIDC = "oidc"
    #: Granted here, by an administrator or the CLI. Never removed by a login.
    MANUAL = "manual"


class GroupSync(enum.StrEnum):
    """How far an identity provider's answer about groups reaches (ADR 0057).

    Modelled on Keycloak's mapper sync modes, because the question is the same
    one and operators already know the vocabulary. What the three modes govern
    is narrower than it looks: a directory's answer only ever reaches the
    memberships it granted (``MembershipSource.OIDC``). What an administrator
    granted is untouched by all three.
    """

    #: The directory's answer wins on every login. What this gateway has always
    #: done, and the default, because revoking a group in the directory has to
    #: revoke the ability to bill it.
    EVERY_LOGIN = "every_login"
    #: Applied when the account first appears here, and never again. Groups are
    #: seeded from the directory and administered afterwards.
    FIRST_LOGIN = "first_login"
    #: The directory never sets membership at all — not even for a new account.
    #: For a deployment that uses SSO to authenticate and decides authorisation
    #: itself; a new user arrives with no groups and cannot bill until an
    #: administrator puts them in one.
    NEVER = "never"


class LimitScope(enum.StrEnum):
    GLOBAL = "global"
    GROUP = "group"
    USER = "user"
    API_KEY = "api_key"


class LimitAppliesTo(enum.StrEnum):
    """Who a rule's budget belongs to (ADR 0098).

    ``aggregate`` is every rule that existed before: one budget for the whole
    scope, every member's usage together. ``each_member`` is only meaningful
    for group scope: one budget per member, each counting only what that
    member had billed to the group. ``each_user`` is only meaningful for
    global scope: one budget per person, each counting everything that person
    spent through any group, personally or on an API key they own.
    """

    AGGREGATE = "aggregate"
    EACH_MEMBER = "each_member"
    EACH_USER = "each_user"


class LimitMetric(enum.StrEnum):
    """What a quota rule counts.

    Three of these are *what a request consumed*. The fourth counts a thing the
    gateway **did**, and it is the only one that is deliberately not money.

    A value added here needs no migration: ``_enum`` stores these as VARCHAR
    with no CHECK, precisely so that a new metric is not a locking DDL change.
    """

    REQUESTS = "requests"
    TOKENS = "tokens"  # total_tokens, i.e. prompt + completion
    COST = "cost"
    #: Calls this gateway made to a web-search backend of its own — Exa, Jina,
    #: Staan, Linkup — counted. Since the per-request price (`SearchPrice`) they
    #: are also billed in `cost`, but this ceiling still bounds **volume**; the
    #: paragraph below is why the count stayed the metric rather than the money.
    #:
    #: The count was first all there was, because two of the four rates could not be established at
    #: source: Jina publishes no per-token price at all, and Staan's higher
    #: "for AI" tier is neither a documented request parameter nor reported
    #: back in the response. A price table where half the rows are guesses
    #: produces invoices that look right and are wrong — the same failure
    #: ``own_prices_fallback`` exists to make loud. A count is never wrong, and
    #: it is also what a vendor dashboard itemises, so it reconciles without a
    #: currency, a rounding rule or a rate table to drift.
    #:
    #: **What this ceiling does not do: bound spend.** Backends charge wildly
    #: different amounts per request — Exa ``deep-reasoning`` is $15 per 1,000
    #: against ``instant`` at $7, and Linkup ``deep`` is ten times ``flash`` —
    #: so 1,000 requests is a volume anyone can reason about and a bill nobody
    #: can. Every surface that offers or reports this metric has to say so;
    #: leaving an operator to discover it from an invoice is the failure.
    OWN_SEARCH_REQUESTS = "own_search_requests"


class UsageStatus(enum.StrEnum):
    IN_PROGRESS = "in_progress"
    #: Refused by redaction before any provider saw it. Recorded rather than
    #: dropped: nothing was billed, but "this deployment refused 400 prompts last
    #: month" is a number a data-protection review asks for, and a 403 that
    #: leaves no trace cannot produce it.
    BLOCKED = "blocked"
    COMPLETED = "completed"
    CLIENT_DISCONNECTED = "client_disconnected"
    UPSTREAM_ERROR = "upstream_error"


class UsageSource(enum.StrEnum):
    """Where the token counts on a usage row came from.

    ``ESTIMATED`` exists because some upstreams drop the trailing usage frame of
    a stream (LiteLLM issue #25389 does exactly this for vLLM backends, and was
    closed as not-planned). Recording zero in that case would understate spend
    silently, so we count locally and label the row honestly instead.
    """

    UPSTREAM_EXACT = "upstream_exact"
    ESTIMATED = "estimated"
    UNAVAILABLE = "unavailable"


class ApiSurface(enum.StrEnum):
    """Which endpoint a request came in through.

    Four of these are OpenAI's shapes and one is Anthropic's; all of them meter
    identically, which is the point of recording the difference rather than
    letting each route keep its own books.
    """

    CHAT_COMPLETIONS = "chat_completions"
    EMBEDDINGS = "embeddings"
    RESPONSES = "responses"
    MESSAGES = "messages"
    IMAGES = "images"
    #: Document extraction, `POST /v1/ocr`: the Cortecs and Mistral shape,
    #: served either by an upstream OCR model or by this deployment's own
    #: extractor. Metered by the page rather than the token.
    OCR = "ocr"
    #: Speech to text, `POST /v1/audio/transcriptions`. Metered by the second
    #: of audio (`usage_records.audio_seconds`), priced per minute.
    TRANSCRIPTION = "transcription"
    #: Live speech to text, `GET /v1/realtime?intent=transcription` (ADR 0146):
    #: one WebSocket session, one row, metered by the audio seconds received.
    #: No DDL: the column is VARCHAR(32) with no CHECK (see migration 0075).
    TRANSCRIPTION_REALTIME = "transcription_realtime"
    #: Text to speech, `POST /v1/audio/speech`. The input text is metered like
    #: a prompt; the provider returns an audio file rather than a JSON usage body.
    SPEECH = "speech"
    #: A web search this gateway ran itself, `POST /v1/search`. The only
    #: surface metered by a count first: `own_search_requests`, for the reasons
    #: on `LimitMetric.OWN_SEARCH_REQUESTS`. It is billed per request too, at the
    #: backend's `SearchPrice`, and unpriced until an administrator sets one.
    SEARCH = "search"
    #: `POST /v1/decisions` and `POST /v1/systemone` (ADR 0100): typed
    #: questions about a piece of text, answered with calibrated
    #: probabilities. One surface for both routes, because they differ in the
    #: shape of the body and not in what is metered.
    DECISIONS = "decisions"
    #: `POST /v1/rerank`: a query and candidate documents in, the documents'
    #: relevance scores out. Metered by input token like an embedding.
    RERANK = "rerank"


class BillingMode(enum.StrEnum):
    """Which figure is the charge for a counterparty's requests (ADR 0032).

    ``OWN_PRICES`` multiplies our price row by the token counts. ``PROVIDER_REPORTED``
    takes the counterparty's own figure, for a deployment whose policy is strict
    pass-through cost recovery. Both figures are recorded in either mode, so a
    divergence is always reconstructable.
    """

    OWN_PRICES = "own_prices"
    PROVIDER_REPORTED = "provider_reported"


class CostSource(enum.StrEnum):
    """Which figure actually produced ``usage_records.cost``.

    ``OWN_PRICES_FALLBACK`` is the one that matters: the provider is configured
    for pass-through but reported nothing for this request, so our arithmetic was
    used instead. Recorded rather than silent — a pass-through deployment quietly
    billing from a price table nobody maintains is the failure this names.
    """

    OWN_PRICES = "own_prices"
    PROVIDER_REPORTED = "provider_reported"
    OWN_PRICES_FALLBACK = "own_prices_fallback"


class ProviderKind(enum.StrEnum):
    """What kind of counterparty stands behind a provider row.

    Mirrors `gateway.plugins.base.ProviderKind`, deliberately duplicated so the
    model layer does not depend on the plugin package — the plugins import the
    models, and the reverse would be a cycle.
    """

    PROVIDER = "provider"
    ROUTER = "router"
    #: A web-search backend rather than an inference endpoint. See
    #: `gateway.plugins.base.ProviderKind.SEARCH` for why this is a kind of
    #: provider and not a table of its own.
    SEARCH = "search"
    #: This deployment's own infrastructure, not a counterparty on the
    #: internet. See `gateway.plugins.base.ProviderKind.INTERNAL`: the same
    #: reasoning carried by a row the console can see, because listings hide
    #: the models behind such a provider and an operator is owed the reason on
    #: the row itself.
    INTERNAL = "internal"


class PriceSource(enum.StrEnum):
    """Who supplied a price. Stored on every append-only price row.

    This is not decoration. A price is what the gateway invoices from, and the
    three answers carry different weight: a figure typed by an administrator, a
    figure the counterparty published, and a figure a community file supplied
    for a counterparty that publishes none (ADR 0053). When one later proves
    wrong, the row says who to ask.

    No migration was needed to add these: `_enum` stores enums as VARCHAR with
    no CHECK, precisely so that a new value is not a locking DDL change.
    """

    MANUAL = "manual"
    #: The provider's own catalogue, whichever provider it is. `CORTECS` below is
    #: what this was called when Cortecs was the only importer; new rows use this.
    CATALOGUE = "catalogue"
    #: LiteLLM's community price file, used only to fill a price the provider
    #: left out. Distinct from `CATALOGUE` because it is a third party's figure
    #: for someone else's charges — the one kind of price worth re-checking
    #: against an invoice.
    COMMUNITY = "community"
    #: A dated price hint from the YAML provider catalogue (backlog P4), filling
    #: a price the provider left out. Distinct from `COMMUNITY` because the figure
    #: is the operator's or the release's own statement about this provider, not a
    #: third party's file. Still not the provider's published price.
    HINT = "catalogue_hint"
    #: A zero the gateway wrote because the provider is a server the administrator
    #: runs (vLLM, SGLang, llama.cpp, ...): the hardware is theirs, so zero is the
    #: true price, not a missing one. Written on import and discovery, and on a
    #: price row an admin saves for such a model with a unit left blank. Kept apart
    #: from `HINT` so the console and the ledger can say "free (self-hosted)"
    #: (ADR 0008, amendment on self-hosted zero).
    SELF_HOSTED_DEFAULT = "self_hosted_default"
    #: Historical. Written by the original Cortecs importer, and by every
    #: catalogue import until ADR 0053's fill made the distinction matter — which
    #: means existing rows labelled `cortecs` may hold a community figure, and
    #: that cannot be recovered from the row. Kept so those rows still read.
    CORTECS = "cortecs"


class Group(Base):
    __tablename__ = "groups"

    id: Mapped[uuid.UUID] = _uuid_pk()
    # For OIDC-sourced groups this is the raw claim value, so it must tolerate
    # anything an IdP emits (paths like "/research/ai", URNs, GUIDs).
    name: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    description: Mapped[str | None] = mapped_column(Text, default=None)
    source: Mapped[GroupSource] = mapped_column(
        _enum(GroupSource, "group_source"), default=GroupSource.MANUAL
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)

    # ADR 0096: the two capability flags. Default false — a flag grants, it
    # never withholds — so a group carries a capability only when an
    # administrator switched it on. The effective capability for a person is
    # the deployment setting ("everyone" | "groups") folded with these and
    # their memberships; see `gateway.capabilities`.
    code_agents_allowed: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    api_keys_allowed: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    #: Local MCP connectors (Cerea ADR 0102): a connectors-only machine. A
    #: separate flag from code_agents so an administrator can allow a person's
    #: own MCP servers without handing them agent-machine model access.
    local_connectors_allowed: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    #: Bring your own key: a member may add their own providers and models
    #: (their own API key) and use them privately. Off unless an administrator
    #: switches it on, like the other flags.
    byok_allowed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    #: Console access: members may sign in to the gateway's web console. On for
    #: every group that existed when the flag arrived and by default for new
    #: ones; administrators hold it regardless. BYOK needs it as well.
    console_allowed: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true")
    )

    # The one search backend this group searches with on the unified
    # ``POST /v1/search`` route. Null is Off: the group cannot use that route
    # without naming a backend, instead of searching through whatever backend
    # happens to be granted. The admin route grants the backend it writes here
    # and removes the grant of the one it replaces (ADR 0136, amendment), and
    # the route checks the grant again, so a stale value cannot send a search
    # somewhere the group may not go.
    search_model_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("models.id", ondelete="SET NULL"), default=None
    )

    memberships: Mapped[list[Membership]] = relationship(
        back_populates="group", cascade="all, delete-orphan"
    )
    model_access: Mapped[list[GroupModelAccess]] = relationship(
        back_populates="group", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return f"<Group {self.name}>"


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        # Identity is (issuer, subject). Email is not identity: it is mutable and
        # can be reassigned between people.
        UniqueConstraint("issuer", "subject", name="uq_users_issuer_subject"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    issuer: Mapped[str] = mapped_column(String(255))
    subject: Mapped[str] = mapped_column(String(255))
    email: Mapped[str | None] = mapped_column(String(320), index=True, default=None)
    display_name: Mapped[str | None] = mapped_column(String(255), default=None)
    #: The directory's own name for this person — OIDC ``preferred_username``.
    #:
    #: Kept in a column of its own rather than folded into `display_name`,
    #: because it answers a different question. `display_name` is what to
    #: *show* a person; this is what they are *called* in the directory an
    #: administrator created them in, and it is the string that administrator
    #: will type into a search box.
    #:
    #: It was previously read only as a fallback for `display_name`
    #: (`name or preferred_username`), so any directory that sends both threw
    #: the username away. Some providers send both by default, which made an account
    #: created as `chat@local` findable only as `chat@example.org` — a real
    #: report, and the reason this column exists.
    #:
    #: Not unique and not identity: identity is `(issuer, subject)`. A username
    #: is mutable and two directories may use the same one for two people.
    username: Mapped[str | None] = mapped_column(String(255), index=True, default=None)

    #: Profile fields an administrator has set from the console: a subset of
    #: ``email`` / ``display_name`` / ``username``, recorded when the admin
    #: user-update route writes one.
    #:
    #: The reason the column exists is what login does to these three fields:
    #: ``provision_user`` used to refresh each of them from the token's claims
    #: on every sign-in, so an administrator's correction — a name misspelt by
    #: the directory, an address the person no longer reads — silently reverted
    #: at that person's next login. Recording the edit and skipping the refresh
    #: for a listed field makes the console authoritative for exactly the fields
    #: it has touched, while every untouched field keeps following the
    #: directory. That is the same settlement ADR 0057 reached for group
    #: memberships ("an administrator's grant survives a sign-in") applied one
    #: level up: the directory keeps syncing what nobody here has claimed.
    admin_edited_fields: Mapped[list[str]] = mapped_column(
        JSON, default=list, server_default=text("'[]'")
    )

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    # Who set `is_admin` (ADR 0088, provenance widened by ADR 0093 §5): "manual"
    # (console, CLI, bootstrap) or "env" (an env admin rule — `OIDC_ADMIN_EMAIL`
    # or `OIDC_ADMIN_CLAIM`/`_VALUES`; the old value was "oidc", migrated by
    # 0050). A rule may only revoke what a rule granted — the same provenance
    # memberships follow.
    admin_source: Mapped[str] = mapped_column(String(16), default="manual", server_default="manual")
    # Which env rule granted it — "email" or "claim" — so a revocation sweep
    # scoped to one rule (§5.1: the email list) never touches what the other
    # granted. Null unless `admin_source == "env"`.
    admin_rule: Mapped[str | None] = mapped_column(String(8), default=None)
    # Who deactivated the account: "manual", "directory" (a sync saw the
    # person gone), or "approval" (ADR 0095: an `approval`-mode sign-in
    # created them disabled, waiting for an administrator to enable them — the
    # existing enable path already clears this). A directory may only
    # reactivate what it deactivated.
    deactivated_by: Mapped[str | None] = mapped_column(String(16), default=None)

    # The last sign-in's address, normalised (ADR 0093 §6.1), and whether that
    # sign-in's provider asserted it verified — stored only when the claim was
    # the literal `True`, otherwise `False` or `None`. Written wherever `email`
    # is written. Not unique: two people can share an address across issuers,
    # and a link decision refuses rather than guesses when that happens
    # (stage c). `OIDC_ADMIN_EMAIL` reads both columns; the startup sweep
    # (§5.1) can revoke what a fresh login is not there to re-evaluate.
    email_normalized: Mapped[str | None] = mapped_column(String(320), index=True, default=None)
    email_verified: Mapped[bool | None] = mapped_column(Boolean, default=None)

    # ADR 0093 §9.1: stamped to `now()` by the disable cascade. A console
    # session token whose `iat` predates this is refused in
    # `load_user_for_management` — the same clock a chat's session check
    # compares against `session.createdAt` on its own side. Null for anyone
    # never disabled.
    sessions_valid_after: Mapped[datetime | None] = mapped_column(default=None)
    # ADR 0093 §9.1/§3.1: the newest time another account was merged into this
    # one (stage c writes it; the column lands now so `/v1/me`, which already
    # returns it, has a real value to read instead of always `None`).
    merged_at: Mapped[datetime | None] = mapped_column(default=None)

    # The user's own choice of which group to bill by default. Users change this
    # themselves; the gateway validates that they are still a member of it at
    # request time, so a stale value cannot be used to bill a group they left.
    default_billing_group_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("groups.id", ondelete="SET NULL"), default=None
    )

    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(default=None)
    #: The claimed group names the last provisioning could not resolve to an
    #: active group (not imported yet, dismissed, or deactivated). Kept on the
    #: row, which every `/v1` bearer call loads anyway, so that the divergence
    #: check can tell "a name this login already looked at" from "a name it
    #: has not": without it, one unimported name in a token makes every request
    #: re-provision, forever. None means never recorded (rows from before it).
    unresolved_group_names: Mapped[list[str] | None] = mapped_column(JSON, default=None)
    #: When this person was put in the default group (GATEWAY_OIDC__DEFAULT_GROUP).
    #: Once only: set, the grant never runs again, so an administrator who
    #: takes someone out of that group is not overruled at their next sign-in.
    default_group_granted_at: Mapped[datetime | None] = mapped_column(default=None)
    #: When this person was invited (ADR 0095), and by whom. Re-invite
    #: re-stamps `invited_at`. An invite older than 14 days behaves as no
    #: invite under the join gate. `ON DELETE SET NULL`: erasing the issuer
    #: must not erase the invitee. Null for everyone never invited.
    invited_at: Mapped[datetime | None] = mapped_column(default=None)
    invited_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )

    memberships: Mapped[list[Membership]] = relationship(
        back_populates="user", cascade="all, delete-orphan", lazy="selectin"
    )
    api_keys: Mapped[list[ApiKey]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    model_access: Mapped[list[UserModelAccess]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    default_billing_group: Mapped[Group | None] = relationship(
        foreign_keys=[default_billing_group_id], lazy="joined"
    )

    def group_ids(self) -> set[uuid.UUID]:
        return {m.group_id for m in self.memberships}

    def __repr__(self) -> str:
        return f"<User {self.issuer}/{self.subject}>"


class LocalCredential(Base):
    """The email + password credential that lets a user sign in without an IdP.

    A separate table rather than a column on ``users`` on purpose: the users
    table is identity-agnostic — one row per ``(issuer, subject)`` — and most
    rows will never carry a password. Making "can sign in locally" a row here
    means it is enumerable (``SELECT`` over the table is the list of everyone
    with local access, which the audit question an operator actually asks),
    and deleting the row revokes local login without touching the identity.

    The user it points at is keyed ``(issuer="local", subject=email)``, the same
    convention ``gateway seed`` has always used, so by default an OIDC user and
    a local user with the same address are different accounts.

    That default used to be absolute, and the reason was written here: linking
    one person's local credential to their directory identity lets a leaked
    password ride an issuer's trust. That risk is real and has not gone away —
    what changed is who decides. An operator who runs the directory their local
    accounts were named after can now turn linking on **per identity provider**
    (``IdentityProvider.link_by_email``, ADR 0056, repurposed by ADR 0093 §2),
    and the link is
    recorded as a ``UserIdentity`` row rather than by rewriting this row's key.
    Read that ADR before touching either side: the guarantee that makes it
    tolerable is that a verified email is required, and it is what stops an
    ``email`` claim from being a password.
    """

    __tablename__ = "local_credentials"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    # Argon2id via pwdlib (ADR 0043). The column is wider than any current hash
    # so a parameter upgrade never needs a migration.
    password_hash: Mapped[str] = mapped_column(String(512))

    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)

    user: Mapped[User] = relationship(foreign_keys=[user_id])


class UserIdentity(Base):
    """An *additional* way one person's account is named by an issuer (ADR 0056).

    ``users`` still holds the identity a row was created with — the primary
    key of a person as far as ``(issuer, subject)`` goes. This table holds the
    others, and exists so that account linking never has to rewrite that pair.

    That is the whole design, and it is not fussiness. ``issuer == "local"`` is
    read in eight places as *"this account's door is a password"* — local
    login, the password reset, both CLI commands, changing your own password,
    the administrator password routes, creating a local account, and the rule
    that refuses an ``is_admin`` edit when the directory is authoritative.
    Rewriting a linked user's issuer to the provider's would flip all eight
    silently: the person would keep an unusable password and the deployment
    would lose the escape hatch that recovers it when the directory is
    misconfigured. So the local row stays local, and the directory identity is
    recorded beside it. ADR 0056 lists the eight.

    Two unique constraints, each preventing a different confusion: one identity
    belongs to one person, and one person has at most one identity per
    directory. Deleting a row unlinks, which is why the link is auditable —
    ``linked_at`` and the address it matched on are kept.
    """

    __tablename__ = "user_identities"
    __table_args__ = (
        UniqueConstraint("issuer", "subject", name="uq_user_identities_issuer_subject"),
        UniqueConstraint("user_id", "issuer", name="uq_user_identities_user_issuer"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    issuer: Mapped[str] = mapped_column(String(512))
    subject: Mapped[str] = mapped_column(String(255))
    # The address the match was made on, kept as it was at the time. The
    # provider may report a different one later and `users.email` follows it;
    # what this link was justified by must not move with it.
    matched_email: Mapped[str | None] = mapped_column(String(320), default=None)
    linked_at: Mapped[datetime] = mapped_column(default=utcnow)

    user: Mapped[User] = relationship(foreign_keys=[user_id])

    def __repr__(self) -> str:
        return f"<UserIdentity {self.issuer}/{self.subject} -> {self.user_id}>"


class UserMerge(Base):
    """One completed merge (ADR 0093 §7.1): ``source_user_id`` no longer names
    a row in ``users`` — the merge deletes it in the same transaction this
    writes in — so both ids are kept **without** a foreign key, the same
    choice ``identity_events`` makes for exactly the same reason. This table
    is the record that a merge happened and what moved; ``identity_events``'
    own ``user.merge`` row is the audit trail, kept even if this table were
    ever pruned.

    Resolution follows chains: if A was merged into B and B later into C,
    ``merged_from`` for C reports both A and B — the chat asks for this by
    walking from the *current* person backwards, not by remembering every
    merge it has already seen, so it must find A here even though A's own
    row only ever named B.
    """

    __tablename__ = "user_merges"

    id: Mapped[uuid.UUID] = _uuid_pk()
    source_user_id: Mapped[uuid.UUID] = mapped_column(index=True)
    target_user_id: Mapped[uuid.UUID] = mapped_column(index=True)
    merged_at: Mapped[datetime] = mapped_column(default=utcnow)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    #: Counts per table, the same numbers the preview showed before the
    #: operator confirmed.
    summary: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, server_default=text("'{}'"))
    reason: Mapped[str | None] = mapped_column(Text, default=None)

    def __repr__(self) -> str:
        return f"<UserMerge {self.source_user_id} -> {self.target_user_id}>"


class ChatErasureStatus(enum.StrEnum):
    PENDING = "pending"
    DONE = "done"


class ChatErasure(Base):
    """One person's chat-side erasure, tracked from the same transaction that
    deletes them here to the chat's own confirmation (ADR 0093 §9.2, §9.3).

    ``id`` is the ``erasure_id`` sent to the chat and is what makes a repeat
    delivery idempotent on its side. ``gateway_user_id`` carries no foreign
    key, deliberately: the gateway row it names is deleted in the very same
    transaction that inserts this one, so by the time anything reads this
    table the person it is about no longer exists here at all -- the point
    of the column is to *tell the chat who to erase*, not to reference a row.
    ``identities`` is the same reason: the chat resolves its own records by
    ``(issuer, subject)`` as well as by ``gatewayUserId``, for an account it
    never finished keying, so both must be captured before the delete rather
    than looked up again afterwards.
    """

    __tablename__ = "chat_erasures"

    id: Mapped[uuid.UUID] = _uuid_pk()
    gateway_user_id: Mapped[uuid.UUID] = mapped_column(index=True)
    identities: Mapped[list[dict[str, str]]] = mapped_column(JSON, default=list)
    status: Mapped[ChatErasureStatus] = mapped_column(
        _enum(ChatErasureStatus, "chat_erasure_status"),
        default=ChatErasureStatus.PENDING,
        server_default=text("'pending'"),
    )
    attempts: Mapped[int] = mapped_column(default=0, server_default=text("0"))
    # Null means "not attempted yet" -- the inline, post-commit try runs
    # before anything ever reads this column, so it never has to mean "due
    # now" as well as "not yet scheduled".
    next_attempt_at: Mapped[datetime | None] = mapped_column(default=None)
    last_error: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    done_at: Mapped[datetime | None] = mapped_column(default=None)
    chat_counts: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)

    def __repr__(self) -> str:
        return f"<ChatErasure {self.id} {self.status} attempts={self.attempts}>"


class Membership(Base):
    __tablename__ = "memberships"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    group_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[MembershipRole] = mapped_column(
        _enum(MembershipRole, "membership_role"), default=MembershipRole.MEMBER
    )
    # Defaults to the administrator's, not the directory's, because four of the
    # five places that create a membership are administrative and exactly one
    # is the login sync — which says so explicitly. A row that does not know
    # where it came from is safer treated as a decision somebody made here.
    source: Mapped[MembershipSource] = mapped_column(
        _enum(MembershipSource, "membership_source"),
        default=MembershipSource.MANUAL,
        server_default=text("'manual'"),
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    user: Mapped[User] = relationship(back_populates="memberships")
    group: Mapped[Group] = relationship(back_populates="memberships", lazy="joined")


class SeenGroup(Base):
    """A group name a directory reported that nothing maps yet.

    Written at sign-in when `GATEWAY_OIDC__GROUP_IMPORT=manual`, instead of
    creating the group: under the mapping-only rule an unmapped claimed name
    resolves to nothing — even when a local group carries the same name — so
    the console lists these under "Groups from your identity provider" with
    Map (create or name the group the IdP name grants) and Dismiss (stop
    listing it). Keyed by issuer rather than by provider row because the
    issuer is what a login knows for certain, and what a user row is keyed
    on. A mapped name is deleted from here: it is decided now, and resolves
    through the mapping like any other.
    """

    __tablename__ = "seen_groups"
    __table_args__ = (UniqueConstraint("issuer", "name", name="uq_seen_groups_issuer_name"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    issuer: Mapped[str] = mapped_column(String(512))
    name: Mapped[str] = mapped_column(String(255), index=True)
    first_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    dismissed_at: Mapped[datetime | None] = mapped_column(default=None)


class SeenGroupUser(Base):
    """Who carried a seen group name at their last provisioning.

    The count the console shows, and the list Import grants memberships to at
    once (for a provider whose answer applies at every login), so importing
    does not have to wait for everybody to sign in again.
    """

    __tablename__ = "seen_group_users"

    seen_group_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("seen_groups.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, index=True
    )


class ApiKey(Base):
    """A revocable programmatic credential.

    Keys are high-entropy random values, so they are stored as a plain SHA-256
    digest rather than under a slow KDF: there is no low-entropy secret to
    brute-force, and a per-request Argon2 verification would add tens of
    milliseconds to every call. See ADR 0010
    """

    __tablename__ = "api_keys"

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))

    # Public, non-secret handle: indexed so a lookup is one row, after which the
    # full digest is compared in constant time.
    prefix: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)

    name: Mapped[str] = mapped_column(String(255), default="")

    # Pins this key to a group. NULL means "use the user's default billing group
    # at request time", so changing the default retroactively affects the key.
    billing_group_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("groups.id", ondelete="SET NULL"), default=None
    )

    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(default=None)
    revoked_at: Mapped[datetime | None] = mapped_column(default=None)
    # Written opportunistically; not part of the auth decision.
    last_used_at: Mapped[datetime | None] = mapped_column(default=None)

    # Set when the gateway minted this key as a short-lived access credential
    # for a named client (ADR 0046). NULL is a key a person created, which is
    # the only kind the listings show; a minted key is never manually creatable
    # and carries no pinned billing group, both enforced in the routes.
    minted_by: Mapped[str | None] = mapped_column(String(64), default=None, index=True)

    # The key itself, encrypted (SecretBox), so its owner can be shown it again.
    # Filled only by `POST /api/me/keys` with `GATEWAY_SHOW_API_KEYS` on, never
    # for a minted or seeded key, and cleared again by stored_keys.py. Never read
    # to authenticate: `key_hash` alone does that. Deferred, so that no `/v1`
    # request loads it; raiseload, so that a read that did not ask for it fails
    # loudly instead of querying.
    secret_encrypted: Mapped[str | None] = mapped_column(
        Text, default=None, deferred=True, deferred_raiseload=True
    )

    user: Mapped[User] = relationship(back_populates="api_keys", lazy="joined")
    billing_group: Mapped[Group | None] = relationship(
        foreign_keys=[billing_group_id], lazy="joined"
    )

    @property
    def is_issued_key(self) -> bool:
        """Was this key issued as a standing credential, rather than minted at login?

        ADR 0046's line, which the ``x-bill-to`` rule in ``deps.py`` also
        follows. A minted key (``minted_by`` set) is a short-lived access
        credential for a named client — including, since the house IdP, the
        deployment's own OIDC session token, which is opaque by design and
        therefore lives in this very table. The two kinds are the same shape
        and different things: a minted credential *is* the proof of who is
        calling, while an issued key is a standing grant whose billing — the
        group it pins, or none — was fixed when it was issued. Steering the
        bill per request suits the first and quietly overrides the second,
        so it is offered to exactly one of them.
        """
        return self.minted_by is None

    def is_usable(self, *, now: datetime | None = None) -> bool:
        moment = now or utcnow()
        if self.revoked_at is not None:
            return False
        return not (self.expires_at is not None and self.expires_at <= moment)


class RefreshCredential(Base):
    """A long-lived credential a *named client* exchanges for access keys.

    ADR 0046. The gateway is the issuer for its own local accounts: a login
    that names a client mints one row here, and ``POST /auth/token`` trades it
    for a short-lived ``ApiKey`` with ``minted_by`` naming the client. One row
    per ``(user, client)``, so a re-login rotates it — the old credential dies
    with the row, which is the correct behaviour for a credential whose only
    holder just authenticated with a password.

    Hashed like an ``ApiKey`` and for the same reason (ADR 0010): a
    2^256-entropy secret has nothing for a slow KDF to defend, and the hash
    means a database dump yields nothing that works.
    """

    __tablename__ = "refresh_credentials"
    __table_args__ = (UniqueConstraint("user_id", "client", name="uq_refresh_user_client"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    client: Mapped[str] = mapped_column(String(64))

    prefix: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    secret_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)

    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    # The client's session lifetime; set at mint. An expired credential is
    # refused at exchange, which ends the client's session honestly.
    expires_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(default=None)

    user: Mapped[User] = relationship(foreign_keys=[user_id])


class IdpAuthorizationCode(Base):
    """A single-use authorization code minted at ``/oauth/authorize`` (ADR 0068).

    The one piece of the IdP that cannot be stateless. A signed, self-contained
    code would be a credential that keeps working until its TTL expires no
    matter what the server thinks — replay is exactly the property a code must
    not have, and single-use is a server-side fact, so the code lives here:
    stored only as a SHA-256 hash (the ADR 0010 argument — a 2^256-entropy
    value has nothing for a slow KDF to defend), bound to its client, redirect
    URI and PKCE challenge, and dead the moment it is spent.

    Sixty seconds is the whole lifetime: the code exists to survive one browser
    redirect and one server-to-server POST, and nothing longer.
    """

    __tablename__ = "idp_authorization_codes"

    id: Mapped[uuid.UUID] = _uuid_pk()
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    client_id: Mapped[str] = mapped_column(String(64), index=True)
    # The exact redirect the authorize request carried, stored because the
    # token request must present it back and a mismatch is a refusal.
    redirect_uri: Mapped[str] = mapped_column(String(512))
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    nonce: Mapped[str] = mapped_column(String(128), default="")
    code_challenge: Mapped[str] = mapped_column(String(128))
    scope: Mapped[str] = mapped_column(String(512), default="")

    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(default=utcnow)
    # NULL until spent. The token endpoint sets it in the same transaction that
    # mints the credentials, so two races for one code answer one winner and
    # one refusal.
    used_at: Mapped[datetime | None] = mapped_column(default=None)


class ModelKind(enum.StrEnum):
    """What a model does, and therefore which route may use it.

    Imported from the provider catalogue where it says so — Cortecs reports it in
    `output_modalities` (ADR 0028). Asking the chat route for an embedding model
    is refused here rather than forwarded to fail upstream with a
    provider-specific error nobody can act on.
    """

    CHAT = "chat"
    EMBEDDING = "embedding"
    IMAGE = "image"
    #: Document extraction: a document in, its text out, priced per page rather
    #: than per token. Served either by an upstream OCR model or by this
    #: deployment's own extractor, which is the distinction the *provider*
    #: carries and not the kind — `/v1/ocr` is one surface with two kinds of
    #: counterparty behind it.
    OCR = "ocr"
    #: Speech to text: an audio file in, its transcript out, priced per minute
    #: of audio rather than per token. `POST /v1/audio/transcriptions`. The
    #: audio cannot be screened before it leaves (docs/redaction.md).
    TRANSCRIPTION = "transcription"
    #: Text to speech: text in, an audio file out, served by
    #: `POST /v1/audio/speech`. Priced on the input text, like a prompt.
    SPEECH = "speech"
    #: A web search, served by one of this deployment's own search backends.
    #: A "model" here is a **backend at a tier** — `upstream_model` carries
    #: Linkup's `depth` or Exa's `type` — which is what makes the tier a grant
    #: an administrator makes rather than a parameter a caller picks. It is
    #: metered as a count and never priced (`LimitMetric.OWN_SEARCH_REQUESTS`),
    #: so a price row on one of these charges nothing and reserves nothing.
    SEARCH = "search"
    #: A decision model (ADR 0100): it does not generate text, it answers
    #: typed questions about a text with calibrated probabilities. Served on
    #: `/v1/decisions` and `/v1/systemone`, priced per token like an embedding
    #: model (the provider may quote an output rate; it is usually zero), and
    #: refused on every other route.
    DECISION = "decision"
    #: A reranking model: it scores candidate documents against a query and
    #: returns them ordered. `POST /v1/rerank`, priced per input token like an
    #: embedding model (a reranker emits scores, not text, so there is no
    #: output rate), and refused on every other route.
    RERANK = "rerank"


class Provider(Base):
    """An OpenAI-compatible inference endpoint the gateway can route to.

    Configured through the admin API rather than the environment, so adding a
    provider is not a deploy (ADR 0027).

    The API key is stored **encrypted** (see :mod:`gateway.secrets`) and is never
    returned by the API — only ``api_key_hint``, which is enough to tell two keys
    apart and useless to anyone who reads it.
    """

    __tablename__ = "providers"
    __table_args__ = (
        # A deployment provider's name is unique among deployment providers; a
        # private one's is unique per owner (BYOK). Two partial indexes, one
        # per arm, because a single unique index over (owner_id, name) would
        # let two deployment rows share a name: NULLs are distinct in both
        # dialects.
        Index(
            "uq_providers_name_deployment",
            "name",
            unique=True,
            sqlite_where=text("owner_id IS NULL"),
            postgresql_where=text("owner_id IS NULL"),
        ),
        Index(
            "uq_providers_owner_name",
            "owner_kind",
            "owner_id",
            "name",
            unique=True,
            sqlite_where=text("owner_id IS NOT NULL"),
            postgresql_where=text("owner_id IS NOT NULL"),
        ),
        Index("ix_providers_owner", "owner_kind", "owner_id"),
        CheckConstraint(
            "(owner_kind IS NULL AND owner_id IS NULL) OR "
            "(owner_kind IS NOT NULL AND owner_kind = 'user' AND owner_id IS NOT NULL)",
            name="ck_providers_owner",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    # Referenced by people, not by requests: models point at the id.
    name: Mapped[str] = mapped_column(String(64), index=True)
    # Whose private row this is (BYOK). Both null = a deployment provider, the
    # only kind that existed before. Today the only owner kind is "user"; the
    # pair is shaped so a team or organisation can own one later without a
    # migration of the callers.
    owner_kind: Mapped[str | None] = mapped_column(String(16), default=None)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), default=None
    )
    # An administrator's hold on a private row. Separate from `is_active`,
    # which its owner controls: the owner must not be able to undo it.
    admin_disabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    description: Mapped[str | None] = mapped_column(Text, default=None)

    base_url: Mapped[str] = mapped_column(String(500))
    # Ciphertext, or empty for an endpoint that needs no credential — a local
    # vLLM or Ollama usually does not.
    api_key_encrypted: Mapped[str] = mapped_column(Text, default="")
    # Masked, for display. Derived at write time so reading it never needs the
    # decryption key.
    api_key_hint: Mapped[str] = mapped_column(String(64), default="")

    # Sent with every request to this provider. Some endpoints need a routing or
    # tenant header alongside the bearer token.
    extra_headers: Mapped[dict[str, str]] = mapped_column(JSON, default=dict)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))

    # Prepended to every model name this provider contributes, so two vendors
    # whose tiers share a word ("deep", "fast") do not collide in one
    # catalogue. Empty string is no prefix. Applied at import and — via the
    # update route — re-applied to the models already here, because a prefix
    # added after a dozen imports that only reached future ones would leave
    # the catalogue half-disambiguated, which is worse than either.
    prefix: Mapped[str] = mapped_column(String(32), default="", server_default=text("''"))

    # Which plugin carries this counterparty's quirks, and what kind of
    # counterparty it is (ADR 0032). Null plugin means the generic
    # OpenAI-compatible behaviour, which is what every row had before plugins
    # existed. Not an enum column for the same reason the redaction engine is
    # not: the accepted names live in the registry beside the code, and an
    # installed package can add one.
    #
    # This column replaced three that were added reactively, one per discovery:
    # `auth_scheme`, `forward_stream_options` and `upstream_cost_unit`. Each was
    # the right local fix; the pattern was that the next counterparty needed a
    # fourth. Migration 0010 dropped them and translated their values into a
    # plugin choice.
    plugin: Mapped[str | None] = mapped_column(String(64), default=None)
    # A router chooses the serving endpoint per request; a provider's is implied
    # by the model. That difference decides whether "which endpoint ran" is a
    # fact worth recording per request.
    kind: Mapped[ProviderKind] = mapped_column(
        _enum(ProviderKind, "provider_kind"),
        default=ProviderKind.PROVIDER,
        server_default=ProviderKind.PROVIDER.value,
    )

    # Whose figure is the charge. Defaults to our own prices, which is what
    # every row did before this existed.
    billing_mode: Mapped[BillingMode] = mapped_column(
        _enum(BillingMode, "billing_mode"),
        default=BillingMode.OWN_PRICES,
        server_default=BillingMode.OWN_PRICES.value,
    )

    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)

    # Which provider-catalogue entry this row is an instance of (backlog P4), or
    # null for one made by hand. A plain id, not a foreign key: the catalogue is
    # YAML read at startup, so the target is not a table. Region and retention
    # are read *through* this link at request time and never copied here, so
    # correcting a file and restarting corrects every row; an id the catalogue
    # no longer has leaves the row working and its metadata unknown.
    catalogue_id: Mapped[str | None] = mapped_column(String(64), default=None)

    # The upstream's answer to "our account here has no credit left" (see
    # `gateway.provider_credit`). `out_of_credit_at` is when this incident began
    # and is what the console shows; it stays set until a request succeeds.
    # `credit_probe_at` is the last time one real request was let through while
    # marked, so an alias tries the provider again every few minutes and not on
    # every request. `credit_notified_at` is when the administrators were told,
    # so an incident is announced once. All three clear together.
    out_of_credit_at: Mapped[datetime | None] = mapped_column(default=None)
    credit_probe_at: Mapped[datetime | None] = mapped_column(default=None)
    credit_notified_at: Mapped[datetime | None] = mapped_column(default=None)

    models: Mapped[list[ModelDef]] = relationship(back_populates="provider")

    @property
    def is_private(self) -> bool:
        """Whether this is a user's own (BYOK) provider rather than a deployment one."""
        return self.owner_id is not None

    def __repr__(self) -> str:
        return f"<Provider {self.name}>"


class ModelDef(Base):
    """A model the gateway is willing to expose, and how to reach it upstream.

    **Or a model alias** (ADR 0101): a name an administrator defines, which
    resolves to another row in this same table through ``model_route_targets``
    rather than to a provider. One table on purpose — aliases and served models
    share one name namespace, one access mechanism and one catalogue — which
    means this class now describes two shapes and every reader of ``provider``
    or ``upstream_model`` has to cope with a null. ``ck_models_alias_or_served``
    is what keeps the two shapes honest at the storage layer, and the audit in
    the ADR's implementation notes is what keeps the readers honest.
    """

    __tablename__ = "models"
    __table_args__ = (
        # Either a served model or an alias, never a half of each (ADR 0101).
        #
        # Without this a reader that forgets the `is_alias` branch silently
        # reads NULL, and an operator who edits an alias row by hand can leave
        # one that is both an alias and points at a provider. Written so that
        # every row satisfies exactly one arm: `is_alias` is NOT NULL with a
        # server default, so "unknown" is not available as a third state.
        CheckConstraint(
            "(is_alias AND provider_id IS NULL AND upstream_model IS NULL) OR "
            "(NOT is_alias AND provider_id IS NOT NULL AND upstream_model IS NOT NULL)",
            name="ck_models_alias_or_served",
        ),
        # Names: unique among deployment rows (aliases included: one namespace
        # for callers), and unique per owner among private ones. A private model
        # is addressed `my/<name>` on /v1, so it can never collide with a
        # deployment name; see `gateway.access.MY_PREFIX`.
        Index(
            "uq_models_name_deployment",
            "name",
            unique=True,
            sqlite_where=text("owner_id IS NULL"),
            postgresql_where=text("owner_id IS NULL"),
        ),
        Index(
            "uq_models_owner_name",
            "owner_kind",
            "owner_id",
            "name",
            unique=True,
            sqlite_where=text("owner_id IS NOT NULL"),
            postgresql_where=text("owner_id IS NOT NULL"),
        ),
        Index("ix_models_owner", "owner_kind", "owner_id"),
        CheckConstraint(
            "(owner_kind IS NULL AND owner_id IS NULL) OR "
            "(owner_kind IS NOT NULL AND owner_kind = 'user' AND owner_id IS NOT NULL "
            "AND NOT is_alias)",
            name="ck_models_owner",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    # What clients send as "model". Stable and ours to choose. Unique across
    # deployment models **and** aliases alike: they share one name namespace,
    # and a caller cannot tell the two apart (`uq_models_name_deployment`). A
    # private model's name is unique per owner and is sent as `my/<name>`.
    name: Mapped[str] = mapped_column(String(255), index=True)
    #: Whose private row this is (BYOK); both null = a deployment model. A
    #: private model's provider has the same owner (checked where it is
    #: written, and again by the access predicate).
    owner_kind: Mapped[str | None] = mapped_column(String(16), default=None)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), default=None
    )
    #: An administrator's hold on a private model; the owner cannot lift it.
    admin_disabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    # What we send upstream. Lets us rename or repoint without breaking clients.
    # Null for an alias only — the alias has no upstream of its own; its
    # target's is the one that gets sent.
    upstream_model: Mapped[str | None] = mapped_column(String(255), default=None)

    # Which endpoint serves it. RESTRICT on delete: a model must resolve to
    # exactly one provider, and a provider cannot be removed while anything
    # still points at it — cascading would leave historical spend attributed to
    # a model nobody can explain.
    #
    # Null for an alias. Note the index: `ix_models_provider_id` stays correct
    # with nulls in it, because a plain b-tree index simply does not list them
    # and no uniqueness rides on this column (ADR 0101's implementation notes
    # asked whether any partial or unique index over `provider_id` /
    # `upstream_model` exists; as of 0063 there is none, so there is no
    # "Postgres treats nulls as distinct" behaviour to reason about — but if a
    # unique index is ever added over one of these, an alias must not be able
    # to collide with another alias through it).
    provider_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("providers.id", ondelete="RESTRICT"), index=True, default=None
    )

    # An alias is a name that resolves to a target model, not a served model.
    #
    # The flag rather than "provider_id IS NULL" as the test, so that a query
    # can say what it means (`ModelDef.is_alias.is_(False)`) instead of
    # reasoning about a null, and so that the check constraint above has
    # something to name. Everything that only ever means a served model filters
    # this explicitly; see the ADR's audit.
    is_alias: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))

    # How an alias with several targets picks one per request (issue P1). A
    # name from `gateway.routing`'s registry, kept as text rather than an enum
    # so that a rule added later (a decision model, a residency rule) is a code
    # change and not a column migration. Meaningless on a served model.
    route_rule: Mapped[str] = mapped_column(
        String(32), default="first_available", server_default="first_available"
    )
    # How long a session stays on the target that served it, in seconds; 0
    # turns stickiness off for this alias. Sliding: a use renews it.
    route_sticky_ttl_seconds: Mapped[int] = mapped_column(
        Integer, default=3600, server_default=text("3600")
    )
    # How `cheapest` weighs a target's input and output rates against each
    # other: it ranks by input * this + output * that. 1:1 adds them; an alias
    # whose traffic is long prompts and short answers sets, say, 10:1.
    route_price_input_weight: Mapped[int] = mapped_column(
        Integer, default=1, server_default=text("1")
    )
    route_price_output_weight: Mapped[int] = mapped_column(
        Integer, default=1, server_default=text("1")
    )

    # What happens to an upstream error on a routed alias (`gateway.route_policy`).
    # Set on aliases only; null inherits the deployment default. Meaningless on a
    # served model, like the other route_* overrides (migration 0099 cleared any
    # value one had). Text rather than an enum, like `route_rule`, so a mode added
    # later is not a migration.
    route_error_mode: Mapped[str | None] = mapped_column(String(16), default=None)
    # Overrides, per alias, of the global attempt limit and circuit-breaker
    # settings. Null inherits the global value. Meaningless on a served model.
    route_max_attempts: Mapped[int | None] = mapped_column(Integer, default=None)
    route_breaker_failures: Mapped[int | None] = mapped_column(Integer, default=None)
    route_breaker_cooldown_seconds: Mapped[int | None] = mapped_column(Integer, default=None)
    route_breaker_first_byte_seconds: Mapped[int | None] = mapped_column(Integer, default=None)

    kind: Mapped[ModelKind] = mapped_column(
        _enum(ModelKind, "model_kind"), default=ModelKind.CHAT, server_default="chat"
    )

    display_name: Mapped[str | None] = mapped_column(String(255), default=None)
    description: Mapped[str | None] = mapped_column(Text, default=None)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    context_window: Mapped[int | None] = mapped_column(Integer, default=None)
    max_output_tokens: Mapped[int | None] = mapped_column(Integer, default=None)
    # The "in" half, set separately from the window total: the vendor's nominal
    # context is often larger than what actually works (prompt + completion must
    # fit the window, but some providers cap input harder still), and an operator
    # who has measured the real limit needs somewhere to record it. Null means
    # "no local limit", not zero — absence must never read as a rejected prompt.
    # Never overwritten by catalogue import or price refresh: this is the
    # operator's claim about the upstream, not something the catalogue knows.
    max_input_tokens: Mapped[int | None] = mapped_column(Integer, default=None)
    # The effort the gateway applies to a chat completion that names no
    # `reasoning_effort` of its own, so every client (the chat, a coding agent,
    # curl) gets the same behaviour from a model an operator has set one on.
    # Null means "apply nothing". Never overwrites what a request sent.
    default_reasoning_effort: Mapped[str | None] = mapped_column(String(16), default=None)
    # The efforts the upstream accepts, declared by the operator because no
    # upstream (vLLM least of all) advertises them and a client that offers a
    # level the model rejects gets a 400 (Cerea C280: Qwen4 takes xhigh, high,
    # low and off, not medium). Null means unknown, which is not "none": a
    # client then offers what it always did.
    reasoning_efforts: Mapped[list[str] | None] = mapped_column(JSON, default=None)

    # Public access (ADR 0045): any authenticated caller may use this model,
    # billed to the caller's own default billing group. Access is granted;
    # billing is not changed — a caller with no billing group is refused
    # exactly as before, because a public model is not a free model. A flag
    # rather than a synthetic "public" group: the group would appear on every
    # membership, make "which models can everyone use" a join instead of a
    # read, and need guarding against deletion and renaming.
    is_public: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))

    # What the model can be given, what it can produce, and what it can do
    # (ADR 0031). Free-form string lists rather than a column of booleans:
    # the reference provider documents `supported_features` as an open set —
    # "current values include json_mode, reasoning and tools" — and a boolean
    # per feature would need a migration every time a provider adds one.
    #
    # Imported from the provider's catalogue and editable afterwards, because
    # the catalogue is a claim rather than a contract and an operator who has
    # found out otherwise needs somewhere to record it.
    input_modalities: Mapped[list[str]] = mapped_column(
        JSON, default=list, server_default=text("'[]'")
    )
    output_modalities: Mapped[list[str]] = mapped_column(
        JSON, default=list, server_default=text("'[]'")
    )
    supported_features: Mapped[list[str]] = mapped_column(
        JSON, default=list, server_default=text("'[]'")
    )

    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)

    prices: Mapped[list[ModelPrice]] = relationship(
        back_populates="model", cascade="all, delete-orphan"
    )
    group_access: Mapped[list[GroupModelAccess]] = relationship(
        back_populates="model", cascade="all, delete-orphan"
    )
    user_access: Mapped[list[UserModelAccess]] = relationship(
        back_populates="model", cascade="all, delete-orphan"
    )
    # Many-to-one, so `lazy="joined"` is a LEFT OUTER JOIN and an alias (no
    # provider) still loads — as None, not as a missing row. It is the explicit
    # `.join(Provider, ...)` in `access.all_active_models` that had to become
    # an outer join; this relationship was never the problem.
    provider: Mapped[Provider | None] = relationship(back_populates="models", lazy="joined")

    #: An alias's route targets, in order (ADR 0101). A served model has none.
    #:
    #: `foreign_keys` is not optional here: `model_route_targets` points at
    #: `models` **twice**, so SQLAlchemy cannot guess which of the two columns
    #: this relationship walks, and mapping it without the argument fails at
    #: import time rather than at first use.
    route_targets: Mapped[list[ModelRouteTarget]] = relationship(
        back_populates="alias",
        cascade="all, delete-orphan",
        order_by="ModelRouteTarget.position",
        foreign_keys="ModelRouteTarget.alias_id",
        # Never loaded implicitly: resolution loads exactly one of these on a
        # path that pins its query count, and the catalogue loads them for a
        # whole page of aliases. An implicit lazy load on a metered request is
        # the MissingGreenlet this codebase keeps tripping over. `raise` rather
        # than the default, so a caller that forgot to load it is told at the
        # attribute access instead of issuing a query on the request path.
        lazy="raise",
    )

    @property
    def is_private(self) -> bool:
        """Whether this is a user's own (BYOK) model rather than a deployment one."""
        return self.owner_id is not None

    @property
    def api_name(self) -> str:
        """The name a caller sends and sees on /v1: ``my/<name>`` for a private model.

        The prefix belongs to the API surface and is never stored, so the same
        row keeps its own short name in the owner's console while no private
        name can ever shadow a deployment one.
        """
        return f"{MY_PREFIX}{self.name}" if self.owner_id is not None else self.name

    @property
    def targets(self) -> list[ModelDef]:
        """The models this alias may serve from, in the operator's order.

        Needs `route_targets` and each `target_model` loaded (both are
        `lazy="raise"`). Empty when every target was deleted, which is the
        "target was deleted" state of ADR 0101, decision 5.
        """
        return [row.target_model for row in self.route_targets]

    @property
    def target(self) -> ModelDef | None:
        """The first target, or None if there are none.

        What the single-target screens and the audit label read; with several
        targets it is the one the operator listed first, not necessarily the
        one a request is served by (that is the routing policy's decision, in
        `gateway.routing`).
        """
        return self.route_targets[0].target_model if self.route_targets else None

    def __repr__(self) -> str:
        return f"<ModelDef {'alias ' if self.is_alias else ''}{self.name}>"


class ModelRouteTarget(Base):
    """One row of an alias's route: which model serves it (ADR 0101).

    A child table rather than a column on the alias, so that routing later adds
    rows and a selection rule instead of rewriting the schema.

    **Exactly one row per alias today.** The table is not what enforces that —
    a unique index on ``(alias_id, position)`` cannot, because a second target
    at position 1 satisfies it. The save path in `routers/aliases.py` is the
    enforcement, and `ModelDef.target` is the reader that assumes the shape.
    Keeping the table honest for one step is deliberate: the multi-target
    version needs the same table, and a column would have to be migrated away.

    **Both foreign keys cascade.** The one on the alias is obvious. The one on
    the target is the mechanism behind "deleting a target makes its aliases
    unavailable" (ADR 0101, decision 5): the row disappears, the alias row stays
    where it was with its grants intact, and the alias reads as unavailable
    rather than vanishing from an administrator's list without explanation.
    """

    __tablename__ = "model_route_targets"
    __table_args__ = (
        UniqueConstraint("alias_id", "position", name="uq_model_route_targets_alias_position"),
        # "which aliases point at this model", asked by the model detail page
        # (`aliases_pointing_here`) and by the delete confirmation that has to
        # name them. The unique index above leads with alias_id and cannot serve
        # this direction.
        Index("ix_model_route_targets_target", "target_model_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    alias_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("models.id", ondelete="CASCADE"))
    target_model_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("models.id", ondelete="CASCADE"))
    # Order of preference, for the routing step that makes this a list. Today
    # there is one row, so this is always 0 — but it is NOT NULL so that the
    # multi-target migration is a data change and not a schema rewrite.
    position: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    # Relative share under the `weighted` rule; ignored by the other rules.
    weight: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))

    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    alias: Mapped[ModelDef] = relationship(back_populates="route_targets", foreign_keys=[alias_id])
    # The served model. Also a foreign key to `models`, and never loaded on
    # demand: resolution needs it on every alias request and the catalogue needs
    # it for a page of aliases, so both eager-load it, and a third caller that
    # forgets should be told rather than silently costing a round trip.
    target_model: Mapped[ModelDef] = relationship(foreign_keys=[target_model_id], lazy="raise")

    def __repr__(self) -> str:
        return f"<ModelRouteTarget {self.alias_id} -> {self.target_model_id}>"


class RouteSession(Base):
    """Which target a session last used behind an alias (issue P1, stickiness).

    The key is a **hash** of the caller and the session identifier they sent
    (`gateway.routing.session_key_hash`), never the identifier itself: this table
    is read only to answer "where did this session go", and a raw conversation
    id has no business sitting in it. Scoping the hash by user also means one
    person cannot land on another's memory by guessing an id.

    Expiry is a column, not a cache setting, so the memory survives a restart and
    is shared by every gateway process. Rows are deleted lazily, per alias, on
    the write that replaces them. The target cascades: deleting a model forgets
    every session that was pinned to it, which is what "stick while the target
    is available" means for a target that no longer exists.
    """

    __tablename__ = "route_sessions"
    __table_args__ = (Index("ix_route_sessions_expires", "alias_id", "expires_at"),)

    alias_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("models.id", ondelete="CASCADE"), primary_key=True
    )
    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    target_model_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("models.id", ondelete="CASCADE"))
    expires_at: Mapped[datetime]
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)


class ModelPrice(Base):
    """Effective-dated pricing.

    Prices are append-only and selected by ``effective_from <= now``, so a price
    change never alters the cost already recorded against past requests.
    """

    __tablename__ = "model_prices"
    __table_args__ = (
        UniqueConstraint("model_id", "effective_from", name="uq_model_prices_model_effective"),
        Index("ix_model_prices_model_effective", "model_id", "effective_from"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    model_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("models.id", ondelete="CASCADE"))

    # Per million tokens, matching how every provider publishes prices. Dividing
    # by 1e6 once at the end keeps the arithmetic exact.
    input_per_mtok: Mapped[Decimal]
    output_per_mtok: Mapped[Decimal]
    cache_read_per_mtok: Mapped[Decimal | None] = mapped_column(default=None)
    cache_write_per_mtok: Mapped[Decimal | None] = mapped_column(default=None)
    # Per generated image, for the image models that are not priced per token
    # (ADR 0030). Not per million of anything — the divisor does not apply.
    per_image: Mapped[Decimal | None] = mapped_column(default=None)
    # Per image at a given size (``{"1024x1024": "0.04", "1792x1024": "0.08"}``),
    # for the image models that charge by size. Amounts are strings: JSON has no
    # exact decimal. A size missing here takes ``per_image``; an unknown size
    # takes the highest rate (``accounting.cost.image_rate``).
    per_image_by_size: Mapped[dict[str, str] | None] = mapped_column(JSON, default=None)
    # Per megapixel above the first, for the image models that scale with size
    # (Cortecs ``output_cost_per_additional_megapixel``). One image of W x H costs
    # ``per_image + max(0, W*H/1e6 - 1) * per_extra_megapixel``. A size listed in
    # ``per_image_by_size`` takes its own rate and this does not apply.
    per_extra_megapixel: Mapped[Decimal | None] = mapped_column(default=None)
    # Per page read, for OCR and document extraction, which is what every OCR
    # counterparty charges by. Same shape as `per_image` and for the same
    # reason: the unit is not a token, so the per-million divisor is wrong.
    #
    # A model may carry this *and* the token rates: an OCR model that also
    # returns a summary is billed for both, and leaving one null is how a real
    # charge records as zero.
    per_page: Mapped[Decimal | None] = mapped_column(default=None)
    # Per minute of audio, for speech-to-text models. Providers quote it per
    # minute (or per hour), and a minute is how an operator thinks of it, so it
    # is stored per minute; the arithmetic divides the metered seconds by 60.
    per_minute: Mapped[Decimal | None] = mapped_column(default=None)
    # Per million characters of text, for speech models: most providers charge
    # for text to speech by the character, which no token rate expresses.
    per_mchar: Mapped[Decimal | None] = mapped_column(default=None)
    # Per server-side web search the provider ran on our behalf (ADR 0058).
    # A third non-token unit, and the one that is a *surcharge*: unlike a page
    # or an image it arrives on top of an ordinary chat request's tokens, so a
    # model priced only per token bills a real charge as zero and nothing on
    # the screen says so. Stored per single search, like `per_image` — the
    # providers publish it per thousand ($10 per 1,000 for Anthropic), and the
    # division happens where the figure is entered, not here.
    per_search: Mapped[Decimal | None] = mapped_column(default=None)

    currency: Mapped[str] = mapped_column(String(3))
    effective_from: Mapped[datetime] = mapped_column(default=utcnow)
    source: Mapped[PriceSource] = mapped_column(
        _enum(PriceSource, "price_source"), default=PriceSource.MANUAL
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    model: Mapped[ModelDef] = relationship(back_populates="prices")


class SearchPrice(Base):
    """What one request to a web-search backend costs: effective-dated, append-only.

    The same shape as ``ModelPrice`` and the same rule, so a later change never
    rewrites a request already recorded. A search backend has no token rates,
    and its rows are keyed by the plugin name (``exa``, ``linkup``), which is
    exactly what ``usage_records.own_search_backend`` records, rather than by a
    model row: the model rows under a backend are grant anchors, and one
    vendor's price must not depend on which anchor a group was handed.

    ``tier`` is empty for the backend's own price and names a tier only for an
    override. Empty rather than null so that the unique constraint below
    actually holds (SQL treats two NULLs as different).

    A ``per_request`` of **0 is a real price**: "billed out of band". It is
    recorded on the usage row with a price reference, which is what tells it
    from a search no price was ever set for (no row, no reference).
    """

    __tablename__ = "search_prices"
    __table_args__ = (
        UniqueConstraint(
            "backend", "tier", "effective_from", name="uq_search_prices_backend_tier_effective"
        ),
        Index("ix_search_prices_backend_effective", "backend", "effective_from"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    backend: Mapped[str] = mapped_column(String(32))
    tier: Mapped[str] = mapped_column(String(64), default="", server_default="")
    #: Per single request, whatever the result count.
    per_request: Mapped[Decimal]
    currency: Mapped[str] = mapped_column(String(3))
    effective_from: Mapped[datetime] = mapped_column(default=utcnow)
    source: Mapped[PriceSource] = mapped_column(
        _enum(PriceSource, "price_source"), default=PriceSource.MANUAL
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class GroupModelAccess(Base):
    """Per-group model availability.

    Absence of a row means no access. There is no global allow-all: a model a
    nobody has been granted is invisible, which is the safe default for a
    per-group billing system.
    """

    __tablename__ = "group_model_access"

    group_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True
    )
    model_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("models.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    group: Mapped[Group] = relationship(back_populates="model_access")
    model: Mapped[ModelDef] = relationship(back_populates="group_access")


class UserModelAccess(Base):
    """Per-user model availability, in addition to whatever their groups grant.

    Access is the **union** of the two: a caller may use a model if their group
    has it or they do personally (ADR 0027).
    It exists so that "give this one researcher the expensive model" does not
    require inventing a group for one person.

    There is deliberately no *denial* row. An explicit deny overriding a group
    grant turns "why can this person not use that model" into a question needing
    a search rather than a look.
    """

    __tablename__ = "user_model_access"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    model_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("models.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    user: Mapped[User] = relationship(back_populates="model_access")
    model: Mapped[ModelDef] = relationship(back_populates="user_access")


class UsageRecord(Base):
    __tablename__ = "usage_records"
    __table_args__ = (
        # Quota aggregation reads "rows for this scope since T", so every scope
        # gets a composite index leading with its id.
        Index("ix_usage_group_created", "group_id", "created_at"),
        Index("ix_usage_user_created", "user_id", "created_at"),
        Index("ix_usage_key_created", "api_key_id", "created_at"),
        # A quota rule limited to a model or a provider (one `model_id IN`
        # subquery) reads "rows for these models since T" from the ledger when it
        # is seeded, rebuilt or served by the database fallback.
        Index("ix_usage_model_created", "model_id", "created_at"),
        # ... and "rows served by this provider since T", from the provider the
        # row itself carries (see `provider_id`).
        Index("ix_usage_provider_created", "provider_id", "created_at"),
        Index("ix_usage_created", "created_at"),
        Index("ix_usage_status", "status"),
        Index("ix_usage_user_tag_created", "user_id", "tag", "created_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    # Correlates the row with logs and with the id returned to the client.
    request_id: Mapped[str] = mapped_column(String(64), index=True)

    status: Mapped[UsageStatus] = mapped_column(
        _enum(UsageStatus, "usage_status"), default=UsageStatus.IN_PROGRESS
    )

    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    group_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("groups.id", ondelete="SET NULL"), default=None
    )
    api_key_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("api_keys.id", ondelete="SET NULL"), default=None
    )
    model_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("models.id", ondelete="SET NULL"), default=None
    )
    # The provider that SERVED the request, written with the row (the served
    # model's provider at that moment). Denormalised on purpose: a quota rule on
    # a provider sums by it, and deriving it from `model_id` through today's
    # catalogue would move history when a model is repointed to another provider
    # and lose it when the model is deleted (`model_id` goes null). Null for a
    # row written before migration 0089 whose model was already gone, and for a
    # BYOK row's deleted provider. Migration 0089 backfilled older rows from the
    # model's provider at upgrade time: best effort for history.
    provider_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("providers.id", ondelete="SET NULL"), default=None
    )
    # Denormalised so the ledger stays readable after a model is retired.
    model_name: Mapped[str] = mapped_column(String(255))

    # The alias the caller asked for, when they asked for one (ADR 0101).
    #
    # Null for an ordinary request, so it costs nothing to read and nothing to
    # leave null. It exists because `model_name` above is now always the
    # **target**: billing follows the target, so a retarget must not rewrite
    # history, and a report that could not tell "this group used `fast`" from
    # "this group used the model behind `fast`" could not answer the question an
    # operator asks about an alias. A copy of a string, never a foreign key —
    # the ledger keeps its meaning when the alias is deleted or retargeted,
    # exactly as `model_name` does when the model is retired.
    requested_model: Mapped[str | None] = mapped_column(String(255), default=None)

    # Which try of an alias request this row is (1 = the first target chosen).
    # Null for a direct call. A request that fell back leaves one row per
    # attempt under one request id: the failed ones `upstream_error` against the
    # target that failed, the last against the target that served, so the ledger
    # can bill and explain each (issue P1).
    route_attempt: Mapped[int | None] = mapped_column(Integer, default=None)

    streamed: Mapped[bool] = mapped_column(Boolean, default=False)

    #: A label the caller put on the request (``x-pystino-tag``), so it can ask
    #: for its own usage by label later (a coding agent tags a session). Opaque
    #: to the gateway: stored as sent (printable ASCII, 128 characters at most),
    #: never used to authorise anything, and only ever read back under the
    #: owner's own ``user_id``.
    tag: Mapped[str | None] = mapped_column(String(128), default=None)

    #: Served by the caller's own provider and key (BYOK). Recorded for the
    #: caller's information only: no quota counts such a row except one the
    #: caller put on that very provider or model (`LimitRule.is_byok`), and
    #: no group, billing-group or administrator report adds it up. A column
    #: rather than a join to `models.owner_id`, so every report filters it
    #: without a join and it survives the model's deletion.
    byok: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))

    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cached_prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    # Prompt tokens written to a provider-side cache. Billed at its own rate and
    # until now computed but never stored, so a cached request could not be
    # explained after the fact and the ledger could not be repriced.
    cache_write_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    reasoning_tokens: Mapped[int] = mapped_column(Integer, default=0)

    usage_source: Mapped[UsageSource] = mapped_column(
        _enum(UsageSource, "usage_source"), default=UsageSource.UNAVAILABLE
    )

    # What the provider said actually served the request, as opposed to what we
    # asked for. A router with model fallback can substitute (ADR 0028), and
    # `model_name` above is the request, not the answer. Null when the provider
    # reported neither, which is most non-routing endpoints.
    upstream_model: Mapped[str | None] = mapped_column(String(255), default=None)
    upstream_provider: Mapped[str | None] = mapped_column(String(128), default=None)
    # The provider's own id for this call, so a row can be matched to the
    # provider's bill or logs (spend reconciliation, P52): the response `id`
    # (`chatcmpl-...`, `msg_...`, `resp_...`, a generation id), else the id in a
    # response header where the body has none. First one seen wins. Null when the
    # provider sent none, the request never reached one, or the row is older than
    # migration 0095. Not our own `request_id`, which the provider only echoes.
    provider_request_id: Mapped[str | None] = mapped_column(String(255), default=None)
    # Whether that differs from the model we actually asked the provider for.
    #
    # Decided at write time, not by comparing columns later: `model_name` is our
    # client-facing name and `upstream_model` is the provider's, so those two
    # always differ and comparing them would call every request a substitution.
    # The recorder holds both the requested upstream name and the reported one,
    # so it is the only place that can tell.
    model_substituted: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )

    # Which API surface served the request (ADR 0030). Derivable from the model
    # for chat vs embedding, but not for the two surfaces that serve the *same*
    # chat models — a caller can reach one model through /v1/chat/completions,
    # /v1/responses or /v1/messages, and "can we retire the Anthropic surface"
    # is a question only this column answers.
    api_surface: Mapped[ApiSurface] = mapped_column(
        _enum(ApiSurface, "api_surface"),
        default=ApiSurface.CHAT_COMPLETIONS,
        server_default=ApiSurface.CHAT_COMPLETIONS.value,
    )
    # Images produced, and the size asked for. Recorded rather than derived
    # because many image models are priced per image by size, and without both
    # the ledger cannot be repriced if that pricing is ever modelled properly.
    image_count: Mapped[int] = mapped_column(default=0, server_default=text("0"))
    image_size: Mapped[str | None] = mapped_column(String(32), default=None)
    # Megapixels of one image as the provider measured them, when it said
    # (Cortecs `usage.out_images_mpx`): the figure a `per_extra_megapixel`
    # charge was computed from, so a row can explain its own cost. Null when the
    # provider reported none and the size was used.
    image_megapixels: Mapped[Decimal | None] = mapped_column(Numeric(10, 3), default=None)
    # Seconds of audio transcribed, and where the figure came from
    # (`audio_seconds_source`: `upstream` when the provider reported a duration,
    # `measured` when we read it from the file header, `estimated` when only
    # the size was known). Recorded rather than derived, like `image_count`: it
    # is the billable quantity and cannot be recovered from the money.
    audio_seconds: Mapped[Decimal | None] = mapped_column(Numeric(14, 3), default=None)
    audio_seconds_source: Mapped[str | None] = mapped_column(String(16), default=None)
    # Server-side web searches the provider ran and billed for (ADR 0058).
    # A column for the same reason `image_count` is one, and one migration 0023
    # deliberately refused for *cost*: this is the billable **count**, it is
    # what a provider's invoice is itemised by, and it cannot be recovered from
    # the money afterwards. Only ever from the provider's reported figure —
    # counting the tool-use blocks in a response would bill the searches that
    # errored, which Anthropic states it does not charge for.
    search_count: Mapped[int] = mapped_column(default=0, server_default=text("0"))

    # Web searches **this gateway** ran, against a search backend of its own
    # (docs/web-search-plan.md, phase 2). A separate column from `search_count`
    # above, and the separation is the point: that one counts searches the
    # *counterparty* ran inside a chat request and put on its invoice, this one
    # counts calls we made to Exa, Jina, Staan or Linkup. Summed together they
    # would answer "how many searches happened" and nothing else — a report
    # could no longer tell "Anthropic searched" from "we called Staan", which
    # is the distinction the whole `cost` / `computed_cost` / `upstream_cost`
    # family exists to preserve one table over.
    #
    # A count, and not a cost: the money is on `cost`, priced from the
    # backend's `SearchPrice` (null `search_price_id` = nobody priced it). The
    # count stays its own column because vendor rates were never all readable
    # at source (see `LimitMetric.OWN_SEARCH_REQUESTS`) and a vendor dashboard
    # itemises by count.
    own_search_requests: Mapped[int] = mapped_column(default=0, server_default=text("0"))
    # Which backend served them, and at which tier or depth — `exa` +
    # `deep-reasoning`, `staan` + `web_for_ai`, `linkup` + `deep`. Labels only:
    # no rate, no arithmetic, nothing reads them to decide anything.
    #
    # They exist now because they cannot be added later. The backend and tier
    # are facts about a request that only that request knows; a migration that
    # introduced these columns once the searches had already happened could
    # backfill nothing, and reconciling a vendor's dashboard against rows that
    # do not say which vendor they went to is not possible at any price. Cheap
    # to carry, impossible to recover.
    own_search_backend: Mapped[str | None] = mapped_column(String(32), default=None)
    own_search_tier: Mapped[str | None] = mapped_column(String(64), default=None)

    cost: Mapped[Decimal] = mapped_column(default=Decimal(0))
    currency: Mapped[str] = mapped_column(String(3))
    # The native figure: what the model's price table produced, in the price's
    # own currency (ADR 0054). `cost` carries the billing-currency figure the
    # quotas and aggregates read; per-provider and per-model breakdowns report
    # this, because it is what the counterparty actually charges. Null on
    # rows priced in the billing currency, where the two are the same.
    cost_native: Mapped[Decimal | None] = mapped_column(default=None)
    cost_currency: Mapped[str | None] = mapped_column(String(3), default=None)
    # The rate that produced `cost` from `cost_native`, recorded so a
    # converted aggregate can be reconstructed and audited later.
    cost_fx_rate: Mapped[Decimal | None] = mapped_column(Numeric(18, 10), default=None)
    # What the *provider* said this cost, in the provider's own currency, when it
    # says so at all and the operator has declared how to read it. Never billed
    # from — it is pre-rounded and possibly in another currency — but it is the
    # only signal that catches a stale price row or an upstream rate change.
    upstream_cost: Mapped[Decimal | None] = mapped_column(default=None)
    upstream_cost_currency: Mapped[str | None] = mapped_column(String(3), default=None)
    # The counterparty's own breakdown, kept verbatim. JSON because the shape is
    # theirs: the reference router reports five components including
    # `prompt_audio_cost`, and the next one will report something else.
    # Never put this in a DISTINCT or GROUP BY — PostgreSQL has no equality
    # operator for `json`.
    upstream_cost_details: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    # Always our arithmetic from the price row in force, whichever figure was
    # billed. Equal to `cost` under `own_prices`; the evidence under
    # `provider_reported`.
    computed_cost: Mapped[Decimal] = mapped_column(default=Decimal(0), server_default=text("0"))
    cost_source: Mapped[CostSource] = mapped_column(
        _enum(CostSource, "cost_source"),
        default=CostSource.OWN_PRICES,
        server_default=CostSource.OWN_PRICES.value,
    )
    # Which price row produced `cost`. Null when the model had no price.
    price_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("model_prices.id", ondelete="SET NULL"), default=None
    )
    # Which search price produced the search part of `cost`. Null when no price
    # was set for the backend, however many searches ran: that is "unpriced".
    # A price of 0 ("billed out of band") still sets it, which is the whole
    # difference between the two on a report.
    search_price_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("search_prices.id", ondelete="SET NULL"), default=None
    )

    finish_reason: Mapped[str | None] = mapped_column(String(64), default=None)
    upstream_status: Mapped[int | None] = mapped_column(Integer, default=None)
    latency_ms: Mapped[int | None] = mapped_column(Integer, default=None)
    ttfb_ms: Mapped[int | None] = mapped_column(Integer, default=None)

    # Written incrementally while streaming so a suspended client does not lose
    # the answer. May be partial whenever status != completed.
    assistant_text: Mapped[str | None] = mapped_column(Text, default=None)

    redaction_engine: Mapped[str | None] = mapped_column(String(64), default=None)
    #: Which scope's rule tightened this request, and which row it was. Without
    #: them, "why was this redacted" is unanswerable six weeks later — the
    #: question a data-protection review actually asks — because the rule may
    #: have been edited since. Null means the deployment policy alone applied.
    redaction_scope: Mapped[str | None] = mapped_column(String(32), default=None)
    redaction_rule_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    redacted_entity_count: Mapped[int] = mapped_column(Integer, default=0)
    #: The redaction log entry for this request (ADR 0112): per entity type the
    #: count, the mode, the deciding rule and where the value was, and whether it
    #: was blocked. **Never a value or a matched text**, and no offsets. Null when
    #: redaction found nothing. Read only by the redaction log routes; the request
    #: log's own query names its columns and never selects this.
    redaction_detail: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True), default=None
    )

    error_code: Mapped[str | None] = mapped_column(String(64), default=None)
    error_message: Mapped[str | None] = mapped_column(Text, default=None)

    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    finalised_at: Mapped[datetime | None] = mapped_column(default=None)

    #: What admission held in the quota counters for this request while it runs
    #: (nullable: rows from before the columns, and requests that reserved
    #: nothing). The counter includes these amounts and the ledger does not,
    #: because an ``in_progress`` row has no usage yet; summing them over the
    #: ``in_progress`` rows is the exact "reserved by running requests" figure,
    #: so the quota health view can tell a reservation from drift. They are
    #: also what the stale-row sweep hands back. Left on the row after the
    #: request settles, as a record of what was held.
    reserved_tokens: Mapped[int | None] = mapped_column(default=None)
    reserved_cost: Mapped[Decimal | None] = mapped_column(default=None)
    reserved_own_searches: Mapped[int | None] = mapped_column(Integer, default=None)
    #: The locally counted prompt size, so a request that never reported usage
    #: can still be estimated from its row alone (the sweep has nothing else).
    estimated_prompt_tokens: Mapped[int | None] = mapped_column(Integer, default=None)

    def __repr__(self) -> str:
        return f"<UsageRecord {self.request_id} {self.status} {self.total_tokens}t>"


class LimitRule(Base):
    """A quota rule: one metric, one scope, one rolling window.

    Rules are additive and all matching rules must pass. There is intentionally
    no priority mechanism: "most specific wins" reliably surprises people when a
    user-scoped rule silently raises a group ceiling. The one exception is an
    explicit, flagged one: a user rule with ``overrides_each_user`` replaces the
    global each-user rule of the same metric and window for that person.
    """

    __tablename__ = "limit_rules"
    __table_args__ = (
        # A plain UNIQUE over these columns does not work, because three of them are
        # nullable and SQL treats NULLs as distinct: two identical global rules
        # (scope_id NULL) or two identical rolling rules (period NULL) would both be
        # accepted. COALESCE to sentinels that no real value can take, so "one rule
        # per scope, metric and window" is actually enforced.
        Index(
            "uq_limit_rules_identity",
            text("scope"),
            text("coalesce(scope_id, '00000000-0000-0000-0000-000000000000')"),
            text("metric"),
            text("coalesce(window_seconds, -1)"),
            text("coalesce(period, '')"),
            # A group may hold both an aggregate rule and a per-member rule
            # for the same metric and window (ADR 0098).
            text("applies_to"),
            # A person may hold an override and an ordinary user rule for the
            # same metric and window; they are different rules.
            text("overrides_each_user"),
            # "OpenAI at most EUR 500" and "Anthropic at most EUR 500" are two
            # rules; so are a provider's and one of its models'. NULL means "no
            # filter", which the sentinel makes distinct from every real id.
            text("coalesce(provider_id, '00000000-0000-0000-0000-000000000000')"),
            text("coalesce(model_id, '00000000-0000-0000-0000-000000000000')"),
            # A user's own rule and an administrator's of the same shape coexist
            # (ADR 0148).
            text("self_imposed"),
            unique=True,
        ),
        CheckConstraint(
            "(scope = 'global' AND scope_id IS NULL)"
            " OR (scope <> 'global' AND scope_id IS NOT NULL)",
            name="ck_limit_rules_scope_id_presence",
        ),
        # Per-member only means something for a group (ADR 0098) and per-user
        # only for the global scope: one constraint covers the value set and
        # the scope, so a writer that bypasses the API still cannot store a
        # per-member user rule — or any other spelling — and the admin
        # route's 400 stays the explanation, not the enforcement.
        CheckConstraint(
            "(applies_to = 'aggregate')"
            " OR (applies_to = 'each_member' AND scope = 'group')"
            " OR (applies_to = 'each_user' AND scope = 'global')",
            name="ck_limit_rules_applies_to_group",
        ),
        # An override replaces the global each-user ceiling for one person, so
        # it can only sit on a user rule.
        CheckConstraint(
            "NOT overrides_each_user OR scope = 'user'",
            name="ck_limit_rules_override_user_scope",
        ),
        # A model rule is the model alone (see `provider_id`).
        CheckConstraint(
            "model_id IS NULL OR provider_id IS NULL", name="ck_limit_rules_model_alone"
        ),
        # Correct as-is for a nullable column: a CHECK passes when its expression
        # is NULL, so a calendar rule with no window_seconds satisfies it.
        CheckConstraint("window_seconds > 0", name="ck_limit_rules_window_positive"),
        CheckConstraint(
            "(window_seconds IS NOT NULL AND period IS NULL)"
            " OR (window_seconds IS NULL AND period IS NOT NULL)",
            name="ck_limit_rules_one_window_kind",
        ),
        CheckConstraint("limit_value >= 0", name="ck_limit_rules_limit_non_negative"),
        Index("ix_limit_rules_lookup", "is_active", "scope", "scope_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(255), default="")

    scope: Mapped[LimitScope] = mapped_column(_enum(LimitScope, "limit_scope"))
    # Group id or user id depending on scope; NULL for global. Not a real FK,
    # because it points at one of two tables depending on `scope`.
    scope_id: Mapped[uuid.UUID | None] = mapped_column(default=None)

    metric: Mapped[LimitMetric] = mapped_column(_enum(LimitMetric, "limit_metric"))

    # Aggregate or per member (ADR 0098). NOT NULL with a server default, so
    # pre-0098 rows read as the aggregate budgets they always were.
    applies_to: Mapped[LimitAppliesTo] = mapped_column(
        _enum(LimitAppliesTo, "limit_applies_to"),
        default=LimitAppliesTo.AGGREGATE,
        server_default=text("'aggregate'"),
    )

    # Optional filter: the rule counts, and limits, only the requests served by
    # this provider and/or this model ("each user at most EUR 20 a month on
    # Anthropic"). The **served** model decides, so a request that arrived by way
    # of an alias counts for the provider of the alias's target. Own-key (BYOK)
    # requests are in neither a rule's usage nor its refusals, except for a user's
    # own rule that names their own provider or model (`is_byok`), which counts
    # nothing else.
    #
    # A model rule stores the model alone (`provider_id` stays null): the model
    # decides, and a model repointed to another provider must keep its rule. A
    # provider rule sums the ledger by the provider each row was served by.
    #
    # RESTRICT, never CASCADE or SET NULL: cascading would silently remove a cost
    # cap with the model, and nulling would turn "OpenAI at most EUR 500" into
    # "everything at most EUR 500". Deleting a provider or model a rule names is a
    # 409 that lists the rules; delete or change them first.
    provider_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("providers.id", ondelete="RESTRICT"), default=None
    )
    model_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("models.id", ondelete="RESTRICT"), default=None
    )
    # Always loaded with the rule (many-to-one joins in the same query), because
    # the refusal message and every listing name them.
    provider: Mapped[Provider | None] = relationship(
        foreign_keys=[provider_id], lazy="joined", viewonly=True
    )
    model: Mapped[ModelDef | None] = relationship(
        foreign_keys=[model_id], lazy="joined", viewonly=True
    )

    # A user rule that replaces, for that person, every global each-user rule
    # with the same metric and window (see QuotaEngine.drop_overridden).
    overrides_each_user: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )

    # Set by the person it limits, on themselves or on one of their own keys
    # (ADR 0148). Only the flag differs: the engine counts it like any rule. The
    # self-service routes may change only rules that carry it.
    self_imposed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))

    # Exactly one of these. A rolling window is bucket-approximated and right for
    # rate limiting; a calendar period is exact, resets at the boundary, and is what
    # a budget needs so it reconciles with the monthly report (ADR 0025).
    window_seconds: Mapped[int | None] = mapped_column(Integer, default=None)
    period: Mapped[PeriodKind | None] = mapped_column(
        _enum(PeriodKind, "period_kind"), default=None
    )
    # Numeric for all three metrics: requests and tokens are integral but sharing
    # one column keeps rule evaluation uniform.
    limit_value: Mapped[Decimal]

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)

    resets: Mapped[list[QuotaReset]] = relationship(
        back_populates="rule", cascade="all, delete-orphan"
    )

    @property
    def window_label(self) -> str:
        # Rolling windows were rendered as raw seconds — "86400s" — which is a
        # value where a reader wanted a duration. Named units, one unit only:
        # the largest that divides the window exactly, so 86400 is "1 day" and
        # not "24 hours", and 5400 is "90 minutes" rather than a fractional
        # "1.5 hours" that invites a decimal nobody set. Calendar periods
        # ("month") already had their name.
        seconds = self.window_seconds
        if not seconds:
            return str(self.period)
        for unit, size, name in (
            (86400, 86400, "day"),
            (3600, 3600, "hour"),
            (60, 60, "minute"),
        ):
            if seconds % unit == 0 and seconds // unit >= 1:
                value = seconds // size
                return f"{value} {name}" if value == 1 else f"{value} {name}s"
        return f"{seconds}s"

    @property
    def is_byok(self) -> bool:
        """Whether this rule targets a user's own (BYOK) provider or model."""
        return (self.model is not None and self.model.is_private) or (
            self.provider is not None and self.provider.is_private
        )

    @property
    def shown_provider(self) -> Provider | None:
        """The provider to display: a model rule's is its model's, today's."""
        if self.model is not None:
            return self.model.provider
        return self.provider

    @property
    def filter_label(self) -> str | None:
        """The provider or model the rule is limited to, as a reader names it."""
        if self.model is not None:
            # `api_name`, not `display_name`: it is what callers send (`my/<name>`
            # for a private model, `name` for a deployment one) and what the
            # console's Quotas page and the limit view show, so the refusal and
            # the console name a model the same way.
            return self.model.api_name
        if self.provider is not None:
            return self.provider.name
        return None

    def __repr__(self) -> str:
        return (
            f"<LimitRule {self.scope}:{self.scope_id} {self.metric}"
            f" <= {self.limit_value}/{self.window_label}>"
        )


class PasswordResetToken(Base):
    """A single-use link for a self-service password reset (ADR 0049).

    The table stores the SHA-256 **hash** of the token the email carried, exactly
    as ``api_keys`` stores a key's hash: whoever reads the database cannot reset
    anyone's password. ``used_at`` is set by the confirm endpoint; a spent row is
    kept until the account's next request replaces it, so "was this link spent"
    stays answerable for as long as having asked it could matter.
    """

    __tablename__ = "password_reset_tokens"
    __table_args__ = (
        Index("ix_password_reset_tokens_token_hash", "token_hash", unique=True),
        Index("ix_password_reset_tokens_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    token_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    expires_at: Mapped[datetime] = mapped_column()
    used_at: Mapped[datetime | None] = mapped_column(default=None)

    def __repr__(self) -> str:
        return f"<PasswordResetToken expires={self.expires_at.isoformat()}>"


class EmailSettings(Base):
    """The deployment's outbound mail server, as the console set it (ADR 0051).

    A single row by convention — there is one mail server. Empty (no row, or a
    row with an empty host) means the environment's SMTP values stand (ADR
    0049's fallback), which is what keeps an upgrade silent. The password is
    encrypted at rest with the same box as upstream credentials (ADR 0027) and
    is never rendered back to a browser.
    """

    __tablename__ = "email_settings"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, default=1)
    smtp_host: Mapped[str] = mapped_column(String(255), default="")
    smtp_port: Mapped[int] = mapped_column(sa.Integer, default=587)
    smtp_username: Mapped[str] = mapped_column(String(255), default="")
    smtp_password_encrypted: Mapped[str | None] = mapped_column(Text, default=None)
    smtp_from: Mapped[str] = mapped_column(String(255), default="")
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    # Nullable for the recorded reason of every table here that keeps a
    # decision: erasing a user must not erase the fact they made one.
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )

    def __repr__(self) -> str:
        return f"<EmailSettings host={self.smtp_host!r}>"


class IdentityProvider(Base):
    """One configured identity provider (ADR 0051).

    Rows are seeded from the environment at startup when the table is empty,
    and afterwards belong to the console. Users are keyed on ``(issuer,
    subject)``, so two providers are two namespaces of accounts by design — a
    person with a row in each is two users, which is the honest answer rather
    than a guess about which directory entry is really them.

    The client secret is encrypted at rest (ADR 0027): it is the credential
    that mints identities. Group claim, userinfo toggle and the IdP→local
    mappings live here because with more than one IdP each directory names its
    groups differently — they were per-provider facts all along.
    """

    __tablename__ = "identity_providers"
    __table_args__ = (
        Index("ix_identity_providers_name", "name", unique=True),
        Index("ix_identity_providers_issuer", "issuer", unique=True),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(64))
    issuer: Mapped[str] = mapped_column(String(512))
    client_id: Mapped[str] = mapped_column(String(255))
    client_secret_encrypted: Mapped[str] = mapped_column(Text)
    scopes: Mapped[list[str]] = mapped_column(JSON, default=list)
    groups_claim: Mapped[str] = mapped_column(String(255), default="groups")
    fetch_userinfo: Mapped[bool] = mapped_column(Boolean, default=True)
    group_mappings: Mapped[list[list[str]]] = mapped_column(JSON, default=list)
    # May an unknown identity at this issuer attach to an existing account by
    # verified email (ADR 0056, repurposed by ADR 0093 §2 into the
    # cross-issuer rule `OIDC_LINK_BY_EMAIL` names)? A display copy of
    # `GATEWAY_OIDC__LINK_BY_EMAIL`, written by `reseed_from_env`: the linking
    # rule itself reads the setting, not this column (stage c).
    link_by_email: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    # How far this directory's answer about groups reaches (ADR 0057).
    group_sync: Mapped[GroupSync] = mapped_column(
        _enum(GroupSync, "group_sync"),
        default=GroupSync.EVERY_LOGIN,
        server_default=text("'every_login'"),
    )
    # The back-channel base URL (OIDCSettings.internal_base_url): where this
    # server reaches the issuer when the public URL would hairpin through the
    # proxy. Empty for an IdP reachable at its issuer.
    internal_base_url: Mapped[str] = mapped_column(
        String(512), default="", server_default=text("''")
    )
    # Where signing out sends the browser to end the provider's own session,
    # overriding what discovery says. `{redirect}` is replaced by the
    # URL-encoded page to come back to. Empty: the provider's
    # end_session_endpoint, or the kind's default (Authelia publishes none).
    logout_url: Mapped[str] = mapped_column(String(512), default="", server_default=text("''"))
    # --- identity policy (ADR 0088) -------------------------------------
    # What kind of directory this is: decides which capabilities (claims,
    # pull adapter, SCIM push, subject known before login) the console offers.
    kind: Mapped[str] = mapped_column(String(32), default="generic", server_default="generic")
    # Where the directory's answer about groups comes from: the token's claim,
    # the directory mirror a sync adapter fills, or nowhere (console only).
    # *How often* it is applied stays `group_sync`.
    group_source: Mapped[str] = mapped_column(String(16), default="claim", server_default="claim")
    # Who decides who is an administrator: this console (ADR 0069's default),
    # or a claim/group from this directory — with provenance on the user row,
    # so the directory can only revoke an admin flag it granted.
    admin_source: Mapped[str] = mapped_column(
        String(16), default="console", server_default="console"
    )
    admin_claim: Mapped[str] = mapped_column(String(255), default="groups", server_default="groups")
    admin_values: Mapped[list[str]] = mapped_column(JSON, default=list, server_default=text("'[]'"))
    # Batch sync (ADR 0088): the adapter, its credentials (encrypted, ADR
    # 0027's box), its schedule, and what "gone from the directory" does.
    sync_adapter: Mapped[str] = mapped_column(String(32), default="none", server_default="none")
    sync_config_encrypted: Mapped[str | None] = mapped_column(Text, default=None)
    sync_interval_minutes: Mapped[int] = mapped_column(default=60, server_default=text("60"))
    sync_deprovision: Mapped[str] = mapped_column(
        String(16), default="disable", server_default="disable"
    )
    sync_create_users: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true")
    )
    # Set when the first run of an adapter (always a dry run) has been
    # reviewed and the adapter may apply changes.
    sync_confirmed: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )

    def __repr__(self) -> str:
        return f"<IdentityProvider name={self.name!r} issuer={self.issuer!r}>"


class DirectoryEntry(Base):
    """What a directory last said about one person (ADR 0088 draft).

    A mirror, written by a sync adapter (pull) or by SCIM (push), and the only
    input the reconciler reads for `group_source=directory`. Kept separate from
    `users` because a directory can name people who have never signed in — and
    for Authelia, whose `sub` is an opaque id minted at first login, cannot even
    say which `(issuer, subject)` they will be. An entry is linked to a user
    (`user_id`) when the subject is known up front (SCIM) or at that
    person's first login (by username and verified email).

    `preassigned_groups` lets an administrator put someone in groups before
    they have ever signed in; they become `manual` memberships at link time.
    """

    __tablename__ = "directory_entries"
    __table_args__ = (
        UniqueConstraint("provider_id", "external_id", name="uq_directory_entries_provider_ext"),
        # One login per person per directory. Unbound rows (nobody has claimed
        # the login yet) are exempt — a directory lists many people who have
        # never signed in, and they all hold user_id NULL. Without this, a
        # second bound entry for the same person was creatable (the console's
        # mislabelled Create sign-in did exactly that), leaving one person
        # with two working passwords and an admin query that expected one row
        # finding two.
        Index(
            "uq_directory_entries_provider_user",
            "provider_id",
            "user_id",
            unique=True,
            sqlite_where=text("user_id IS NOT NULL"),
            postgresql_where=text("user_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    provider_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("identity_providers.id", ondelete="CASCADE"), index=True
    )
    #: The directory's own key: SCIM id (= the OIDC subject), or the
    #: Authelia login name.
    external_id: Mapped[str] = mapped_column(String(255))
    username: Mapped[str | None] = mapped_column(String(255), default=None)
    email: Mapped[str | None] = mapped_column(String(320), default=None)
    display_name: Mapped[str | None] = mapped_column(String(255), default=None)
    groups: Mapped[list[str]] = mapped_column(JSON, default=list)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    #: False once a sync no longer sees the person; the row is kept for audit.
    present: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    preassigned_groups: Mapped[list[str]] = mapped_column(
        JSON, default=list, server_default=text("'[]'")
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None, index=True
    )
    first_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(default=utcnow)


class DirectorySyncRun(Base):
    """One pull or push application, with what it changed (or would have)."""

    __tablename__ = "directory_sync_runs"
    __table_args__ = (
        Index("ix_directory_sync_runs_provider_started", "provider_id", "started_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    provider_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("identity_providers.id", ondelete="CASCADE")
    )
    trigger: Mapped[str] = mapped_column(String(16))  # schedule | manual | push
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False)
    #: ok | failed | needs_confirmation (the mass-deactivation valve tripped)
    status: Mapped[str] = mapped_column(String(24), default="ok")
    seen: Mapped[int] = mapped_column(default=0)
    created: Mapped[int] = mapped_column(default=0)
    linked: Mapped[int] = mapped_column(default=0)
    updated: Mapped[int] = mapped_column(default=0)
    deactivated: Mapped[int] = mapped_column(default=0)
    reactivated: Mapped[int] = mapped_column(default=0)
    #: The individual changes (capped), for the console's diff view.
    changes: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    started_at: Mapped[datetime] = mapped_column(default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(default=None)
    started_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )


class IdentityEventActor(enum.StrEnum):
    """Who caused an `identity_events` row (ADR 0093 §3.1)."""

    #: A signed-in person, acting from the console — an administrator, or (for
    #: `admin.refused_last`) themselves.
    USER = "user"
    #: A CLI command run inside the gateway container: `pystino admin
    #: grant|revoke`, `pystino break-glass`.
    CLI = "cli"
    #: One of the two sign-in doors (§4.1): the console callback or
    #: `POST /v1/session/announce`. Distinct from `USER` because nobody is at
    #: the console yet — the actor is the identity that just signed in, which
    #: may be the target of its own row (a link, a bootstrap grant).
    LOGIN = "login"
    #: The gateway itself, unattended: startup (`idp.reseed`, the admin-email
    #: sweep).
    SYSTEM = "system"


class IdentityEventAction(enum.StrEnum):
    """What happened (ADR 0093 §3.1). The full set the design names — a later
    stage's call site is added to `gateway.identity_events.DETAIL_ALLOWLIST`,
    not to this enum, which is already exhaustive."""

    USER_CREATE = "user.create"
    USER_UPDATE = "user.update"
    USER_DISABLE = "user.disable"
    USER_ENABLE = "user.enable"
    USER_DELETE = "user.delete"
    #: ADR 0095: an administrator invited a person who has never signed in
    #: (any provider). `detail.groups` is the requested console groups.
    USER_INVITE = "user.invite"
    ADMIN_GRANT = "admin.grant"
    ADMIN_REVOKE = "admin.revoke"
    ADMIN_REFUSED_LAST = "admin.refused_last"
    PASSWORD_RESET = "password.reset"  # noqa: S105 -- an action name, not a credential
    #: A user was shown one of their own API keys again (`GATEWAY_SHOW_API_KEYS`).
    API_KEY_SHOW = "api_key.show"
    LOGIN_CREATE = "login.create"
    LOGIN_DELETE = "login.delete"
    LOGIN_DISABLE = "login.disable"
    # Not in the design's own action list (ADR 0093 §3.1) -- added at the
    # orchestrator's direction so a bundled login's re-enable is audited as
    # symmetrically as its disable, rather than only the gateway-side
    # user.enable standing for both halves of the action.
    LOGIN_ENABLE = "login.enable"
    IDENTITY_LINK = "identity.link"
    # §13.4/§8.2: a migration-created, unbound entry claimed at its first
    # real sign-in carries "claimed_unbound" so this row is distinguishable
    # from the ordinary bind_bundled_login case, which never sees one.
    # ADR 0095: an invite claimed by verified email carries "pending_claim".
    IDENTITY_BIND = "identity.bind"
    IDENTITY_DROP = "identity.drop"
    USER_MERGE = "user.merge"
    BREAK_GLASS = "break_glass"
    IDP_RESEED = "idp.reseed"
    #: An administrator removed a disabled, never-used previous provider row
    #: from the console. Plain VARCHAR(32) column, so no migration.
    IDP_REMOVE = "idp.remove"
    BOOTSTRAP_ADMIN = "bootstrap.admin"
    SESSIONS_REVOKE = "sessions.revoke"
    DEVICES_REVOKE = "devices.revoke"
    #: A user changed their own bundled-Authelia password, and a wrong current
    #: password given while trying. The second is also what the attempt limit
    #: counts: rows are shared by every worker process, and append-only. Plain
    #: VARCHAR(32) column, so no migration.
    PASSWORD_CHANGE = "password.change"  # noqa: S105 -- an action name, not a credential
    PASSWORD_CHANGE_FAILED = "password.change_failed"  # noqa: S105 -- likewise
    # ADR 0093 §9.3, stage (c)'s own addition: not in §3.1's original list,
    # written before the erasure design existed. The chat side of a delete
    # is retried indefinitely in the background, so its outcome needs an
    # audit trail of its own -- the gateway-side `user.delete` above fires
    # once, at the request that started it.
    CHAT_ERASURE_DONE = "chat.erasure_done"
    CHAT_ERASURE_RETRYING = "chat.erasure_retrying"
    # An administrator recomputed every active quota counter from the ledger.
    # Not an identity change, but this is the repository's one append-only
    # trail of administrator actions that override what the system believes.
    QUOTA_RECONCILE = "quota.reconcile"
    #: The same repair run by the gateway's own timer (conservative thresholds).
    QUOTA_RECONCILE_AUTO = "quota.reconcile.auto"
    #: Requests still ``in_progress`` after the sweep age, finalised as
    #: estimated and their reservation released (counts only).
    QUOTA_SWEEP_ABANDONED = "quota.sweep.abandoned"
    # A group name an identity provider reported, imported as a group from the
    # console (GATEWAY_OIDC__GROUP_IMPORT=manual), dismissed, or listed again.
    GROUP_IMPORT = "group.import"
    GROUP_DISMISS = "group.dismiss"
    GROUP_RESTORE = "group.restore"
    #: ADR 0095: an IdP group name mapped to an existing local group instead
    #: of imported. `detail.group` is the local group; the target label is the
    #: IdP name. Plain VARCHAR(32) column, so no migration.
    GROUP_MAP = "group.map"
    #: ADR 0096 (amended): every group's capability flag flipped at once from
    #: the console. `detail.capability` names the flag, `detail.value` the
    #: new state, `detail.count` how many groups changed. Plain VARCHAR(32)
    #: column, so no migration.
    GROUP_CAPABILITY_BULK = "group.capability_bulk"
    # ADR 0095: the join gate refused a sign-in (a stranger in `invite` or
    # `group` mode, or an account outside the required groups).
    # `detail.reason` is the mode that refused. Plain VARCHAR(32) column, so
    # no migration.
    ACCESS_REFUSED = "access.refused"
    # ADR 0101: an alias was created, changed (including a retarget) or
    # deleted. Model CRUD itself is not audited, so these are the first rows of
    # their kind here; the ADR asks for them explicitly, and a retarget is the
    # one model-affecting change whose consequences are invisible by design —
    # every client sees the same name and a different model answers, which is
    # exactly the change nobody would otherwise be able to reconstruct.
    # Plain VARCHAR(32) column, so no migration.
    ALIAS_CREATE = "alias.create"
    ALIAS_UPDATE = "alias.update"
    ALIAS_DELETE = "alias.delete"


#: Raised by both dialects' triggers, so a caller sees the same reason whether
#: the database driving the test suite is SQLite or the one behind a
#: deployment is PostgreSQL.
_IDENTITY_EVENTS_APPEND_ONLY_MESSAGE = "identity_events is append-only (ADR 0093)"

#: PostgreSQL has no bare "raise on write" trigger primitive, so the function
#: is the trigger body; SQLite's `RAISE(ABORT, …)` needs no function at all.
#: Every string here is exactly one statement, deliberately: `cursor.execute`
#: refuses more than one at a time on SQLite (`sqlite3.ProgrammingError: You
#: can only execute one statement at a time`), which is also why each is its
#: own `event.listen` / `op.execute` call below rather than one script.
#:
#: These live here, not only in the migration, because the unit suite builds
#: its schema from `Base.metadata.create_all()` (see `tests/conftest.py`) and
#: never runs Alembic — a trigger only the migration knew how to create would
#: be untested by every test in this repository.
IDENTITY_EVENTS_POSTGRES_FUNCTION_SQL = f"""
CREATE OR REPLACE FUNCTION identity_events_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION '{_IDENTITY_EVENTS_APPEND_ONLY_MESSAGE}';
END;
$$ LANGUAGE plpgsql;
"""

IDENTITY_EVENTS_POSTGRES_TRIGGER_SQL = """
CREATE TRIGGER identity_events_append_only
BEFORE UPDATE OR DELETE ON identity_events
FOR EACH ROW EXECUTE FUNCTION identity_events_append_only();
"""

IDENTITY_EVENTS_SQLITE_NO_UPDATE_TRIGGER_SQL = f"""
CREATE TRIGGER identity_events_no_update
BEFORE UPDATE ON identity_events
BEGIN
    SELECT RAISE(ABORT, '{_IDENTITY_EVENTS_APPEND_ONLY_MESSAGE}');
END;
"""

IDENTITY_EVENTS_SQLITE_NO_DELETE_TRIGGER_SQL = f"""
CREATE TRIGGER identity_events_no_delete
BEFORE DELETE ON identity_events
BEGIN
    SELECT RAISE(ABORT, '{_IDENTITY_EVENTS_APPEND_ONLY_MESSAGE}');
END;
"""


class DeploymentState(Base):
    """One row, ``id=1``: facts about this deployment, not about any identity
    (ADR 0093 §3.1). Just ``bootstrap_admin_consumed_at`` so far.

    A table of its own rather than a column added to something existing,
    because that one fact has no natural owner: not a `User`'s, since no
    administrator may exist yet when it is set, and not the provider row's,
    since a re-seeded issuer replaces that row while this fact must survive
    unchanged. Read and write it through `gateway.deployment_state`, which
    handles the row not existing yet (the unit suite's schema comes from
    `Base.metadata.create_all()`, which creates no rows) — never construct or
    query this class directly elsewhere.
    """

    __tablename__ = "deployment_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    #: Set the first time any administrator exists through any path (the
    #: bootstrap, the console, the CLI, or an env rule), and never cleared.
    #: `promote_bootstrap_admin` fires only while this is null — deactivating
    #: every administrator afterwards must not make it fire again (ADR 0093
    #: §5.3, closing review R1 / correction 2).
    bootstrap_admin_consumed_at: Mapped[datetime | None] = mapped_column(default=None)


class IdentityEvent(Base):
    """One append-only fact about an identity (ADR 0093 §3.1, closing R8).

    "Append-only" is a database guarantee here, not a convention among the
    routes that touch the table — unlike `OIDCPolicyConfig` and
    `DirectorySyncRun`, which stay insert-only because nothing calls
    `.update()` on them, not because anything stops it. An audit trail is
    exactly the table where that difference matters: see the trigger SQL
    above, attached to this table's `after_create` event just below, and
    executed again — from the same strings — by migration 0047.

    No foreign key on `actor_user_id` or `target_user_id`. A user who is later
    merged away or deleted must not take their history with them: the point of
    an audit row is that it outlives the account it describes. `actor_label`
    and `target_label` freeze the email or login name at the time, the same
    reason `UserIdentity.matched_email` is frozen rather than joined live.
    """

    __tablename__ = "identity_events"
    __table_args__ = (
        Index("ix_identity_events_actor_user", "actor_user_id", "at"),
        Index("ix_identity_events_target_user", "target_user_id", "at"),
        Index("ix_identity_events_action", "action", "at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    at: Mapped[datetime] = mapped_column(default=utcnow)
    actor_type: Mapped[IdentityEventActor] = mapped_column(
        _enum(IdentityEventActor, "identity_event_actor_type")
    )
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    actor_label: Mapped[str] = mapped_column(String(320), default="")
    action: Mapped[IdentityEventAction] = mapped_column(
        _enum(IdentityEventAction, "identity_event_action")
    )
    target_user_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    target_label: Mapped[str] = mapped_column(String(320), default="")
    issuer: Mapped[str | None] = mapped_column(String(512), default=None)
    subject: Mapped[str | None] = mapped_column(String(255), default=None)
    #: Per-action allowlisted keys only — enforced by `record_event`, never by
    #: this column. Never a password, digest, token or secret.
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, server_default=text("'{}'"))
    #: An operator's stated reason. Optional for every action; `record_event`
    #: stores a blank one as NULL.
    reason: Mapped[str | None] = mapped_column(Text, default=None)

    def __repr__(self) -> str:
        return f"<IdentityEvent {self.action} {self.actor_label} -> {self.target_label}>"


# SQLAlchemy 2.0.52's `DDL.__init__` itself carries no annotations (unlike the
# rest of the library, which is why it is not in the mypy overrides above) —
# hence the ignores below, each confined to this one constructor call.
for _statement in (IDENTITY_EVENTS_POSTGRES_FUNCTION_SQL, IDENTITY_EVENTS_POSTGRES_TRIGGER_SQL):
    event.listen(
        IdentityEvent.__table__,
        "after_create",
        DDL(_statement).execute_if(dialect="postgresql"),  # type: ignore[no-untyped-call]
    )
for _statement in (
    IDENTITY_EVENTS_SQLITE_NO_UPDATE_TRIGGER_SQL,
    IDENTITY_EVENTS_SQLITE_NO_DELETE_TRIGGER_SQL,
):
    event.listen(
        IdentityEvent.__table__,
        "after_create",
        DDL(_statement).execute_if(dialect="sqlite"),  # type: ignore[no-untyped-call]
    )


class AdminAuditEvent(Base):
    """One change an administrator made to configuration (issue P9).

    Distinct from `IdentityEvent`, which records who exists and who may sign in.
    This is the trail for what an administrator *configured*: models, prices,
    aliases, grants, providers and quota rules. It is written by
    `gateway.admin_audit.record_audit` in the same transaction as the change.

    `actor_user_id` is a real foreign key that goes NULL when the account is
    deleted; `actor_label` freezes the email at the time so the row still says
    who. `changes` holds before/after for the changed fields only, and never a
    credential: see `gateway.admin_audit` for how that is enforced.
    """

    __tablename__ = "admin_audit_events"
    __table_args__ = (
        Index("ix_admin_audit_events_created_at", "created_at"),
        Index("ix_admin_audit_events_actor", "actor_user_id", "created_at"),
        Index("ix_admin_audit_events_action", "action", "created_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    actor_label: Mapped[str] = mapped_column(String(320), default="")
    action: Mapped[str] = mapped_column(String(64))
    target_type: Mapped[str] = mapped_column(String(32))
    target_id: Mapped[str | None] = mapped_column(String(80), default=None)
    target_label: Mapped[str] = mapped_column(String(320), default="")
    changes: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, server_default=text("'{}'"))


class FXRate(Base):
    """The last known exchange rate for one currency pair (ADR 0054).

    One row per pair, updated daily. The table exists so the **fallback** —
    "use the last known rate when the API does not answer" — survives restarts
    and cache flushes; a rate that lives only in a rebuildable cache is a rate
    the deployment does not actually have.
    """

    __tablename__ = "fx_rates"
    __table_args__ = (Index("ix_fx_rates_base_quote", "base", "quote", unique=True),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    base: Mapped[str] = mapped_column(String(3))
    quote: Mapped[str] = mapped_column(String(3))
    rate: Mapped[Decimal] = mapped_column(Numeric(18, 10))
    fetched_at: Mapped[datetime] = mapped_column()

    def __repr__(self) -> str:
        return f"<FXRate {self.base}->{self.quote} {self.rate}>"


class QuotaNotificationSetting(Base):
    """A user's decision to be told when a quota reaches a percentage (ADR 0052).

    The rule is the administrator's; the threshold is the user's. Both must
    still hold: the API validates that the rule actually applies to the user
    who is subscribing, because a threshold on a quota that never constrains
    you is a mail subscription to somebody else's budget.
    """

    __tablename__ = "quota_notification_settings"
    __table_args__ = (
        sa.CheckConstraint("threshold >= 1 AND threshold <= 100", name="ck_quota_threshold_range"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    rule_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("limit_rules.id", ondelete="CASCADE"), primary_key=True
    )
    threshold: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class QuotaNotificationState(Base):
    """Where the announcements for one (user, rule) have got to.

    ``notified_pct`` is the highest usage percentage already announced. A
    threshold fires when the live percentage reaches it **above** this mark,
    and the mark is pulled back down whenever usage falls below it — a reset
    or the natural decay of a rolling window re-arms the threshold. Without
    the re-arm, one crossing in March would buy silence forever.
    """

    __tablename__ = "quota_notification_state"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    rule_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("limit_rules.id", ondelete="CASCADE"), primary_key=True
    )
    notified_pct: Mapped[int] = mapped_column(sa.Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class OIDCPolicyConfig(Base):
    """The identity policy, as an administrator set it from the console.

    See ADR 0048.

    **Append-only, newest row wins**, modelled on ``redaction_config`` (ADR
    0033) and for the same reason: whether a stranger can become a user by
    signing in is a governance decision, and "who opened that door, when, and
    why" is a question that outlives the row that changed it.

    **Every policy column is nullable, and null means "this row does not
    decide".** The environment's value stands per field, so a row can turn one
    knob without restating the deployment's other answers, and a deployment
    that never touches the console behaves exactly as it did before this table
    existed.

    What is deliberately *not* here: the issuer, the client secret, the
    redirect URI. Those are connection plumbing read once at startup
    (discovery is fetched once by design); making them hot would put the
    identity provider's reachability on the request path. The policy is what
    an operator actually changes.
    """

    __tablename__ = "oidc_config"
    __table_args__ = (Index("ix_oidc_config_created", "created_at"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    #: Whether a first-time sign-in may create a user row. Null = env decides.
    #: Superseded by `join_mode` (ADR 0095): kept one release so the console
    #: and scripts that still speak this field do not break, then deleted. The
    #: fold derives its value from `join_mode`; nothing writes it any more.
    auto_provision: Mapped[bool | None] = mapped_column(Boolean, default=None)
    #: What a first-time sign-in does when provisioning is off: "refuse" the
    #: stranger, or create the account inactive for an administrator to enable.
    #: Only meaningful while ``auto_provision`` is false in force. Superseded
    #: by `join_mode` (ADR 0095): same one-release stay as `auto_provision`.
    unknown_user_policy: Mapped[str | None] = mapped_column(String(16), default=None)
    #: One answer to "who may join" (ADR 0095): `open`, `approval`, `invite`
    #: or `group`. Null = the legacy columns of this same row decide, else the
    #: environment. Wins over the legacy columns when both are set.
    join_mode: Mapped[str | None] = mapped_column(String(16), default=None)
    #: The local group names `group` mode admits. Null = env decides.
    required_groups: Mapped[list[str] | None] = mapped_column(JSON, default=None)
    #: What a stranger without a required group gets in `group` mode:
    #: `refuse`, or an inactive account via `approval`. Null = env decides.
    group_fallback: Mapped[str | None] = mapped_column(String(16), default=None)
    #: Which claim names the person's groups — every IdP puts them somewhere
    #: different (Keycloak "realm_access.roles", Entra "groups", dot-paths
    #: resolved like the env setting's). Null = env decides.
    groups_claim: Mapped[str | None] = mapped_column(String(255), default=None)
    #: Which local group names confer ``is_admin``. Compared against *mapped*
    #: names — what a group is called here, not what the IdP calls it.
    admin_groups: Mapped[list[str] | None] = mapped_column(JSON, default=None)
    #: ADR 0096: who may hold each capability, as an administrator set it.
    #: ``everyone`` or ``groups``; null = the environment decides
    #: (``GATEWAY_ACCESS__CODE_AGENTS`` / ``GATEWAY_ACCESS__API_KEYS``).
    code_agents_mode: Mapped[str | None] = mapped_column(String(16), default=None)
    api_keys_mode: Mapped[str | None] = mapped_column(String(16), default=None)
    local_connectors_mode: Mapped[str | None] = mapped_column(String(16), default=None)
    #: Bring your own key: the default new groups are created with (`on`/`off`),
    #: null deferring to ``GATEWAY_ACCESS__BYOK`` and then to off.
    byok_mode: Mapped[str | None] = mapped_column(String(16), default=None)
    #: Console access: the default new groups are created with (`on`/`off`),
    #: null deferring to ``GATEWAY_ACCESS__CONSOLE`` and then to on.
    console_mode: Mapped[str | None] = mapped_column(String(16), default=None)
    #: Lifts the network guard on private providers' base URLs (loopback,
    #: RFC 1918 and so on). Null = ``GATEWAY_ACCESS__BYOK_PRIVATE_NETWORKS``,
    #: then off.
    byok_private_networks: Mapped[bool | None] = mapped_column(Boolean, default=None)
    #: [[idp_name, local_name], ...]: what an IdP group means here. Unmapped
    #: groups keep their own name. Many IdP groups may map to one local group.
    group_mappings: Mapped[list[list[str]] | None] = mapped_column(JSON, default=None)
    #: Why. Optional: unlike the redaction engine, no single change here is the
    #: "protects less" case that demands a sentence — refusing strangers is the
    #: cautious direction, and opening the door is at least a deliberate act
    #: this table records.
    reason: Mapped[str] = mapped_column(String(500), default="")
    # Nullable for the same reason as on `redaction_config`: erasing a user
    # must not delete the record of what they changed.
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    def __repr__(self) -> str:
        return f"<OIDCPolicyConfig at={self.created_at.isoformat()}>"


class RedactionConfig(Base):
    """Which redaction engine this deployment is running, as an admin set it.

    See ADR 0033.

    **Append-only, and the newest row wins.** Never updated, never deleted:
    switching redaction off is a decision about whether personal data leaves this
    deployment, and "who turned it off, when, and why" is a question a
    data-protection review asks about a window that has already closed. A mutable
    row answers it only for the most recent change, which is the one nobody needs
    to ask about.

    Modelled on ``quota_resets`` — the other table here that records a deliberate
    administrative act rather than a state — and on ``model_prices``, whose rows
    are append-only so a past request keeps the price it was billed at. Same
    argument, different stake.

    **No row means the environment decides.** A deployment that never touches the
    console behaves exactly as it did before this table existed, which is what
    keeps the upgrade silent. The API reports which of the two is in force,
    because "the console says http and the environment says noop" is otherwise
    invisible and is precisely the confusion this table introduces.

    What is deliberately *not* here: the endpoint, the placeholder key, and the
    other detection parameters. Those stay in the environment for now — the key
    especially, because it is a secret and because rotating it re-labels every
    transcript it ever labelled. The Presidio pattern-matching and NER switches
    are the exception: they are independent console decisions rather than
    connection secrets. Enabling an engine that needs an endpoint is refused
    when the environment has not provided one, rather than saved into a
    configuration that cannot run.
    """

    __tablename__ = "redaction_config"
    __table_args__ = (Index("ix_redaction_config_created", "created_at"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    #: A registry name, not an enum: engines register through the
    #: `llmp.redactors` entry point and their names cannot be enumerated in a
    #: schema (ADR 0026). Validated against the registry before the row is
    #: written, which is stricter than an enum would be — it also proves the
    #: engine is *installed*, not merely spelled correctly.
    engine: Mapped[str] = mapped_column(String(64))
    #: Null preserves the detector deployment's historic all-recognizers
    #: behaviour; non-null values are independent console decisions.
    presidio_pattern_matching: Mapped[bool | None] = mapped_column(Boolean, default=None)
    presidio_ner: Mapped[bool | None] = mapped_column(Boolean, default=None)
    #: The Detectors tab's per-engine switches. Null: not decided, ``presidio_ner`` applies.
    spacy_enabled: Mapped[bool | None] = mapped_column(Boolean, default=None)
    gliner_enabled: Mapped[bool | None] = mapped_column(Boolean, default=None)
    #: Why. Required by the API when switching to an engine that redacts nothing,
    #: optional otherwise: turning the layer off is the change that needs
    #: explaining, and demanding a sentence for every change trains people to
    #: type "x".
    reason: Mapped[str] = mapped_column(String(500), default="")
    # Nullable for the same reason as on `quota_resets`: erasing a user under
    # GDPR must not delete the record of what they changed.
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    def __repr__(self) -> str:
        return f"<RedactionConfig engine={self.engine} at={self.created_at.isoformat()}>"


class RedactionPolicyRecord(Base):
    """A named redaction policy: what to hide, with no scope (ADR 0113, section 0).

    This is what ADR 0038's scoped redaction rule became. It keeps the whole
    ``RedactionPolicy`` as JSON (patterns, entity types, a mode for each) and
    loses the five scopes: *when* a policy applies is a pipeline's business
    (``PrivacyPipeline``), so one policy can serve several pipelines and a
    pipeline's scope is edited without touching what is hidden.

    Policies combine by ``RedactionPolicy.combine`` (ADR 0038): the strictest
    mode wins per entity type, patterns are unioned, so adding a pipeline that
    uses another policy can only tighten.

    Mutable. The history a data-protection review asks about is the history of
    *requests*: ``usage_records`` stamps the policy id onto every one.
    """

    __tablename__ = "redaction_policies"

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(255), default="")
    #: A whole ``RedactionPolicy``.
    policy: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    is_active: Mapped[bool] = mapped_column(default=True)
    #: Whether a user's own pipeline may name this policy (in "apply" or in a
    #: "finds at least N items" condition). Off: only administrators' pipelines may.
    shared_with_users: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    reason: Mapped[str] = mapped_column(String(500), default="")
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)

    def __repr__(self) -> str:
        return f"<RedactionPolicyRecord {self.name!r} active={self.is_active}>"


class UserPolicy(Base):
    """A user's own redaction policy (ADR 0113, section 0; it replaces ADR 0112's rules).

    An ordered list of entries, each a custom pattern or a stricter mode for one
    entity type, folded in after the administrators' answer by
    ``redaction.user_rules.fold``: it can only tighten. No ``off``, no threshold,
    no allow-list, no placeholder style: the entry has no such field, so there is
    nothing to validate away. A user's pipeline names one to apply.
    """

    __tablename__ = "user_policies"
    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_user_policies_name"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(120))
    #: ``[{"kind": "pattern"|"mode", "name": ..., "regex": ...|null}]``: what to look for.
    rules: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class QuotaReset(Base):
    """A point in time before which usage no longer counts against a rule.

    Deliberately a watermark rather than a counter mutation. Counters are a
    rebuildable cache and the gateway recomputes them from the ledger when it finds
    the cache cold (ADR 0006), so zeroing a counter would be silently undone by the
    next rebuild. A row here survives that, because the rebuild reads it.

    It also cannot corrupt billing: ``usage_records`` is never touched, so a reset
    changes what the *quota* counts and leaves the monthly report exactly as it was.

    Rows are append-only and never deleted while the rule exists — zeroing someone's
    spending cap is a financially meaningful act and the trail is the point.
    """

    __tablename__ = "quota_resets"
    __table_args__ = (
        Index("ix_quota_resets_rule_effective", "rule_id", "effective_at"),
        Index("ix_quota_resets_rule_user", "rule_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    rule_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("limit_rules.id", ondelete="CASCADE"), index=True
    )
    # When the reset takes effect. Always "now" today: resets are immediate, and a
    # future value would be a schedule, which is deliberately not supported.
    effective_at: Mapped[datetime] = mapped_column(default=utcnow)
    # Who did it. Nullable so erasing a user under GDPR does not delete the audit
    # trail of the reset itself.
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    reason: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    # Null: the whole rule, everyone. Set: one user's consumption of a per-user
    # rule (``each_member`` or ``each_user``) and nobody else's. It is the user the
    # reset is *about*, unlike ``created_by``, who did it. CASCADE, not SET NULL:
    # a null would turn the row into a whole-rule reset and zero everyone, so an
    # erased user's resets go with them (the admin audit event keeps the trail),
    # and a merge moves them to the surviving account.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), default=None
    )

    rule: Mapped[LimitRule] = relationship(back_populates="resets")

    def __repr__(self) -> str:
        return f"<QuotaReset rule={self.rule_id} at={self.effective_at.isoformat()}>"


class PrivacyPipeline(Base):
    """A pipeline: when and how a kind of request is handled (ADR 0113, section 0).

    ``kind`` is read or content (ADR 0114: content covers chat, embeddings and rerank).
    ``who`` and ``target`` are the scope: a request meets only the pipelines whose scope
    covers it. ``rules`` is the ordered list of ``{id, name, enabled, policies, match,
    conditions, mode, overrides, action?}``; every rule of every pipeline in scope is
    evaluated (``gateway.privacy.combine``).

    ``owner_id`` null is an administrator's pipeline. A user's pipeline has its
    owner as the only ``who`` and can only tighten (validated on save, and again
    when read: a row that loosens is ignored). The rules are JSON, validated by
    ``gateway.privacy.pipelines``, so a new condition needs no migration.
    """

    __tablename__ = "privacy_pipelines"
    __table_args__ = (Index("ix_privacy_pipelines_kind", "kind", "position"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, default=None
    )
    kind: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(120))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    position: Mapped[int] = mapped_column(Integer, default=0)
    #: ``{"mode": "all"|"users"|"groups"|"keys", "ids": [uuid, ...]}``.
    who: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    #: ``{"mode": "all"|"only"|"except", "providers": [], "models": [], "model_types": []}``.
    target: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    rules: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class RoutingSettings(Base):
    """The deployment-wide defaults for routed aliases (one row; see `route_policy`).

    ``error_mode`` is what an alias with no setting of its own does with an
    upstream error. The rest are the attempt limit and the circuit breaker's
    thresholds. Every column default is today's behaviour, so a deployment that
    never opens this page behaves as before.
    """

    __tablename__ = "routing_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    error_mode: Mapped[str] = mapped_column(
        String(16), default="standard", server_default="standard"
    )
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, server_default=text("3"))
    breaker_failures: Mapped[int] = mapped_column(Integer, default=3, server_default=text("3"))
    breaker_cooldown_seconds: Mapped[int] = mapped_column(
        Integer, default=30, server_default=text("30")
    )
    breaker_first_byte_seconds: Mapped[int] = mapped_column(
        Integer, default=300, server_default=text("300")
    )
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class PrivacySettings(Base):
    """What an administrator makes available to users' own pipelines (one row).

    ``user_entity_types`` null means every type the detector offers; a list
    limits the types a user's policy may name. A policy is offered to users'
    pipelines by ``RedactionPolicyRecord.shared_with_users``.
    """

    __tablename__ = "privacy_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    user_entity_types: Mapped[list[str] | None] = mapped_column(JSON, default=None)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class PrivacyClassifier(Base):
    """A decision model for "classified as <classifier>" conditions (ADR 0113, section 0c).

    Scaffolding for large deployments: a configured chat model, plus a topic
    in plain words. It decides on meaning rather than on words, reading the text in
    chunks; any chunk positive makes the text positive. **Classifying sends the text
    to that model's provider.** Nothing is bundled and no topic is seeded: an
    administrator writes both. With no model chosen, or one that is inactive, the
    classifier is unavailable and a rule that names it follows the fail-closed rule.
    """

    __tablename__ = "privacy_classifiers"

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(64), unique=True)
    #: The topic, in plain words ("a message that asks for a refund").
    topic: Mapped[str] = mapped_column(String(1000), default="", server_default=text("''"))
    model_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("models.id", ondelete="SET NULL"), default=None
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class ProviderCatalogueEntry(Base):
    """An administrator-defined provider catalogue entry or override (layer 3).

    Merged in memory over the built-in YAML catalogue and the optional
    ``GATEWAY_PROVIDERS_DIR`` override directory by ``CatalogueState``.
    Changes apply without restarting the gateway and add zero per-request
    queries on ``/v1/*``.

    Never holds credentials: secret scanning and URL credential checks run
    before any row is written, matching the YAML file loader.
    """

    __tablename__ = "provider_catalogue_entries"

    #: Provider catalogue id (``^[a-z0-9][a-z0-9._-]{0,63}$``), matching YAML ``id``.
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    #: Validated ``EntryPatch`` fields (excluding ``id``), preserving explicit
    #: ``null`` values so an override can clear a lower layer's field.
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
