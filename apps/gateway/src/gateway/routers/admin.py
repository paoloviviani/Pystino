"""Administration: the catalogue, prices, group access, limits and users.

Every route here requires ``is_admin``. Until these existed the only ways to
change any of it were ``gateway seed``, the pricing importer, or SQL — which is
fine for a demo and not fine for an operator.

There is no HTML admin panel; the React console is the UI. That is a deliberate stop
short of Phase 2: the frontend owns presentation, and shipping a second UI here
would be a thing to migrate away from later.

Two rules the endpoints enforce rather than trust:

* **Prices are append-only.** There is no price edit, only a new effective-dated
  row, so the cost already recorded against past requests can never be rewritten.
* **Models are deactivated, never deleted.** Usage rows reference them, and
  ``ON DELETE SET NULL`` would silently turn historical spend into an
  unattributable row.
"""

from __future__ import annotations

import contextlib
import logging
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Literal, Protocol, cast, runtime_checkable
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Query, Request, Response, status
from fastapi.responses import PlainTextResponse
from llmp_shared import EntitySpan, PlaceholderMap
from sqlalchemy import (
    ColumnElement,
    CursorResult,
    Row,
    case,
    delete,
    func,
    or_,
    select,
    true,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased, selectinload

from gateway import identity_policy
from gateway.accounting.cost import select_price
from gateway.accounting.search_price import load_search_prices, select_search_price
from gateway.admin_audit import (
    headers_snapshot,
    limit_view,
    model_view,
    price_view,
    provider_view,
    record_audit,
    search_price_view,
)
from gateway.byok import (
    MAX_PRIVATE_MODELS,
    MODEL_KINDS,
    CatalogueScope,
    CatalogueScopeDep,
    check_private_url,
    delete_owned_catalogue,
    enforce_ceiling,
    refuse_my_prefix,
    require_headers,
    require_model_kind,
    require_plugin,
)
from gateway.capabilities import Capabilities, effective_capabilities, new_group_flags
from gateway.catalogue import Catalogue, CatalogueEntry
from gateway.config import (
    EffectivePolicy,
    EntityMode,
    PolicyDefinition,
    RedactionPolicy,
    RedactionSettings,
    Settings,
)
from gateway.deployment_state import mark_bootstrap_consumed
from gateway.deps import (
    AdminUserDep,
    ByokHttpDep,
    CatalogueDep,
    ControlHttpDep,
    ProvidersDep,
    QuotaDep,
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
from gateway.directory.service import bundled_users_file
from gateway.email_config import effective_smtp
from gateway.email_normalize import is_trusted_email
from gateway.erasure import attempt_erasure, preview_chat_erasure, queue_erasure
from gateway.errors import (
    BadRequestError,
    ContentBlockedError,
    GatewayError,
    ServiceUnavailableError,
    UpstreamUnavailableError,
)
from gateway.fx import FXService
from gateway.group_import import grant_default_group, map_seen_group
from gateway.identity_events import record_event
from gateway.identity_registry import (
    active_bundled_provider,
    lock_reseed,
    removal_blocker,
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
from gateway.model_status import ModelStatus, model_status
from gateway.models import (
    ApiKey,
    Base,
    BillingMode,
    ChatErasure,
    ChatErasureStatus,
    DirectoryEntry,
    Group,
    GroupModelAccess,
    GroupSource,
    IdentityEventAction,
    IdentityEventActor,
    IdentityProvider,
    IdpAuthorizationCode,
    LimitAppliesTo,
    LimitMetric,
    LimitRule,
    LimitScope,
    LocalCredential,
    Membership,
    MembershipSource,
    ModelDef,
    ModelKind,
    ModelPrice,
    ModelRouteTarget,
    OIDCPolicyConfig,
    PriceSource,
    Provider,
    ProviderKind,
    QuotaReset,
    RedactionConfig,
    RedactionPolicyRecord,
    RefreshCredential,
    SearchPrice,
    SeenGroup,
    SeenGroupUser,
    UsageRecord,
    UsageSource,
    UsageStatus,
    User,
    UserIdentity,
    UserModelAccess,
)
from gateway.oidc import PENDING_USER_ISSUER, other_active_admin_exists
from gateway.oidc_policy import (
    CAPABILITY_MODES,
    GROUP_FALLBACKS,
    JOIN_MODES,
    LEGACY_CAPABILITY_MODES,
    effective_policy,
    environment_policy,
    pending_policy_row,
)
from gateway.pagination import Page, PageDep, count_of
from gateway.periods import PeriodKind
from gateway.plugins import registry as plugin_registry
from gateway.plugins.search import SearchModelOffer
from gateway.pricing import (
    ANONYMOUS_UNPARSABLE,
    LITELLM_CATALOGUE_URL,
    CataloguePrice,
    CatalogueUnavailable,
    default_features,
    facts_by_id,
    fetch_catalogue,
    kinds_by_id,
    limits_by_id,
    parse_catalogue,
    parse_litellm_catalogue,
    parse_openrouter_catalogue,
)
from gateway.pricing import (
    # Aliased: the two routes below take a `fill_missing_prices` query parameter,
    # and a function of the same name in the module scope would read as if the
    # parameter were calling itself.
    fill_missing_prices as fill_prices_from_community,
)
from gateway.providers import ProviderConfigurationError
from gateway.quota import QuotaUnavailable
from gateway.quota.engine import Measurement, is_per_user
from gateway.quota_usage import override_replacing, user_quota_entries
from gateway.redaction import Redactor
from gateway.redaction import registry as redaction_registry
from gateway.redaction.http import EngineUnavailableError, apply_spans
from gateway.redaction.resolver import RedactionResolver, build_for, current_engine
from gateway.reporting import (
    GroupBy,
    GroupByParam,
    ReportFilter,
    SplitByParam,
    build_report,
    report_to_csv,
    resolve_period,
)
from gateway.request_log import RequestLogFilter, list_requests, requests_to_csv
from gateway.schemas import (
    AliasPointer,
    BundledUserCreatedResponse,
    CatalogueDiscoveryResponse,
    CatalogueDriftRow,
    CatalogueEntryResponse,
    CatalogueOriginResponse,
    CataloguePriceHintResponse,
    CatalogueRetentionResponse,
    CatalogueSourceResponse,
    ChatSharedResource,
    DeletePreviewResponse,
    DeleteUserRequest,
    DeleteUserResponse,
    DiscoveredModel,
    EmailSettingsResponse,
    EmailTestRequest,
    EmailTestResponse,
    GroupAdminResponse,
    GroupCapabilityBulkRequest,
    GroupCapabilityBulkResponse,
    GroupCreateRequest,
    GroupMemberAddRequest,
    GroupSearchBackendRequest,
    GroupUpdateRequest,
    GroupUsageRow,
    IdentityProviderResponse,
    IdentityRef,
    InvitedUserResponse,
    InviteTextResponse,
    LimitRuleCreateRequest,
    LimitRuleResetRequest,
    LimitRuleResponse,
    LimitRuleUpdateRequest,
    ManualImportPrice,
    MergePreviewResponse,
    MergeRequest,
    MergeResponse,
    ModelAdminPage,
    ModelAdminResponse,
    ModelCreateRequest,
    ModelImportRequest,
    ModelImportResponse,
    ModelImportResult,
    ModelKindCount,
    ModelProbeProposal,
    ModelProbeResponse,
    ModelUpdateRequest,
    OidcMappingRule,
    OidcPolicyChange,
    OidcPolicyPreviewResponse,
    OidcPolicyResponse,
    OidcPolicyUpdateRequest,
    PasswordResetResponse,
    PendingErasuresResponse,
    PriceCreateRequest,
    PriceResponse,
    ProviderCreateRequest,
    ProviderPluginResponse,
    ProviderResponse,
    ProviderTestResponse,
    ProviderUpdateRequest,
    QuotaHealthResponse,
    QuotaReconcileEntry,
    QuotaReconcileResponse,
    QuotaResetResponse,
    QuotaWindowHealth,
    RedactionActivity,
    RedactionConfigChange,
    RedactionEngineOption,
    RedactionEngineRequest,
    RedactionPreviewRequest,
    RedactionPreviewResponse,
    RedactionPreviewSpan,
    RedactionServiceHealth,
    RedactionStatusResponse,
    RequestLogRow,
    SearchBackendDeleteResponse,
    SearchPriceCreateRequest,
    SearchPriceResponse,
    SeenGroupImportResponse,
    SeenGroupMapRequest,
    SeenGroupPage,
    SeenGroupResponse,
    SignInCreateRequest,
    UsageReport,
    UserAdminResponse,
    UserCreateRequest,
    UserQuotaSummary,
    UserQuotaUsage,
    UserStatusCounts,
    UserUpdateRequest,
)
from gateway.secrets import SecretBox, SecretsUnavailableError, hint_for
from gateway.server_probe import ModelProbe, ServerProbe, probe_server
from gateway.types import utcnow


def _pairs[K, V](rows: Sequence[Row[tuple[K, V]]]) -> dict[K, V]:
    """Turn a two-column result set into a typed dict.

    Neither obvious spelling works on its own: ``dict(rows)`` loses the types
    (SQLAlchemy's ``Row`` is a Sequence, so mypy infers ``dict[Never, Never]``),
    while a ``{k: v for k, v in rows}`` comprehension keeps them and trips ruff's
    C416. Indexing satisfies both, and doing it here means explaining it once
    rather than at four call sites.
    """
    return {row[0]: row[1] for row in rows}


def _matches(needle: str, *columns: InstrumentedAttribute[str | None]) -> ColumnElement[bool]:
    """A case-insensitive substring search across several columns.

    Once a listing is paginated, filtering has to happen in the database:
    narrowing the fifty rows that came back is not a search, it is a search of
    page one. So the console's search box is a query parameter now.

    ``%`` and ``_`` in what the operator typed are escaped, or a search for
    ``gpt_4`` would quietly also match ``gpt-4``. ``ilike`` is native on
    Postgres and emulated by SQLAlchemy elsewhere, which is what the tests run
    on.
    """
    escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped}%"
    return or_(*(column.ilike(pattern, escape="\\") for column in columns))


logger = logging.getLogger(__name__)

#: The built-in extractor's provider and models are the deployment's own readers: always there.
BUILTIN_READER_KEPT = (
    "The built-in reader can't be removed; deactivate it or limit who may use it instead."
)


def _is_builtin_reader_provider(provider: Provider | None) -> bool:
    return provider is not None and (
        provider.kind == ProviderKind.INTERNAL or provider.plugin == "extractor"
    )


router = APIRouter(prefix="/api/admin", tags=["administration"])

#: The same provider, model, catalogue and price operations for a member who holds
#: the bring-your-own-key capability, acting on their own rows (`gateway.byok`).
#: Each handler below that carries `scope: CatalogueScopeDep` is registered on
#: both routers, so there is one implementation and the two cannot drift.
me_router = APIRouter(prefix="/api/me", tags=["bring-your-own-key"])


class ConflictError(GatewayError):
    status_code = status.HTTP_409_CONFLICT
    error_type = "invalid_request_error"
    code = "already_exists"


class LastAdminError(GatewayError):
    """ADR 0093 §5.5: refuses whatever would leave zero active administrators,
    self included. Distinct from `ConflictError`'s `already_exists` so a
    console can tell "this address is taken" from "this would lock everyone
    out" without parsing the message."""

    status_code = status.HTTP_409_CONFLICT
    error_type = "invalid_request_error"
    code = "last_admin"


class NotFoundError(GatewayError):
    status_code = status.HTTP_404_NOT_FOUND
    error_type = "invalid_request_error"
    code = "not_found"


class UnprocessableError(GatewayError):
    """Well-formed, but names something the object cannot do."""

    status_code = 422
    error_type = "invalid_request_error"
    code = "unprocessable"


async def _unpriced_counts(session: SessionDep) -> dict[uuid.UUID | None, int]:
    """Active, unpriced, non-internal models per provider.

    Keyed `uuid.UUID | None` because that is what ``models.provider_id`` now
    declares. A None cannot actually appear: the query filters aliases out, and
    `ck_models_alias_or_served` requires a provider on every row that is not
    one. Annotating the real type rather than silencing it means a future change
    to that column surfaces here instead of being absorbed.
    """
    """Active models with no price row, per provider.

    An unpriced model bills zero and, more importantly, *reserves* zero — so a
    cost ceiling never trips for it. That is a hole in any billing mode, and a
    sharp one in `provider_reported`, where the counterparty's figure arrives too
    late to admit on.

    Models behind an internal provider are excluded, deliberately: their
    unpricedness is the design, not an oversight — the deployment's own
    extractor charges nothing because there is no counterparty to pay, and
    `plugins/extractor.py` says so at source. Warning about it would put the
    one chip on the providers screen that looks exactly like a billing hole
    while being the opposite, which is how the row came to be noticed as
    clutter in the first place. `_model_counts` stays complete on purpose: it
    is the blast radius of deactivating or deleting a provider, and the
    extractor's single model is blast radius all the same.
    """
    stmt = (
        select(ModelDef.provider_id, func.count(ModelDef.id))
        .join(Provider, Provider.id == ModelDef.provider_id)
        .outerjoin(ModelPrice, ModelPrice.model_id == ModelDef.id)
        .where(
            ModelDef.is_active.is_(True),
            # Served models only (ADR 0101). The inner join above already drops
            # aliases, since they have no provider; naming it makes that a
            # decision rather than a coincidence, and keeps it true if that join
            # is ever made outer.
            ModelDef.is_alias.is_(False),
            ModelPrice.id.is_(None),
            Provider.kind != ProviderKind.INTERNAL,
        )
        .group_by(ModelDef.provider_id)
    )
    # Keyed `uuid.UUID | None` because that is the column's declared type, and
    # neither query below can produce a None: both filter `is_alias` out, and
    # `ck_models_alias_or_served` requires a provider on every row that is not
    # an alias. Written out rather than silenced, so the narrowing survives the
    # column becoming nullable again.
    return _pairs((await session.execute(stmt)).all())


async def _unpriced_count(session: SessionDep, provider_id: uuid.UUID) -> int:
    return (await _unpriced_counts(session)).get(provider_id, 0)


def _plugin_is_self_hosted(name: str | None) -> bool:
    """Whether the named plugin is a server the administrator runs (vLLM, ...)."""
    return plugin_registry.is_self_hosted(name)


def _plugin_kind(name: str | None) -> str | None:
    """What the named plugin says it is, or None if it is not installed.

    Reported alongside the configured `kind` so a mismatch is visible: naming
    the Cortecs plugin while leaving `kind` as `provider` is a configuration a
    console can point at rather than a silent inconsistency.
    """
    try:
        return str(plugin_registry.resolve(name).kind.value)
    except plugin_registry.UnknownPluginError:
        return None


def _price_response(price: ModelPrice | None) -> PriceResponse | None:
    if price is None:
        return None
    return PriceResponse(
        id=price.id,
        input_per_mtok=price.input_per_mtok,
        output_per_mtok=price.output_per_mtok,
        cache_read_per_mtok=price.cache_read_per_mtok,
        cache_write_per_mtok=price.cache_write_per_mtok,
        per_image=price.per_image,
        per_image_by_size=(
            {size: Decimal(rate) for size, rate in price.per_image_by_size.items()}
            if price.per_image_by_size
            else None
        ),
        per_extra_megapixel=price.per_extra_megapixel,
        per_page=price.per_page,
        per_minute=price.per_minute,
        per_search=price.per_search,
        currency=price.currency,
        effective_from=price.effective_from,
        source=price.source.value,
    )


def _model_response(
    model: ModelDef,
    granted_to: list[str],
    granted_to_users: list[str] | None = None,
    aliases_pointing_here: list[AliasPointer] | None = None,
) -> ModelAdminResponse:
    """A served model, for the admin list and the detail page.

    Only ever a served model (ADR 0101). Aliases are not in this surface at
    all — they have their own routes under `/api/admin/aliases` — so the two
    asserts below are not defensive noise: `_load_model` and `list_models` both
    exclude them, and these lines exist to make that a fact the type checker
    enforces rather than a comment somebody can delete.
    """
    assert model.provider is not None, "guaranteed by ck_models_alias_or_served"
    assert model.provider_id is not None and model.upstream_model is not None, (
        "guaranteed by ck_models_alias_or_served"
    )
    return ModelAdminResponse(
        id=model.id,
        name=model.name,
        upstream_model=model.upstream_model,
        provider_id=model.provider_id,
        provider_name=model.provider.name,
        provider_out_of_credit_at=model.provider.out_of_credit_at,
        # Surfaced per model because deactivating a provider silently takes every
        # model behind it out of service, and the catalogue is where that is
        # noticed.
        provider_is_active=model.provider.is_active,
        # Same fact, second use: screens that present models as choices read
        # the kind to leave infrastructure out of the catalogue, exactly as
        # `kind` lets them set search tiers aside.
        provider_kind=model.provider.kind.value,
        provider_self_hosted=_plugin_is_self_hosted(model.provider.plugin),
        kind=model.kind.value,
        display_name=model.display_name,
        description=model.description,
        is_active=model.is_active,
        is_public=model.is_public,
        context_window=model.context_window,
        max_output_tokens=model.max_output_tokens,
        max_input_tokens=model.max_input_tokens,
        default_reasoning_effort=model.default_reasoning_effort,
        reasoning_efforts=list(model.reasoning_efforts) if model.reasoning_efforts else None,
        input_modalities=list(model.input_modalities or []),
        output_modalities=list(model.output_modalities or []),
        supported_features=list(model.supported_features or []),
        created_at=model.created_at,
        current_price=_price_response(select_price(list(model.prices))),
        granted_to=granted_to,
        granted_to_users=granted_to_users or [],
        aliases_pointing_here=aliases_pointing_here or [],
    )


async def _grants_by_model(
    session: SessionDep, model_ids: Sequence[uuid.UUID] | None = None
) -> dict[uuid.UUID, list[str]]:
    """Group grants, narrowed to the models being rendered.

    The listing shows one page of models, so the grant tables are read for that
    page only: unbounded here means catalogue size times group count.
    """
    stmt = select(GroupModelAccess.model_id, Group.name).join(
        Group, Group.id == GroupModelAccess.group_id
    )
    if model_ids is not None:
        stmt = stmt.where(GroupModelAccess.model_id.in_(model_ids))
    rows = (await session.execute(stmt)).all()
    grants: dict[uuid.UUID, list[str]] = {}
    for model_id, group_name in rows:
        grants.setdefault(model_id, []).append(group_name)
    return grants


async def _user_grants_by_model(
    session: SessionDep, model_ids: Sequence[uuid.UUID] | None = None
) -> dict[uuid.UUID, list[str]]:
    """Personal grants, which are unioned with group grants at request time."""
    stmt = select(UserModelAccess.model_id, func.coalesce(User.email, User.subject)).join(
        User, User.id == UserModelAccess.user_id
    )
    if model_ids is not None:
        stmt = stmt.where(UserModelAccess.model_id.in_(model_ids))
    rows = (await session.execute(stmt)).all()
    grants: dict[uuid.UUID, list[str]] = {}
    for model_id, label in rows:
        grants.setdefault(model_id, []).append(label)
    return grants


async def _load_model(
    session: SessionDep,
    model_id: uuid.UUID,
    *,
    grantable: bool = False,
    scope: CatalogueScope | None = None,
) -> ModelDef:
    """A **served** model by id, for an endpoint that only means served models.

    An alias id is refused here rather than half-worked (ADR 0101). Every
    caller of this function reads `model.provider`, `model.upstream_model` or
    the provider's kind, and an alias has none of them: a PATCH that got
    through would set a provider on an alias row and trip the check constraint
    as an unhandled `IntegrityError`, and a price edit would write a rate onto a
    row that never reaches a provider.

    400 and not 404, with a code, because this is not "no such model" — the row
    is right there, under a different name for the same thing, and an
    administrator who passed an alias id can be told where to edit it.

    ``grantable`` lifts the refusal for the two **grant** endpoints, which are
    the exception the whole design stands on: an alias row uses
    `group_model_access`, `user_model_access` and `is_public` exactly as a model
    does (ADR 0101, decision 1), and granting an alias is the point of having
    one. Refusing the alias id there would leave an alias that only `is_public`
    could ever reach. What a grant endpoint does with the row is nothing — it
    reads the id, writes an access row, and touches no served-model column — so
    the reason for the refusal does not apply. Everything else keeps it.
    """
    # `scope` is whose catalogue this is: the deployment's when omitted, so every
    # admin-only caller (grants, aliases, search) can never reach a private model
    # by id. Another user's model is "no such model", not "forbidden".
    model = (
        await session.execute(
            select(ModelDef)
            .where(
                ModelDef.id == model_id,
                scope.model_filter() if scope is not None else ModelDef.owner_id.is_(None),
            )
            .options(selectinload(ModelDef.prices), selectinload(ModelDef.provider))
        )
    ).scalar_one_or_none()
    if model is None:
        raise NotFoundError(f"No model with id {model_id}.")
    if model.is_alias and not grantable:
        raise BadRequestError(
            f"{model.name!r} is a model alias, not a served model. Edit it under "
            "Routing (/api/admin/aliases), which is where its target and "
            "availability live.",
            code="model_is_alias",
        )
    return model


async def _load_provider(
    session: SessionDep, provider_id: uuid.UUID, scope: CatalogueScope | None = None
) -> Provider:
    provider = (
        await session.execute(
            select(Provider).where(
                Provider.id == provider_id,
                scope.provider_filter() if scope is not None else Provider.owner_id.is_(None),
            )
        )
    ).scalar_one_or_none()
    if provider is None:
        raise NotFoundError(f"No provider with id {provider_id}.")
    return provider


def _require_decision_provider(provider: Provider, model_name: str) -> None:
    """Refuse a `decision` model whose provider type has no decision support.

    At creation rather than at the first request (ADR 0100, decision 4): the
    administrator learns it where they can fix it, and not from a caller's 400.
    """
    from gateway.routers.decisions import require_decision_support

    require_decision_support(provider, model_name)


# -- providers ---------------------------------------------------------------
#
# Adding an inference endpoint is configuration, not a deploy (ADR 0027). The
# API key is write-only throughout: it goes in encrypted and never comes back
# out, only a hint.


def _catalogue_entry_response(entry: CatalogueEntry) -> CatalogueEntryResponse:
    return CatalogueEntryResponse(
        id=entry.id,
        name=entry.name,
        description=entry.description,
        plugin=entry.plugin,
        base_url=entry.effective_base_url,
        base_url_example=entry.base_url_example,
        notes=list(entry.notes),
        prefix=entry.prefix,
        region=entry.region,
        region_note=entry.region_note,
        sources=[
            CatalogueSourceResponse(url=x.url, retrieved=x.retrieved, covers=x.covers)
            for x in entry.sources
        ],
        retention=CatalogueRetentionResponse(
            status=entry.retention.status,
            zero_data_retention=entry.retention.zero_data_retention,
            zero_data_retention_available=entry.retention.zero_data_retention_available,
            retention_days=entry.retention.retention_days,
            trains_on_customer_data=entry.retention.trains_on_customer_data,
            note=entry.retention.note,
            source_url=entry.retention.source_url,
        ),
        price_hints=[
            CataloguePriceHintResponse(
                model=h.model,
                effective_from=h.effective_from,
                currency=h.currency,
                input_per_mtok=h.input_per_mtok,
                output_per_mtok=h.output_per_mtok,
                cache_read_per_mtok=h.cache_read_per_mtok,
                cache_write_per_mtok=h.cache_write_per_mtok,
                per_image=h.per_image,
                per_page=h.per_page,
                per_minute=h.per_minute,
            )
            for h in entry.prices
        ],
        origins=[
            CatalogueOriginResponse(field=name, layer=origin.layer, file=origin.file)
            for name, origin in sorted(entry.origins.items())
        ],
    )


def _catalogue_entry_or_400(
    catalogue: Catalogue, catalogue_id: str | None
) -> CatalogueEntry | None:
    """The named entry; ``None`` for no id (or an empty one, which unlinks)."""
    if not catalogue_id:
        return None
    entry = catalogue.get(catalogue_id)
    if entry is None:
        raise BadRequestError(
            f"No catalogue entry {catalogue_id!r}. Known: "
            f"{', '.join(e.id for e in catalogue.ordered()) or 'none'}.",
            code="unknown_catalogue_entry",
        )
    return entry


def _provider_response(
    provider: Provider, model_count: int, unpriced: int = 0, catalogue: Catalogue | None = None
) -> ProviderResponse:
    entry = catalogue.get(provider.catalogue_id) if catalogue is not None else None
    return ProviderResponse(
        catalogue_id=provider.catalogue_id,
        catalogue=_catalogue_entry_response(entry) if entry is not None else None,
        catalogue_missing=bool(provider.catalogue_id) and entry is None,
        id=provider.id,
        name=provider.name,
        description=provider.description,
        base_url=provider.base_url,
        api_key_hint=provider.api_key_hint,
        has_api_key=bool(provider.api_key_encrypted),
        extra_headers=dict(provider.extra_headers or {}),
        is_active=provider.is_active,
        plugin=provider.plugin,
        kind=provider.kind.value,
        billing_mode=provider.billing_mode.value,
        prefix=provider.prefix,
        unpriced_model_count=unpriced,
        plugin_kind=_plugin_kind(provider.plugin),
        out_of_credit_at=provider.out_of_credit_at,
        model_count=model_count,
        created_at=provider.created_at,
        updated_at=provider.updated_at,
    )


async def _model_counts(session: SessionDep) -> dict[uuid.UUID | None, int]:
    """How many models each provider serves.

    Shown beside every provider because it is the blast radius of deactivating
    or deleting one, and an operator should see it before the click rather than
    after.
    """
    rows = (
        await session.execute(
            select(ModelDef.provider_id, func.count(ModelDef.id))
            # Served models only (ADR 0101). Without this an alias lands under a
            # `None` key — which is then looked up as "models behind this
            # provider" and never matches, so the delete guard silently stops
            # counting aliases. Correct today by accident; this makes it
            # correct on purpose.
            .where(ModelDef.is_alias.is_(False))
            .group_by(ModelDef.provider_id)
        )
    ).all()
    return _pairs(rows)


def _byok_plugin_ok(plugin_name: str | None) -> bool:
    """Whether a member may add a provider of this type (see `byok.require_plugin`)."""
    try:
        require_plugin(plugin_name)
    except BadRequestError:
        return False
    return True


def _store_api_key(provider: Provider, secrets: SecretBox, plaintext: str) -> None:
    """Encrypt and attach a credential, or clear it.

    The hint is derived here, at write time, so displaying a provider never
    needs the decryption key.
    """
    if not plaintext:
        provider.api_key_encrypted = ""
        provider.api_key_hint = ""
        return
    try:
        provider.api_key_encrypted = secrets.encrypt(plaintext)
    except SecretsUnavailableError as exc:
        raise BadRequestError(str(exc), code="secret_key_missing") from exc
    provider.api_key_hint = hint_for(plaintext)


@router.get("/provider-catalogue", response_model=list[CatalogueEntryResponse])
@me_router.get("/provider-catalogue", response_model=list[CatalogueEntryResponse])
async def list_provider_catalogue(
    scope: CatalogueScopeDep, catalogue: CatalogueDep
) -> list[CatalogueEntryResponse]:
    """The provider catalogue as read at startup, each field with its origin.

    Read-only by design: the catalogue is files, edited where they live, and
    applied on restart. Not paginated: a few dozen entries, never a listing that
    grows with use.
    """
    entries = catalogue.ordered()
    if scope.private:
        # Only the entries a member could actually add: language-model
        # providers. The rest are deployment infrastructure.
        entries = [entry for entry in entries if _byok_plugin_ok(entry.plugin)]
    return [_catalogue_entry_response(entry) for entry in entries]


@router.get("/providers", response_model=Page[ProviderResponse])
@me_router.get("/providers", response_model=Page[ProviderResponse])
async def list_providers(
    scope: CatalogueScopeDep, session: SessionDep, page: PageDep, catalogue: CatalogueDep
) -> Page[ProviderResponse]:
    stmt = select(Provider).where(scope.provider_filter()).order_by(Provider.name)
    total = await count_of(session, stmt)
    providers = (await session.execute(page.apply(stmt))).scalars().all()
    counts = await _model_counts(session)
    unpriced = await _unpriced_counts(session)
    return page.page(
        [
            _provider_response(
                provider, counts.get(provider.id, 0), unpriced.get(provider.id, 0), catalogue
            )
            for provider in providers
        ],
        total,
    )


@router.get("/provider-plugins", response_model=list[ProviderPluginResponse])
@me_router.get("/provider-plugins", response_model=list[ProviderPluginResponse])
async def list_provider_plugins(scope: CatalogueScopeDep) -> list[ProviderPluginResponse]:
    """The provider types this deployment can offer.

    Read from the registry, so installing a plugin makes it selectable without a
    console release. Not paginated: this is a handful of installed packages, not
    a listing that grows with use. A member adding their own provider is offered
    only the language-model types (never a search backend or this deployment's
    extractor).
    """
    entries = plugin_registry.describe()
    if scope.private:
        entries = [entry for entry in entries if entry["kind"] in ("provider", "router")]
    return [ProviderPluginResponse.model_validate(entry) for entry in entries]


@router.post("/providers", response_model=ProviderResponse, status_code=status.HTTP_201_CREATED)
@me_router.post("/providers", response_model=ProviderResponse, status_code=status.HTTP_201_CREATED)
async def create_provider(
    payload: ProviderCreateRequest,
    scope: CatalogueScopeDep,
    session: SessionDep,
    secrets: SecretsDep,
    catalogue: CatalogueDep,
    providers: ProvidersDep,
) -> ProviderResponse:
    """Add an inference endpoint.

    No model points at it yet, so creating one changes nothing observable until
    a model is created against it or repointed.

    The endpoint may be omitted when the chosen plugin knows it (Cortecs does);
    an operator re-typing a URL the plugin already knows is a typo with extra
    steps. A type with no default — the generic OpenAI-compatible one, whose
    endpoints range from a cloud API to a laptop's Ollama — still requires one.

    A ``catalogue_id`` names the catalogue entry this provider is an instance of
    (backlog P4). What the request leaves out (plugin, endpoint, prefix) is taken
    from the entry; what it states wins. The entry is linked, not copied.
    """
    entry = _catalogue_entry_or_400(catalogue, payload.catalogue_id)
    fields_given = payload.model_fields_set
    plugin_name = payload.plugin
    prefix = payload.prefix
    base_url = payload.base_url
    if entry is not None:
        if "plugin" not in fields_given:
            plugin_name = entry.plugin
        if "prefix" not in fields_given:
            prefix = entry.prefix
        if base_url is None:
            base_url = entry.effective_base_url
    if base_url is None:
        plugin = plugin_registry.resolve(plugin_name)
        base_url = getattr(plugin, "default_base_url", None)
        if base_url is None:
            raise BadRequestError(
                f"The {plugin.label!r} type has no default endpoint — give the base URL."
            )

    if scope.private:
        # A member's own provider: language models only, a base URL the
        # network guard allows, and no headers that interfere with the request.
        require_plugin(plugin_name, payload.kind)
        require_headers(payload.extra_headers)
        await check_private_url(providers, base_url)
        await enforce_ceiling(session, scope, models=False)

    provider = Provider(
        id=uuid.uuid4(),
        owner_kind="user" if scope.owner is not None else None,
        owner_id=scope.owner.id if scope.owner is not None else None,
        name=payload.name,
        description=payload.description,
        base_url=base_url.rstrip("/"),
        extra_headers=payload.extra_headers,
        is_active=payload.is_active,
        plugin=plugin_name,
        kind=ProviderKind(payload.kind),
        billing_mode=BillingMode(payload.billing_mode),
        prefix=prefix,
        catalogue_id=entry.id if entry is not None else None,
    )
    if payload.api_key is not None:
        _store_api_key(provider, secrets, payload.api_key.get_secret_value())

    session.add(provider)
    scope.audit(
        session,
        "provider.create",
        "provider",
        provider.id,
        provider.name,
        after=provider_view(provider),
        markers={"api_key": "set"} if payload.api_key is not None else None,
    )
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError(f"A provider named {payload.name!r} already exists.") from exc
    await session.refresh(provider)

    # A search backend gets its grant anchor here: one model row, named after
    # the backend, that the access grants hang on and that /v1/search resolves
    # (ADR 0071). Tiers are body fields now, not models, so there is nothing
    # to import — the backend exists, therefore it may be granted.
    if provider.kind == ProviderKind.SEARCH:
        refuse_my_prefix(provider.name)
        session.add(
            ModelDef(
                name=provider.name,
                # A backend whose models are engines (Eden AI) starts on its
                # default engine; every other backend has one model, "search".
                upstream_model=getattr(
                    plugin_registry.resolve(provider.plugin), "default_search_model", "search"
                ),
                provider_id=provider.id,
                kind=ModelKind.SEARCH,
                input_modalities=["text"],
                output_modalities=["text"],
                supported_features=[],
            )
        )
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            # The name comes from the payload, not the row: the rollback just
            # expired every loaded instance, and an f-string that refreshed
            # one would raise DetachedInstanceError from inside its own error
            # handler.
            raise ConflictError(
                f"A model named {payload.name!r} already exists, so the "
                "backend's grant anchor could not be created."
            ) from exc

    return _provider_response(provider, 0, catalogue=catalogue)


@router.patch("/providers/{provider_id}", response_model=ProviderResponse)
@me_router.patch("/providers/{provider_id}", response_model=ProviderResponse)
async def update_provider(
    provider_id: uuid.UUID,
    payload: ProviderUpdateRequest,
    scope: CatalogueScopeDep,
    session: SessionDep,
    secrets: SecretsDep,
    providers: ProvidersDep,
    catalogue: CatalogueDep,
) -> ProviderResponse:
    """Change a provider.

    ``name`` is editable, which it was not. The argument against was that
    people refer to a provider by name and a rename makes past mentions wrong —
    true, and outweighed by the case that actually happens: it was mistyped
    when it was created. There is no way out of that otherwise, because a
    provider serving any model refuses to be deleted, so the typo is permanent
    and appears in the console and in ``owned_by`` on every ``/v1/models`` card
    it serves.

    Nothing references the name as a key: models point at the row by id, and
    ``usage_records`` stores the provider the *upstream* reported, not this
    name, so renaming leaves historical spend intact and correctly attributed.

    The three-way ``api_key`` convention matters here — omitted keeps the stored
    credential, a value replaces it, an empty string clears it. A two-way
    optional field cannot express "remove the key".
    """
    provider = await _load_provider(session, provider_id, scope)
    fields = payload.model_dump(exclude_unset=True)
    audit_before = provider_view(provider)
    headers_before = headers_snapshot(provider)
    audit_markers: dict[str, str] = {}

    if scope.private:
        # The same refusals as on create, against the row as it will be.
        if "plugin" in fields or "kind" in fields:
            require_plugin(
                fields.get("plugin", provider.plugin),
                fields.get("kind"),
            )
        if fields.get("extra_headers"):
            require_headers(fields["extra_headers"])
        if fields.get("base_url") is not None:
            await check_private_url(providers, fields["base_url"].rstrip("/"))

    if "api_key" in fields:
        secret = payload.api_key.get_secret_value() if payload.api_key is not None else ""
        _store_api_key(provider, secrets, secret)
        audit_markers["api_key"] = "rotated" if secret else "cleared"
    fields.pop("api_key", None)

    # The prefix is not a stored-and-forgotten field: whatever it now is, the
    # provider's models must match it. A prefix that only reached future
    # imports would leave the catalogue half-disambiguated — some rows named
    # `deep`, some `linkup-deep` — and an operator reading that list cannot
    # tell which rule is in force. Setting or changing renames what is here
    # (old prefix off, new prefix on); clearing strips it. A target name that
    # is taken refuses the whole rename, because half a rename is the one
    # outcome worse than the old names: it would be neither the catalogue the
    # operator asked for nor the one they had.
    if "prefix" in fields:
        new_prefix = fields.pop("prefix") or ""
        models = (
            (await session.execute(select(ModelDef).where(ModelDef.provider_id == provider.id)))
            .scalars()
            .all()
        )
        renames: list[tuple[ModelDef, str]] = []
        for model in models:
            stripped = model.name
            if provider.prefix and model.name.startswith(provider.prefix):
                stripped = model.name[len(provider.prefix) :]
            renames.append((model, f"{new_prefix}{stripped}"))
        # Only the names this provider's owner shares a namespace with.
        others = (
            (await session.execute(select(ModelDef).where(scope.model_filter()))).scalars().all()
        )
        taken = {model.name for model in others if model.provider_id != provider.id}
        collisions = sorted({target for _, target in renames if target in taken})
        if collisions:
            raise BadRequestError(
                "Renaming with this prefix would collide with models of other "
                f"providers: {', '.join(collisions)}. Choose a different prefix "
                "or free those names."
            )
        # Longest first. A prefix that grows the names ("deep" ->
        # "linkup-deep") would otherwise collide with the sibling that holds
        # "linkup-deep" until it moves itself — and the shrink direction needs
        # the same order, the long name stepping down before the short one
        # claims its old place. Names are unique, so this ordering is total.
        # Flushed per row, because the unit of work does not preserve list
        # order: a single commit may emit the UPDATEs in any order it likes,
        # and a unique constraint is checked the moment a row is written.
        renames.sort(key=lambda pair: len(pair[0].name), reverse=True)
        for model, target in renames:
            model.name = target
            await session.flush()
        provider.prefix = new_prefix

    if "catalogue_id" in fields:
        entry = _catalogue_entry_or_400(catalogue, fields.pop("catalogue_id"))
        provider.catalogue_id = entry.id if entry is not None else None
    if (base_url := fields.pop("base_url", None)) is not None:
        provider.base_url = base_url.rstrip("/")
    if (kind := fields.pop("kind", None)) is not None:
        provider.kind = ProviderKind(kind)
    if (mode := fields.pop("billing_mode", None)) is not None:
        provider.billing_mode = BillingMode(mode)
    for field, value in fields.items():
        setattr(provider, field, value)

    audit_after = provider_view(provider)
    if headers_snapshot(provider) != headers_before and (
        audit_after["extra_headers"] == audit_before["extra_headers"]
    ):
        # Same header names, different values: say so without saying what.
        audit_markers["extra_headers_values"] = "rotated"
    scope.audit(
        session,
        "provider.update",
        "provider",
        provider.id,
        provider.name,
        before=audit_before,
        after=audit_after,
        markers=audit_markers,
    )
    try:
        await session.commit()
    except IntegrityError as exc:
        # Names are unique, so a rename can collide the same way a create can,
        # and must answer the same way rather than with a 500.
        await session.rollback()
        raise ConflictError(f"A provider named {payload.name!r} already exists.") from exc
    await session.refresh(provider)

    # The cached client was built from the old values. Dropped rather than
    # rebuilt: the next request through this provider builds it, and doing it
    # here would pay the cost on an admin request that may never be followed by
    # any traffic.
    await providers.forget(provider.id)

    counts = await _model_counts(session)
    return _provider_response(
        provider,
        counts.get(provider.id, 0),
        await _unpriced_count(session, provider.id),
        catalogue,
    )


@router.delete("/providers/{provider_id}", response_model=SearchBackendDeleteResponse)
@me_router.delete("/providers/{provider_id}", response_model=SearchBackendDeleteResponse)
async def delete_provider(
    provider_id: uuid.UUID,
    scope: CatalogueScopeDep,
    session: SessionDep,
    providers: ProvidersDep,
) -> Response | SearchBackendDeleteResponse:
    """Remove a provider.

    For an inference provider, refused while any model points at it: the
    database would refuse anyway — the foreign key is ON DELETE RESTRICT — but
    a 409 naming the count is a far better answer than an integrity error, and
    cascading would leave historical spend attributed to a model that can no
    longer be explained.

    For a **search backend** the answer is the opposite, deliberately (ADR
    0071): a backend and its tiers are one concept on the search screen, and a
    half-deleted backend — tiers orphaned, policies pointing at a row that no
    longer resolves — is worse than an atomic delete. So in one transaction the
    tiers die with the backend (prices and access grants among them, exactly as
    ``delete_model`` does it; the usage ledger is conspicuously untouched),
    groups whose unified-search policy named one of those tiers have the policy
    cleared — named in the response, so the console can say so rather than
    letting the administrator discover it as a 404 later — and the provider row
    goes last. Historical spend stays readable the way a model delete leaves
    it: ``usage_records.model_id`` is ON DELETE SET NULL and every row carries
    the denormalised name.
    """
    provider = await _load_provider(session, provider_id, scope)
    audit_before = provider_view(provider)

    if _is_builtin_reader_provider(provider):
        # This deployment's own infrastructure (the local extractor is the one
        # today), not a counterparty an administrator configured — there is
        # nothing to "remove" here that the deployment would not immediately
        # need back. Deactivating takes it out of service exactly as it would
        # any other provider; deleting it would just be re-seeded as absent
        # the next time a fresh install runs the same migration, which is not
        # a real deletion, only a confusing detour through 404s until then.
        raise ConflictError(BUILTIN_READER_KEPT)

    # Before the kind branch: a provider re-kinded to search, or a model
    # repointed onto a search backend, can still carry a rule, and the RESTRICT
    # FK would otherwise surface as a 500.
    await _refuse_while_quota_rules(session, provider_id=provider_id, what="provider")
    if provider.kind != ProviderKind.SEARCH:
        counts = await _model_counts(session)
        if (count := counts.get(provider_id, 0)) > 0:
            raise ConflictError(
                f"{count} model(s) still use this provider. Repoint or remove them, or "
                "deactivate the provider instead."
            )

        await session.execute(delete(Provider).where(Provider.id == provider_id))
        scope.audit(
            session,
            "provider.delete",
            "provider",
            provider_id,
            audit_before["name"],
            before=audit_before,
        )
        await session.commit()
        await providers.forget(provider_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    # On a search backend every model row is a tier — the grant anchor and its
    # depth variants (ADR 0071) — so "the provider's models" and "the tiers"
    # coincide here, which is what lets the delete be total.
    tier_rows = (
        await session.execute(
            select(ModelDef.id, ModelDef.name).where(ModelDef.provider_id == provider_id)
        )
    ).all()
    tier_ids = [row.id for row in tier_rows]
    if tier_ids:
        await _refuse_while_quota_rules(session, model_ids=tier_ids, what="tier")
    # Annotated for mypy: an inline conditional's bare-list branch gives strict
    # mode nothing to infer a row type from.
    pointed: Sequence[Row[tuple[uuid.UUID, str]]] = []
    if tier_ids:
        pointed = (
            await session.execute(
                select(Group.id, Group.name).where(Group.search_model_id.in_(tier_ids))
            )
        ).all()
    cleared = sorted(name for (_group_id, name) in pointed)

    # The cascade, in one transaction: the policy first (it names a tier that is
    # about to stop existing), then the tiers' children, then the tiers, then
    # the backend. Any failure rolls the whole thing back — a deletion that
    # cleared the policy but kept the backend would be its own half-deleted
    # state, the exact shape this route exists to prevent.
    if pointed:
        await session.execute(
            update(Group)
            .where(Group.id.in_([group_id for (group_id, _name) in pointed]))
            .values(search_model_id=None)
        )
    if tier_ids:
        await session.execute(delete(ModelPrice).where(ModelPrice.model_id.in_(tier_ids)))
        await session.execute(
            delete(GroupModelAccess).where(GroupModelAccess.model_id.in_(tier_ids))
        )
        await session.execute(delete(UserModelAccess).where(UserModelAccess.model_id.in_(tier_ids)))
        await session.execute(delete(ModelDef).where(ModelDef.provider_id == provider_id))
    await session.execute(delete(Provider).where(Provider.id == provider_id))
    scope.audit(
        session,
        "provider.delete",
        "provider",
        provider_id,
        audit_before["name"],
        before={**audit_before, "tiers_deleted": len(tier_ids), "cleared_groups": cleared},
    )
    await session.commit()
    await providers.forget(provider_id)

    return SearchBackendDeleteResponse(tiers_deleted=len(tier_ids), cleared_groups=cleared)


@router.post("/providers/{provider_id}/test", response_model=ProviderTestResponse)
@me_router.post("/providers/{provider_id}/test", response_model=ProviderTestResponse)
async def test_provider(
    provider_id: uuid.UUID,
    scope: CatalogueScopeDep,
    session: SessionDep,
    providers: ProvidersDep,
) -> ProviderTestResponse:
    """Ask the provider's own plugin to check the row, and report what it found.

    Run against the row **as stored**, credential included, so it exercises
    exactly what a real request would send. A wrong base URL or a stale key
    should be found when it is entered, not by a user's request failing an hour
    later.

    What "check the row" means is the plugin's to decide (``ProviderPlugin.probe``,
    ``plugins/base.py``): ``GET /models`` for an OpenAI-compatible counterparty,
    but not for one that never serves such a route — the local extractor and a
    search backend both answer that with a 404 that reads as "the provider is
    down" for one working exactly as documented.

    Never raises for a provider-side failure: "it did not work, and here is why"
    is the useful answer, and an exception would make the console show a generic
    error instead of the detail.
    """
    provider = await _load_provider(session, provider_id, scope)

    try:
        # A private provider's host is checked first (and again at connect time
        # by its guarded client), so the answer names the rule.
        await providers.guard(provider)
        upstream, client = providers.build_probe(provider)
    except ProviderConfigurationError as exc:
        return ProviderTestResponse(ok=False, detail=str(exc))

    started = time.monotonic()
    try:
        result = await upstream.probe(client)
    except Exception as exc:
        return ProviderTestResponse(
            ok=False,
            detail=f"could not reach {provider.base_url}: {exc}",
            latency_ms=int((time.monotonic() - started) * 1000),
        )
    finally:
        await client.aclose()

    latency = int((time.monotonic() - started) * 1000)
    return ProviderTestResponse(
        ok=result.ok,
        status_code=result.status_code,
        detail=result.detail,
        model_count=result.model_count,
        sample=list(result.sample),
        latency_ms=latency,
    )


# -- models -----------------------------------------------------------------


@router.get("/models", response_model=ModelAdminPage)
@me_router.get("/models", response_model=ModelAdminPage)
async def list_models(
    scope: CatalogueScopeDep,
    session: SessionDep,
    page: PageDep,
    include_inactive: bool = True,
    q: str = "",
    provider_id: uuid.UUID | None = None,
    kind: ModelKind | None = None,
    status: ModelStatus | None = None,
    local: bool | None = None,
    catalogue: bool = False,
) -> ModelAdminPage:
    """Every model, including inactive ones — an operator needs to see those.

    ``q`` matches the model's own name or the upstream one it maps to. It is a
    substring match, deliberately: an operator looking for a model half-knows
    its name, and a prefix match on a catalogue full of
    ``meta-llama/Llama-3.3-70B-Instruct`` finds nothing.

    ``kind``, ``status`` (``active``, ``needs_price``, ``provider_off``,
    ``inactive``; the rules are `gateway.model_status`) and ``local`` (models
    of a self-hosted provider) narrow the list. ``catalogue=true`` leaves out
    what the Models screen does not show (search tiers, the deployment's own
    internal rows) and orders by provider then name, so a screen that groups by
    provider gets each group contiguous across pages. Status and
    self-hosting are not columns (a price is chosen by date, self-hosting is
    what the provider's plugin says), so these are worked out per row here
    rather than in SQL; a catalogue is hundreds of rows, not millions.

    ``counts`` is, per kind, the number of models and how many of them need a
    price, over everything ``q``, ``provider_id``, ``include_inactive`` and
    ``local`` match — and not ``kind`` or ``status``, so the tabs of a screen
    keep showing every kind's number while one is selected.

    **Aliases are not here** (ADR 0101, decision 8): they have no provider, no
    upstream model and no price, so every column this screen renders would be
    either empty or wrong, and an operator editing "the model" needs the row
    that actually reaches a provider. They have their own tab.
    """
    stmt = (
        select(ModelDef)
        .options(selectinload(ModelDef.prices), selectinload(ModelDef.provider))
        .where(ModelDef.is_alias.is_(False), scope.model_filter())
        .order_by(ModelDef.name)
    )
    if not include_inactive:
        stmt = stmt.where(ModelDef.is_active.is_(True))
    if provider_id is not None:
        stmt = stmt.where(ModelDef.provider_id == provider_id)
    if needle := q.strip():
        stmt = stmt.where(_matches(needle, ModelDef.name, ModelDef.upstream_model))

    rows: list[tuple[ModelDef, ModelStatus, bool]] = []
    for model in (await session.execute(stmt)).scalars().all():
        assert model.provider is not None, "guaranteed by ck_models_alias_or_served"
        hosted = _plugin_is_self_hosted(model.provider.plugin)
        if local is not None and hosted != local:
            continue
        rows.append(
            (
                model,
                model_status(
                    kind=model.kind,
                    price=select_price(list(model.prices)),
                    is_active=model.is_active,
                    provider_is_active=model.provider.is_active,
                    self_hosted=hosted,
                ),
                hosted,
            )
        )

    def shown(model: ModelDef) -> bool:
        assert model.provider is not None
        return model.kind is not ModelKind.SEARCH and model.provider.kind.value != "internal"

    counts: dict[str, ModelKindCount] = {}
    for model, state, _ in rows:
        if not shown(model):
            continue
        entry = counts.setdefault(model.kind.value, ModelKindCount(total=0, needs_price=0))
        entry.total += 1
        entry.needs_price += state == "needs_price"

    chosen = [
        row
        for row in rows
        if (kind is None or row[0].kind is kind)
        and (status is None or row[1] == status)
        and (not catalogue or shown(row[0]))
    ]
    if catalogue:
        chosen.sort(key=lambda row: (row[0].provider.name.lower(), row[0].name))  # type: ignore[union-attr]
    window = chosen[page.offset : page.offset + page.limit]
    ids = [model.id for model, _, _ in window]
    grants = await _grants_by_model(session, ids)
    user_grants = await _user_grants_by_model(session, ids)
    return ModelAdminPage(
        items=[
            _model_response(
                model, sorted(grants.get(model.id, [])), sorted(user_grants.get(model.id, []))
            )
            for model, _, _ in window
        ],
        total=len(chosen),
        limit=page.limit,
        offset=page.offset,
        counts=counts,
    )


@router.post("/models", response_model=ModelAdminResponse, status_code=status.HTTP_201_CREATED)
@me_router.post("/models", response_model=ModelAdminResponse, status_code=status.HTTP_201_CREATED)
async def create_model(
    payload: ModelCreateRequest, scope: CatalogueScopeDep, session: SessionDep
) -> ModelAdminResponse:
    """Add a model to the catalogue.

    It is invisible to callers until a group is granted access or the model is
    marked public (ADR 0045): absence of a ``group_model_access`` row and a
    ``false`` ``is_public`` mean no access, with no other allow-all.
    """
    # Checked before insert so the failure is "no such provider" rather than a
    # foreign-key violation.
    provider = await _load_provider(session, payload.provider_id, scope)
    if scope.private:
        # Before the decision check below: a decision model is not something a
        # member may add, and that is the answer, not "this provider has no
        # decision support".
        require_model_kind(ModelKind(payload.kind))
        if payload.is_public:
            raise BadRequestError(
                "Your own models are private: they cannot be made public.",
                code="byok_not_shareable",
            )
        await enforce_ceiling(session, scope, models=True)
    if payload.kind == ModelKind.DECISION.value:
        _require_decision_provider(provider, payload.name)
    _require_default_effort_declared(payload.default_reasoning_effort, payload.reasoning_efforts)

    model = ModelDef(
        id=uuid.uuid4(),
        owner_kind="user" if scope.owner is not None else None,
        owner_id=scope.owner.id if scope.owner is not None else None,
        name=payload.name,
        upstream_model=payload.upstream_model,
        provider_id=payload.provider_id,
        kind=ModelKind(payload.kind),
        display_name=payload.display_name,
        description=payload.description,
        context_window=payload.context_window,
        max_output_tokens=payload.max_output_tokens,
        max_input_tokens=payload.max_input_tokens,
        default_reasoning_effort=payload.default_reasoning_effort,
        reasoning_efforts=payload.reasoning_efforts,
        input_modalities=list(payload.input_modalities),
        output_modalities=list(payload.output_modalities),
        supported_features=list(payload.supported_features),
        is_active=payload.is_active,
        is_public=payload.is_public,
    )
    session.add(model)
    scope.audit(session, "model.create", "model", model.id, model.name, after=model_view(model))
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError(f"A model named {payload.name!r} already exists.") from exc
    await session.refresh(model, attribute_names=["prices", "provider"])
    return _model_response(model, [])


def _require_default_effort_declared(default: str | None, declared: Sequence[str] | None) -> None:
    """The model's default effort must be one it is declared to accept.

    Otherwise the gateway would itself send every request that names no effort
    a value the upstream rejects, which is the failure the declaration exists
    to prevent. ``off`` and ``none`` are one tier under two names.
    """
    if not default or not declared:
        return
    canon = {"off": "none"}
    if canon.get(default, default) not in {canon.get(item, item) for item in declared}:
        raise BadRequestError(
            f"The default reasoning effort {default!r} is not one of the efforts this "
            f"model accepts ({', '.join(declared)}).",
            code="default_effort_not_declared",
        )


@router.patch("/models/{model_id}", response_model=ModelAdminResponse)
@me_router.patch("/models/{model_id}", response_model=ModelAdminResponse)
async def update_model(
    model_id: uuid.UUID,
    payload: ModelUpdateRequest,
    scope: CatalogueScopeDep,
    session: SessionDep,
) -> ModelAdminResponse:
    """Change a model in place. Deactivate here rather than deleting."""
    model = await _load_model(session, model_id, scope=scope)
    audit_before = model_view(model)
    fields = payload.model_dump(exclude_unset=True)
    provider = model.provider
    if (provider_id := fields.get("provider_id")) is not None:
        # Repointing at another endpoint is allowed and is how a migration off a
        # provider happens; pointing at one that does not exist is not.
        provider = await _load_provider(session, provider_id, scope)
    if scope.private:
        if fields.get("is_public"):
            raise BadRequestError(
                "Your own models are private: they cannot be made public.",
                code="byok_not_shareable",
            )
        if fields.get("kind") is not None:
            require_model_kind(ModelKind(fields["kind"]))
    if (kind := fields.pop("kind", None)) is not None:
        model.kind = ModelKind(kind)
    if model.kind is ModelKind.DECISION and provider is not None and not model.is_alias:
        # Either change can produce the combination: a model made a decision
        # model, or a decision model moved to a provider that cannot serve it.
        _require_decision_provider(provider, model.name)
    _require_default_effort_declared(
        fields.get("default_reasoning_effort", model.default_reasoning_effort),
        fields.get("reasoning_efforts", model.reasoning_efforts),
    )
    for field, value in fields.items():
        setattr(model, field, value)
    scope.audit(
        session,
        "model.update",
        "model",
        model.id,
        model.name,
        before=audit_before,
        after=model_view(model),
    )
    try:
        await session.commit()
    except IntegrityError as exc:
        # The two ways this can fail now that `models` holds aliases as well as
        # served models: a rename onto a name that already exists (a model *or*
        # an alias — one name namespace), and a `provider_id`/`upstream_model`
        # pair that violates `ck_models_alias_or_served`. Handled as create
        # already handles them, because an unhandled `IntegrityError` here is a
        # 500 and a constraint the operator can satisfy is not a crash.
        await session.rollback()
        raise ConflictError(
            "That change would leave the model without a provider and an upstream "
            "model, or would take a name that already exists."
        ) from exc
    await session.refresh(model, attribute_names=["prices", "provider"])
    grants = await _grants_by_model(session, [model.id])
    user_grants = await _user_grants_by_model(session, [model.id])
    return _model_response(
        model, sorted(grants.get(model.id, [])), sorted(user_grants.get(model.id, []))
    )


# -- discovery ---------------------------------------------------------------


async def _refuse_while_quota_rules(
    session: SessionDep,
    *,
    what: str,
    model_id: uuid.UUID | None = None,
    model_ids: Sequence[uuid.UUID] | None = None,
    provider_id: uuid.UUID | None = None,
) -> None:
    """409 naming the quota rules that name this model, these models or this provider.

    ``limit_rules`` references both with ON DELETE RESTRICT; this is the readable
    answer ahead of the database's. It runs for search backends too: the console
    never offers one, but a provider re-kinded to search (or a model repointed
    onto a backend) can still carry a rule, and the total delete must not hit
    the FK.
    """
    if model_ids is not None:
        condition: ColumnElement[bool] = LimitRule.model_id.in_(model_ids)
    elif model_id is not None:
        condition = LimitRule.model_id == model_id
    else:
        condition = LimitRule.provider_id == provider_id
    names = (
        (await session.execute(select(LimitRule.name).where(condition).order_by(LimitRule.name)))
        .scalars()
        .all()
    )
    if names:
        listed = ", ".join(repr(name or "(unnamed)") for name in names)
        raise ConflictError(
            f"Quota rule(s) {listed} limit this {what}. Delete or change them under "
            f"Quotas before deleting the {what}: a cost cap should not vanish quietly."
        )


@router.delete("/models/{model_id}", status_code=status.HTTP_204_NO_CONTENT)
@me_router.delete("/models/{model_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_model(model_id: uuid.UUID, scope: CatalogueScopeDep, session: SessionDep) -> None:
    """Remove a model from the catalogue outright, not merely deactivate it.

    Deactivation is the tool for "out of service"; it still shows the row, which
    is exactly what an operator pruning a long catalogue import wants gone.
    Delete is safe against the ledger by construction, not by caution:
    ``usage_records.model_id`` is ON DELETE SET NULL and every row carries the
    denormalised ``model_name``, so historical spend stays readable and its
    attribution to users and groups is untouched. Prices and access grants die
    with the model — they are meaningless without it.
    """
    model = await _load_model(session, model_id, scope=scope)
    audit_before = model_view(model)
    if _is_builtin_reader_provider(model.provider):
        # The same protection as the provider row itself, and for the same
        # reason: this is the deployment's own infrastructure, and "delete"
        # would only be undone by the next fresh install's seed.
        raise ConflictError(BUILTIN_READER_KEPT)
    # A model a search policy points at cannot go quietly either: the column
    # is ON DELETE SET NULL, which would silently unconfigure those groups'
    # unified search. Name them instead, so the administrator re-points or
    # clears the policies first.
    pointed = (
        await session.execute(select(Group.name).where(Group.search_model_id == model_id))
    ).all()
    if pointed:
        names = ", ".join(sorted(f"{name!r}" for (name,) in pointed))
        raise ConflictError(
            f"Groups {names} search through this backend. Point their search "
            "policies elsewhere, or clear them, before deleting it.",
        )
    # A quota rule that names the model is a cost cap: deleting the model would
    # remove it (or, were the column nulled, widen it to all usage). Name the
    # rules instead, so the administrator deletes or changes them first.
    await _refuse_while_quota_rules(session, model_id=model_id, what="model")
    # Aliases are **not** a reason to refuse: the delete is what an operator
    # wants, and the cascade on `model_route_targets.target_model_id` leaves
    # each alias standing with its grants and no target, which is the
    # "unavailable, target_deleted" state an administrator can then fix or
    # delete. Blocking here would make "this model is no longer served, remove
    # it" un-doable until every alias was retargeted by hand first, which is
    # the wrong order.
    #
    # What the operator sees before clicking is `aliases_pointing_here` on this
    # model's detail response, which the console's confirmation dialog already
    # reads — so the consequence is named without a second endpoint. Logged here
    # as well, because after the cascade the mapping only exists in this line.
    orphaned = await _aliases_pointing_at(session, model_id)
    if orphaned:
        logger.info(
            "deleting model %r leaves %d alias(es) without a target: %s",
            model.name,
            len(orphaned),
            ", ".join(sorted(alias.name for alias in orphaned)),
        )
    # Explicit child deletes rather than ORM cascade: the same outcome either
    # way, but these name what goes, and the usage rows are conspicuously not
    # among them.
    await session.execute(delete(ModelPrice).where(ModelPrice.model_id == model_id))
    await session.execute(delete(GroupModelAccess).where(GroupModelAccess.model_id == model_id))
    await session.execute(delete(UserModelAccess).where(UserModelAccess.model_id == model_id))
    await session.execute(delete(ModelDef).where(ModelDef.id == model_id))
    scope.audit(
        session,
        "model.delete",
        "model",
        model_id,
        audit_before["name"],
        before=audit_before,
    )
    await session.commit()


def _suggested_name(upstream_model: str) -> str:
    """Strip a provider prefix: ``openai/gpt-4o-mini`` -> ``gpt-4o-mini``.

    Only a suggestion; the client-facing name is ours to choose and the import
    request can override it.
    """
    return upstream_model.rsplit("/", 1)[-1] or upstream_model


def _catalogue_parser(provider: Provider) -> Callable[[Any], tuple[list[Any], list[str]]]:
    """The catalogue parser this provider's plugin implies.

    The generic parser reads per-million prices; OpenRouter publishes
    per-token USD strings that the generic keys would silently misread as
    per-million — an error of exactly a million, in the dangerous direction.
    The plugin name is the routing signal because the plugin is where
    counterparty knowledge lives (ADR 0032).
    """
    if provider.plugin == "openrouter":
        return parse_openrouter_catalogue
    return parse_catalogue


async def _catalogue_source(
    session: SessionDep,
    secrets: SecretBox,
    provider_id: uuid.UUID,
    url: str | None,
    scope: CatalogueScope | None = None,
) -> tuple[Provider, str, str | None]:
    """Where to fetch a catalogue from, and with which credential.

    Per provider since ADR 0027: "what does the provider offer" is only a
    meaningful question about a specific one. `url` overrides the endpoint for a
    provider whose catalogue lives somewhere other than `{base_url}/models`.

    Always the provider's own endpoint. The community price file is a *filler*
    for prices the provider leaves out (`fill_missing_prices` below), never a
    source for the model list: the provider is the only authority on what it
    offers, and reading the list from a community file answered that question
    with a third party's opinion (ADR 0053).
    """
    provider = await _load_provider(session, provider_id, scope)
    if url and scope is not None and scope.private:
        # The override exists so an administrator can read a catalogue that
        # lives away from `{base_url}/models`. For a member it would be a URL
        # of their choosing fetched with their provider's key attached: the
        # catalogue is always the provider's own endpoint.
        raise BadRequestError(
            "A catalogue URL cannot be given for your own provider: the provider's own "
            "/models endpoint is used.",
            code="byok_catalogue_url",
        )
    catalogue_url = url or f"{provider.base_url}/models"
    # Always the whole catalogue. Cortecs defaults to `tag=Instruct`, so a plain
    # request is a filtered one and every other category (decision, audio,
    # image, embedding, OCR) looked "no longer offered upstream" while served
    # here. A plugin that names its "everything" spelling gets it; any other
    # provider is fetched plain.
    catalogue_tag_all = getattr(plugin_registry.resolve(provider.plugin), "catalogue_tag_all", None)
    sentinel = catalogue_tag_all() if callable(catalogue_tag_all) else None
    if sentinel:
        joiner = "&" if "?" in catalogue_url else "?"
        catalogue_url = f"{catalogue_url}{joiner}tag={quote(sentinel)}"
    api_key: str | None = None
    if provider.api_key_encrypted:
        try:
            api_key = secrets.decrypt(provider.api_key_encrypted)
        except Exception as exc:
            raise BadRequestError(
                f"provider {provider.name!r}: {exc}", code="provider_key_unreadable"
            ) from exc
    return provider, catalogue_url, api_key


async def _catalogue_http(
    scope: CatalogueScope,
    provider: Provider,
    providers: Any,
    control_http: Any,
    byok_http: Any,
) -> Any:
    """The HTTP client a catalogue fetch uses: the guarded one for a private provider.

    Refuses first (400) when the provider's host is one the guard does not
    allow, so the member is told which rule applied. The guarded client checks
    again at connect time, which is the check that cannot be raced.
    """
    if not scope.private:
        return control_http
    try:
        await providers.guard(provider)
    except ProviderConfigurationError as exc:
        raise BadRequestError(str(exc), code="provider_url_blocked") from exc
    return byok_http


def _fill_from_hints(
    entry: CatalogueEntry,
    published: Sequence[CataloguePrice],
    unpriced: Sequence[str],
    facts: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[CataloguePrice]:
    """Prices from the catalogue entry's hints, for models listed and unpriced.

    ``facts`` (``facts_by_id`` of the listing) gives the filled price the
    model's kind, modalities, features and limits, which a hint does not carry.
    """
    today = utcnow().date()
    out: list[CataloguePrice] = []
    for model_id in unpriced:
        if model_id in ANONYMOUS_UNPARSABLE:
            continue
        hint = entry.price_hint_for(model_id, today)
        if hint is None:
            continue
        known = (facts or {}).get(model_id) or {}
        out.append(
            CataloguePrice(
                model_id=model_id,
                input_per_mtok=hint.input_per_mtok or Decimal(0),
                output_per_mtok=hint.output_per_mtok or Decimal(0),
                currency=hint.currency,
                cache_read_per_mtok=hint.cache_read_per_mtok,
                cache_write_per_mtok=hint.cache_write_per_mtok,
                per_page=hint.per_page,
                per_minute=hint.per_minute,
                per_image=hint.per_image,
                **known,
            )
        )
    return out


def _free_prices(
    unpriced: Sequence[str],
    facts: Mapping[str, Mapping[str, Any]],
    currency: str,
) -> list[CataloguePrice]:
    """Zero rates for every model a self-hosted server lists.

    The hardware is the administrator's own, so there is nothing to charge; the
    ledger still counts tokens. Every unit is an explicit 0, not a blank: a known
    zero from a server the administrator runs is a real price (ADR 0008 amendment).
    Recorded as `self_hosted_default` so the console and ledger say "free
    (self-hosted)".
    """
    return [
        CataloguePrice(
            **{
                "model_id": model_id,
                "input_per_mtok": Decimal(0),
                "output_per_mtok": Decimal(0),
                "cache_read_per_mtok": Decimal(0),
                "cache_write_per_mtok": Decimal(0),
                "per_page": Decimal(0),
                "per_minute": Decimal(0),
                "per_image": Decimal(0),
                "per_extra_megapixel": Decimal(0),
                "currency": currency,
                **(facts.get(model_id) or {}),
            }
        )
        for model_id in unpriced
        if model_id not in ANONYMOUS_UNPARSABLE
    ]


async def _probe_listing(
    http: Any,
    provider: Provider,
    api_key: str | None,
    model_ids: Sequence[str],
    models_payload: Any = None,
) -> ServerProbe | None:
    """The server probe for a self-hosted provider, or ``None`` for any other.

    Best effort by design: a probe that fails must never fail the listing, the
    import or the refresh it rides on, so any error is logged and absorbed.
    """
    plugin = plugin_registry.resolve(provider.plugin)
    flavour = getattr(plugin, "flavour", "")
    if not getattr(plugin, "self_hosted", False) or not flavour or not model_ids:
        return None
    try:
        return await probe_server(
            http,
            base_url=provider.base_url,
            api_key=api_key,
            flavour=flavour,
            model_ids=model_ids,
            models_payload=models_payload,
        )
    except Exception:
        logger.warning("server probe of provider %s failed", provider.name, exc_info=True)
        return None


async def _catalogue_with_prices(
    # `Any`, as `ControlHttpDep` itself is: the control-plane client is passed
    # through rather than constructed here.
    http: Any,
    provider: Provider,
    catalogue_url: str,
    api_key: str | None,
    *,
    fill_missing: bool,
    entry: CatalogueEntry | None = None,
    currency: str = "EUR",
) -> tuple[
    dict[str, CataloguePrice],
    list[str],
    dict[str, str],
    dict[str, ModelKind],
    dict[str, tuple[int | None, int | None]],
]:
    """The provider's catalogue, optionally with community prices in the gaps.

    Returns ``(prices by upstream id, unpriced ids, {id filled: "hint" or
    "community"}, kinds, limits)``. A catalogue price hint is tried before the
    community file, and only when ``fill_missing`` is set.

    Both fetches are the operator's explicit request, so a failure of either is
    reported rather than absorbed: ticking the fill and silently getting the
    unpriced rows back would look identical to a provider that publishes
    prices for nothing, and the operator would draw the wrong conclusion about
    their provider. Failing says which source could not be read.
    """
    # A plugin that *is* the thing being served knows what it offers, and
    # asking the network would mean asking a service with no such endpoint.
    # Pressing Discover on the local extractor used to answer "could not fetch
    # http://extractor:8080/models: 404" — an error naming a URL the operator
    # never typed, for a provider that cannot fail in that way.
    plugin = plugin_registry.resolve(provider.plugin)
    payload = plugin.builtin_catalogue()
    if payload is None:
        # A plugin whose counterparty lists models its own way (Anthropic:
        # x-api-key, paginated) fetches for itself; every other uses the
        # generic bearer fetch.
        fetcher = getattr(plugin, "fetch_catalogue", None)
        try:
            payload = (
                await fetcher(http, catalogue_url, api_key)
                if callable(fetcher)
                else await fetch_catalogue(http, catalogue_url, api_key)
            )
        except CatalogueUnavailable as exc:
            raise UpstreamUnavailableError(f"Could not read the provider catalogue: {exc}") from exc

    published, unpriced = _catalogue_parser(provider)(payload)

    filled: dict[str, str] = {}
    if getattr(plugin, "self_hosted", False) and unpriced:
        # A server the administrator runs has no price list and nothing to charge:
        # its models import at zero rather than being refused as unpriced.
        free = _free_prices(unpriced, facts_by_id(payload), currency)
        published = [*published, *free]
        filled.update({price.model_id: PriceSource.SELF_HOSTED_DEFAULT.value for price in free})
        unpriced = [u for u in unpriced if u not in filled]
    # A counterparty with no price API (Anthropic) has its dated hints applied
    # without the operator asking; the community file still needs the tick.
    hints_wanted = fill_missing or bool(getattr(plugin, "price_hints_always", False))
    if hints_wanted and entry is not None and unpriced:
        # The catalogue's dated hints come before the community file: they are
        # the operator's (or the release's) own statement about this provider,
        # and only for a model the provider listed and left unpriced, exactly
        # like the community fill. They count as filled, so the console and the
        # price row say the figure did not come from the provider.
        hinted = _fill_from_hints(entry, published, unpriced, facts_by_id(payload))
        published = [*published, *hinted]
        filled.update({h.model_id: "hint" for h in hinted})
        unpriced = [u for u in unpriced if u not in filled]
    if fill_missing and unpriced:
        try:
            community_payload = await fetch_catalogue(http, LITELLM_CATALOGUE_URL, None)
        except CatalogueUnavailable as exc:
            raise UpstreamUnavailableError(
                f"Could not read the community price catalogue: {exc}"
            ) from exc
        # The provider row's plugin is the LiteLLM tag, so an Anthropic provider
        # is filled from Anthropic's rows and not from all 3,500.
        community, _ = parse_litellm_catalogue(
            community_payload, providers=[provider.plugin] if provider.plugin else None
        )
        prices, unpriced, from_community = fill_prices_from_community(
            published, unpriced, community
        )
        filled.update(dict.fromkeys(from_community, "community"))
    else:
        prices = list(published)

    return (
        {price.model_id: price for price in prices},
        unpriced,
        filled,
        kinds_by_id(payload),
        limits_by_id(payload),
    )


@router.get("/models/discover", response_model=CatalogueDiscoveryResponse)
@me_router.get("/models/discover", response_model=CatalogueDiscoveryResponse)
async def discover_models(
    scope: CatalogueScopeDep,
    session: SessionDep,
    settings: SettingsDep,
    secrets: SecretsDep,
    control_http: ControlHttpDep,
    byok_http: ByokHttpDep,
    providers: ProvidersDep,
    catalogue: CatalogueDep,
    provider_id: uuid.UUID,
    url: str | None = None,
    fill_missing_prices: bool = False,
) -> CatalogueDiscoveryResponse:
    """Compare the provider's catalogue with ours.

    Nothing is created. The catalogue stays an allowlist an administrator curates
    — auto-adopting whatever a provider publishes would let their release notes
    silently change what users can spend money on. What this removes is the
    tedium of finding out *what* is on offer.

    Reports drift in both directions. Models we serve that the provider no longer
    offers are the more dangerous half: they keep appearing in ``/v1/models`` and
    fail only when someone calls them.

    ``fill_missing_prices`` consults the community file for models the provider
    listed and left unpriced (ADR 0053). Every row says which of the two
    supplied its figures, because an operator adopting them is entitled to know
    that before clicking Import, not afterwards.
    """
    provider, catalogue_url, api_key = await _catalogue_source(
        session, secrets, provider_id, url, scope
    )
    # A private provider's catalogue is read through the guarded client, after
    # the network guard has judged its host: the URL is the member's.
    http = await _catalogue_http(scope, provider, providers, control_http, byok_http)
    if _offers_search_models(provider):
        return await _discover_search_models(session, http, provider, api_key)
    by_upstream, unpriced, filled, kinds, limits = await _catalogue_with_prices(
        http,
        provider,
        catalogue_url,
        api_key,
        fill_missing=fill_missing_prices,
        entry=catalogue.get(provider.catalogue_id)
        or (
            catalogue.get(provider.plugin)
            if getattr(plugin_registry.resolve(provider.plugin), "price_hints_always", False)
            else None
        ),
        currency=settings.billing_currency.upper(),
    )

    # Only this provider's models. A model served by another provider is not
    # "missing upstream" here — it was never expected to be.
    ours = (
        (
            await session.execute(
                select(ModelDef).where(ModelDef.provider_id == provider.id).order_by(ModelDef.name)
            )
        )
        .scalars()
        .all()
    )
    our_upstream_ids = {model.upstream_model for model in ours}

    available: list[DiscoveredModel] = []
    for upstream_id, price in sorted(by_upstream.items()):
        if upstream_id in our_upstream_ids:
            continue
        # ADR 0054 removed the currency block: a USD-priced model imports with
        # its USD prices and converts at admission.
        available.append(
            DiscoveredModel(
                upstream_model=upstream_id,
                suggested_name=f"{provider.prefix}{_suggested_name(upstream_id)}",
                input_per_mtok=price.input_per_mtok,
                output_per_mtok=price.output_per_mtok,
                per_page=price.per_page,
                per_minute=price.per_minute,
                per_image=price.per_image,
                per_extra_megapixel=price.per_extra_megapixel,
                cache_read_per_mtok=price.cache_read_per_mtok,
                cache_write_per_mtok=price.cache_write_per_mtok,
                currency=price.currency,
                context_window=price.context_window or limits.get(upstream_id, (None, None))[0],
                max_output_tokens=(
                    price.max_output_tokens or limits.get(upstream_id, (None, None))[1]
                ),
                # Deliberately not carried from the price candidate: the input
                # cap is the operator's claim about the upstream, and no
                # catalogue reports one — a discovered model is always imported
                # with this null, whatever the community file says.
                max_input_tokens=None,
                kind=price.kind.value,
                input_modalities=list(price.input_modalities),
                output_modalities=list(price.output_modalities),
                supported_features=default_features(
                    price.input_modalities, price.supported_features
                ),
                blocked_reason=None,
                price_source=filled.get(upstream_id, "provider"),
            )
        )

    # A self-hosted server is asked what it can do before the administrator
    # adopts its models: the proposals fill only what the listing left empty.
    probe = await _probe_listing(
        http,
        provider,
        api_key,
        [m.upstream_model for m in available if m.kind == ModelKind.CHAT.value],
    )
    if probe is not None:
        available = [
            _with_probe(model, probe.models.get(model.upstream_model)) for model in available
        ]

    # Listed by the provider, priced by nobody. Shown rather than hidden: with
    # the fill off, these *are* the answer to "what does this provider offer",
    # and hiding them is what made an unticked discovery against OpenAI look
    # like an endpoint with no models at all. A search tier is importable all
    # the same — its meter is a request count (`LimitMetric.OWN_SEARCH_REQUESTS`),
    # not a token count, so there is nothing to price and nothing to give away:
    # what it costs is bounded by request ceilings, not by a rate. Every other
    # unpriced kind still says so and stays refused — an unpriced chat model
    # serves happily and records a cost of zero, which is a quiet way to give
    # away money.
    for upstream_id in sorted(set(unpriced) - ANONYMOUS_UNPARSABLE):
        if upstream_id in our_upstream_ids or upstream_id in by_upstream:
            continue
        kind = kinds.get(upstream_id, ModelKind.CHAT)
        available.append(
            DiscoveredModel(
                upstream_model=upstream_id,
                suggested_name=f"{provider.prefix}{_suggested_name(upstream_id)}",
                input_per_mtok=None,
                output_per_mtok=None,
                currency=None,
                context_window=limits.get(upstream_id, (None, None))[0],
                max_output_tokens=limits.get(upstream_id, (None, None))[1],
                # What the catalogue says it is, even with no price to read:
                # an unpriced OCR model showed as `chat` because a row built
                # from an id alone has no kind and the default is chat.
                kind=kind.value,
                input_modalities=["text"] if kind == ModelKind.SEARCH else [],
                output_modalities=["text"] if kind == ModelKind.SEARCH else [],
                blocked_reason=None
                if kind == ModelKind.SEARCH
                # The console offers a price field on the row itself, so the
                # reason must not send anyone round to the fill checkbox or
                # the add-model form as if they were the only ways in — the
                # figure the provider withholds can be typed here.
                else (
                    "the provider publishes no price: enter one to import it"
                    if not fill_missing_prices
                    else (
                        "neither the provider nor the community file publishes a "
                        "price: enter one to import it"
                    )
                ),
                price_source=None,
            )
        )

    # Offered upstream means listed, priced or not: a model the provider still
    # serves but has stopped pricing is not "no longer offered", and calling it
    # that would send someone hunting for a withdrawal that never happened.
    #
    # The fetch above is already the whole catalogue (`_catalogue_source`), so
    # "offered" is exactly what it listed.
    plugin = plugin_registry.resolve(provider.plugin)
    offered = set(by_upstream) | (set(unpriced) - ANONYMOUS_UNPARSABLE)

    catalogued: list[CatalogueDriftRow] = []
    missing: list[CatalogueDriftRow] = []
    for model in ours:
        row = CatalogueDriftRow(
            id=model.id,
            name=model.name,
            upstream_model=model.upstream_model,
            is_active=model.is_active,
        )
        if model.upstream_model in offered:
            catalogued.append(row)
        else:
            missing.append(row)

    return CatalogueDiscoveryResponse(
        # What was actually read. For a provider whose plugin answers from
        # itself, naming an endpoint nothing fetched is a small lie in a field
        # whose whole job is saying where the answer came from.
        provider_url=(
            catalogue_url if plugin.builtin_catalogue() is None else f"built in ({provider.plugin})"
        ),
        provider_model_count=len(offered),
        available=available,
        server=probe.server if probe is not None else None,
        warnings=list(probe.warnings) if probe is not None else [],
        catalogued=catalogued,
        missing_upstream=missing,
        # Only the entries with no id at all remain genuinely unparsable; the
        # rest are now reported as rows an operator can see and act on.
        unparsable=[entry for entry in unpriced if entry in ANONYMOUS_UNPARSABLE],
    )


def _offers_search_models(provider: Provider) -> bool:
    """Whether this is a search backend whose models are engines to import
    (Eden AI): its plugin lists them (``parse_search_models``)."""
    if provider.kind != ProviderKind.SEARCH:
        return False
    return callable(getattr(plugin_registry.resolve(provider.plugin), "parse_search_models", None))


def _search_model_name(provider: Provider, upstream_model: str) -> str:
    """The name an imported search model gets: the provider's prefix when it
    has one, else the provider's own name, since a bare ``tavily`` would not say
    whose engine it is and the provider's name already is the backend's handle."""
    return f"{provider.prefix or f'{provider.name}-'}{upstream_model}"


async def _search_offers(
    http: Any, provider: Provider, api_key: str | None
) -> tuple[list[SearchModelOffer], str, list[str]]:
    """The search models the provider offers, where they were read from, and
    what to tell the administrator about it.

    The vendor's own list first. If it cannot be read, the plugin's dated
    price hints stand in and the answer says so: the engines are still
    offered, with the figure the vendor last published, rather than none.
    """
    plugin: Any = plugin_registry.resolve(provider.plugin)
    url = f"{provider.base_url}{plugin.search_models_path}"
    try:
        offers: list[SearchModelOffer] = plugin.parse_search_models(
            await fetch_catalogue(http, url, api_key)
        )
    except CatalogueUnavailable as exc:
        return (
            plugin.search_model_hints(),
            url,
            [
                f"Could not read the provider's search model list ({exc}); "
                "the prices are dated hints."
            ],
        )
    if not offers:
        return (
            plugin.search_model_hints(),
            url,
            ["The provider's search model list named no known engine; the prices are dated hints."],
        )
    return offers, url, []


async def _discover_search_models(
    session: AsyncSession,
    http: Any,
    provider: Provider,
    api_key: str | None,
) -> CatalogueDiscoveryResponse:
    """A search backend's models (Eden AI's engines) against ours.

    Each is a candidate with its per-request price, so the administrator sees
    what enabling it will cost before granting it. A model row whose upstream
    id is not an engine (the single anchor every Eden search provider had)
    counts as the default engine, so it is not offered a second time.
    """
    plugin: Any = plugin_registry.resolve(provider.plugin)
    offers, url, warnings = await _search_offers(http, provider, api_key)
    ours = (
        (await session.execute(select(ModelDef).where(ModelDef.provider_id == provider.id)))
        .scalars()
        .all()
    )
    have = {plugin.engine_of(model.upstream_model) for model in ours}
    available = [
        DiscoveredModel(
            upstream_model=offer.upstream_model,
            suggested_name=_search_model_name(provider, offer.upstream_model),
            input_per_mtok=None,
            output_per_mtok=None,
            per_search=offer.per_request,
            currency=offer.currency if offer.per_request is not None else None,
            context_window=None,
            kind=ModelKind.SEARCH.value,
            input_modalities=["text"],
            output_modalities=["text"],
            blocked_reason=None,
            price_source=offer.source if offer.per_request is not None else None,
        )
        for offer in offers
        if offer.upstream_model not in have
    ]
    offered = {offer.upstream_model for offer in offers}
    return CatalogueDiscoveryResponse(
        provider_url=url,
        provider_model_count=len(offers),
        available=available,
        warnings=warnings,
        catalogued=[
            CatalogueDriftRow(
                id=model.id,
                name=model.name,
                upstream_model=model.upstream_model,
                is_active=model.is_active,
            )
            for model in ours
            if plugin.engine_of(model.upstream_model) in offered
        ],
        missing_upstream=[],
        unparsable=[],
    )


async def _import_search_models(
    session: AsyncSession,
    scope: CatalogueScope,
    http: Any,
    provider: Provider,
    api_key: str | None,
    payload: ModelImportRequest,
) -> ModelImportResponse:
    """Adopt a search backend's models (Eden AI engines) with their prices.

    Each becomes a search model the administrator grants like any other, and
    its per-request price is recorded as the backend's price for the tier named
    after the engine (append-only, effective now) unless a price for that tier
    is already in force: an administrator's own figure is never overwritten.
    Access is not granted.
    """
    plugin: Any = plugin_registry.resolve(provider.plugin)
    offers, _url, _warnings = await _search_offers(http, provider, api_key)
    by_engine = {offer.upstream_model: offer for offer in offers}
    existing = (await session.execute(select(ModelDef).where(scope.model_filter()))).scalars().all()
    taken_names = {model.name for model in existing}
    have = {
        plugin.engine_of(model.upstream_model)
        for model in existing
        if model.provider_id == provider.id
    }
    priced_tiers = {
        row.tier
        for row in await load_search_prices(session, plugin.name)
        if row.tier and row.effective_from <= utcnow()
    }
    results: list[ModelImportResult] = []
    for item in payload.models:
        name = item.name or _search_model_name(provider, item.upstream_model)
        offer = by_engine.get(item.upstream_model)

        def refused(
            reason: str, upstream: str = item.upstream_model, label: str = name
        ) -> ModelImportResult:
            return ModelImportResult(
                upstream_model=upstream, name=label, imported=False, priced=False, reason=reason
            )

        if offer is None:
            results.append(refused("not offered by the provider"))
            continue
        if offer.upstream_model in have:
            results.append(refused("already in the catalogue"))
            continue
        if name in taken_names:
            results.append(refused(f"the name {name!r} is already taken; choose another"))
            continue
        model = ModelDef(
            name=name,
            upstream_model=offer.upstream_model,
            provider_id=provider.id,
            kind=ModelKind.SEARCH,
            input_modalities=["text"],
            output_modalities=["text"],
            supported_features=[],
        )
        model.id = uuid.uuid4()
        session.add(model)
        await session.flush()
        scope.audit(session, "model.create", "model", model.id, model.name, after=model_view(model))
        recorded = False
        if offer.per_request is not None and offer.upstream_model not in priced_tiers:
            price = SearchPrice(
                id=uuid.uuid4(),
                backend=plugin.name,
                tier=offer.upstream_model,
                per_request=offer.per_request,
                currency=offer.currency,
                effective_from=utcnow(),
                source=PriceSource.HINT if offer.source == "hint" else PriceSource.CATALOGUE,
            )
            session.add(price)
            scope.audit(
                session,
                "search_price.create",
                "search_price",
                price.id,
                f"{plugin.name}/{price.tier}",
                after=search_price_view(price),
            )
            priced_tiers.add(offer.upstream_model)
            recorded = True
        taken_names.add(name)
        have.add(offer.upstream_model)
        results.append(
            ModelImportResult(
                upstream_model=offer.upstream_model,
                name=name,
                imported=True,
                # Priced when a per-request price now stands for the engine,
                # whether this import wrote it or an earlier one did.
                priced=recorded or offer.upstream_model in priced_tiers,
                reason=None
                if recorded or offer.per_request is None
                else "a price for this engine was already set and was kept",
                price_source=offer.source if recorded else None,
            )
        )
    await session.commit()
    return ModelImportResponse(results=results)


def _with_probe(model: DiscoveredModel, found: ModelProbe | None) -> DiscoveredModel:
    """A discovered model with the probe's proposals filled into what it left empty."""
    if found is None:
        return model
    return model.model_copy(
        update={
            "context_window": model.context_window or found.context_window,
            "supported_features": sorted({*model.supported_features, *found.supported_features}),
            "input_modalities": model.input_modalities or list(found.input_modalities),
            "warnings": list(found.warnings),
        }
    )


@router.post("/models/{model_id}/probe", response_model=ModelProbeResponse)
@me_router.post("/models/{model_id}/probe", response_model=ModelProbeResponse)
async def probe_model(
    model_id: uuid.UUID,
    scope: CatalogueScopeDep,
    session: SessionDep,
    secrets: SecretsDep,
    control_http: ControlHttpDep,
    byok_http: ByokHttpDep,
    providers: ProvidersDep,
) -> ModelProbeResponse:
    """Ask a self-hosted server what one of its models can do, and propose it.

    The refresh half of the probe (discovery and import are the other two). It
    **writes nothing**: the response says what the server reported and proposes
    values only where the model has none of its own, so the console can offer
    them and the administrator confirms with an ordinary model update. A value
    already set is never proposed over, which is the whole of "never overwrites
    what an administrator set". The request goes to the administrator's own
    server through the control-plane client, never through the metered path, so
    it records no usage and bills nobody.
    """
    model = await _load_model(session, model_id, scope=scope)
    upstream_model = model.upstream_model
    if model.is_alias or model.provider is None or upstream_model is None:
        raise BadRequestError("An alias is not served by a server of its own.")
    if model.kind is not ModelKind.CHAT:
        raise BadRequestError("Only chat models can be probed.")
    plugin = plugin_registry.resolve(model.provider.plugin)
    if not getattr(plugin, "self_hosted", False):
        raise BadRequestError(
            "Only a self-hosted server (vLLM, SGLang, llama.cpp) can be probed.",
            code="not_self_hosted",
        )
    # Not the catalogue URL override: `/models` of the provider's own endpoint.
    provider, catalogue_url, api_key = await _catalogue_source(
        session, secrets, model.provider.id, None, scope
    )
    http = await _catalogue_http(scope, provider, providers, control_http, byok_http)
    try:
        listing = await fetch_catalogue(http, catalogue_url, api_key)
    except CatalogueUnavailable as exc:
        raise UpstreamUnavailableError(f"Could not read the server's model list: {exc}") from exc
    probe = await _probe_listing(http, provider, api_key, [upstream_model], models_payload=listing)
    if probe is None or upstream_model not in probe.models:
        raise UpstreamUnavailableError("The server could not be probed.")
    found = probe.models[upstream_model]
    have = set(model.supported_features or [])
    return ModelProbeResponse(
        server=probe.server,
        warnings=[*probe.warnings, *found.warnings],
        tools=found.tools,
        reasoning=found.reasoning,
        reported_context_window=found.context_window,
        proposal=ModelProbeProposal(
            context_window=found.context_window if model.context_window is None else None,
            add_features=sorted(set(found.supported_features) - have),
            input_modalities=[] if model.input_modalities else list(found.input_modalities),
        ),
    )


async def _price_currency(currency: str | None, settings: Settings, fx: FXService | None) -> str:
    """The currency a price row is recorded in: the payload's, or the billing
    currency when the payload names none.

    Shared by the model page's price form and by a hand-typed price at import,
    so there is one rule and one refusal. A price in another currency is kept
    as typed and converted at the decision and aggregation points with the
    day's ECB rate (ADR 0054), the same as every catalogue price in USD. What
    is refused is a currency no rate exists for: stored anyway, the model
    would be refused at admission for every request with no hint why.
    """
    resolved = (currency or settings.billing_currency).upper()
    billing = settings.billing_currency.upper()
    if resolved == billing:
        return resolved
    quote = await fx.rate(resolved, billing) if fx is not None else None
    if quote is None:
        raise BadRequestError(
            f"No exchange rate from {resolved} to {billing} is available, so this "
            f"price could not be converted when billing. Use a currency the ECB "
            f"publishes reference rates for, or enter the price in {billing}.",
            code="price_currency_unconvertible",
        )
    return resolved


#: Which rates each kind is *metered on*, and therefore which a hand-typed
#: price must carry to serve it. A rate of zero is allowed — the price form
#: accepts a deliberate "free" — what is refused is an absent one, because an
#: absent rate is stored as zero and a chat model whose output rate is zero
#: gives away every completion. That is the same quiet leak the import refusal
#: for an unpriced model exists to prevent.
_KIND_RATES: dict[ModelKind, tuple[str, ...]] = {
    ModelKind.CHAT: ("input_per_mtok", "output_per_mtok"),
    ModelKind.EMBEDDING: ("input_per_mtok",),
    # An image model is priced per picture (Cortecs) or per token (OpenAI's
    # newer ones); the check below accepts either, see `per_image`.
    ModelKind.IMAGE: ("input_per_mtok",),
    ModelKind.OCR: ("per_page",),
    ModelKind.TRANSCRIPTION: ("per_minute",),
    # Metered on input tokens, and a provider may quote an output rate (zero
    # on every decision model seen), so both are required: a rate of zero is
    # accepted, an absent one is not (ADR 0100).
    ModelKind.DECISION: ("input_per_mtok", "output_per_mtok"),
    # Input tokens only: a reranker emits scores, not text.
    ModelKind.RERANK: ("input_per_mtok",),
}

_RATE_PHRASES: dict[str, str] = {
    "input_per_mtok": "an input rate per million tokens",
    "output_per_mtok": "an output rate per million tokens",
    "per_page": "a rate per page",
    "per_minute": "a rate per minute of audio",
}


async def _manual_catalogue_price(
    manual: ManualImportPrice, kind: ModelKind, settings: Settings, fx: FXService | None
) -> tuple[CataloguePrice | None, str | None]:
    """A hand-typed price as a catalogue-shaped one, or the reason it cannot be.

    Returns ``(price, None)`` when the price can serve the kind, and
    ``(None, reason)`` when it cannot — the reason goes back to the operator
    per item, so one bad price never loses the rest of the batch the way a 400
    for the whole request would.

    Search tiers take no price at any door: their meter is a request count
    (``LimitMetric.OWN_SEARCH_REQUESTS``), no rate multiplies it, and a token
    price written onto one would sit unread forever.
    """
    if kind is ModelKind.SEARCH:
        return None, "a search tier is metered per request and takes no token price"
    try:
        currency = await _price_currency(manual.currency, settings, fx)
    except BadRequestError as exc:
        return None, exc.message
    # A kind this gateway does not know yet is treated as chat-shaped — the
    # same safe default the catalogue parser gives an entry that says nothing.
    missing = [
        name
        for name in _KIND_RATES.get(kind, ("input_per_mtok", "output_per_mtok"))
        if getattr(manual, name) is None
    ]
    if kind is ModelKind.IMAGE and manual.per_image is not None:
        missing = []
    if missing:
        phrases = " and ".join(_RATE_PHRASES[name] for name in missing)
        return None, (
            f"a {kind.value} model needs {phrases}: the price entered by hand is missing them"
        )
    # The rates the kind does not meter are stored as zeros, as the catalogue
    # path stores them for an OCR model — an absent rate and a zero one must
    # not come out of the same import looking different in the price history.
    return (
        CataloguePrice(
            model_id="",
            input_per_mtok=manual.input_per_mtok or Decimal(0),
            output_per_mtok=manual.output_per_mtok or Decimal(0),
            currency=currency,
            cache_read_per_mtok=manual.cache_read_per_mtok,
            cache_write_per_mtok=manual.cache_write_per_mtok,
            per_page=manual.per_page,
            per_minute=manual.per_minute,
            per_image=manual.per_image,
            per_extra_megapixel=manual.per_extra_megapixel,
            kind=kind,
        ),
        None,
    )


@router.post(
    "/models/import",
    response_model=ModelImportResponse,
    status_code=status.HTTP_201_CREATED,
)
@me_router.post(
    "/models/import",
    response_model=ModelImportResponse,
    status_code=status.HTTP_201_CREATED,
)
async def import_models(
    request: Request,
    payload: ModelImportRequest,
    scope: CatalogueScopeDep,
    session: SessionDep,
    settings: SettingsDep,
    secrets: SecretsDep,
    control_http: ControlHttpDep,
    byok_http: ByokHttpDep,
    providers: ProvidersDep,
    catalogue: CatalogueDep,
    provider_id: uuid.UUID,
    url: str | None = None,
    fill_missing_prices: bool = False,
) -> ModelImportResponse:
    """Adopt selected upstream models, with their published prices.

    Explicitly enumerated, never "import everything": the allowlist decision stays
    with a person, and this only removes the retyping.

    **Access is not granted.** A newly imported model is invisible until a group is
    granted it, because absence of a ``group_model_access`` row means no access and
    that invariant is worth more than one saved click.

    A model priced in another currency is **skipped entirely** rather than created
    without a price. An unpriced model serves happily and records a cost of zero,
    which is a quiet way to give away money — with one exception the meter, not
    the catalogue, decides: a **search tier** imports without a price, because
    its meter counts requests and no rate multiplies it. What bounds it is the
    request ceiling, granted per group like any other access.

    A model the provider listed **unpriced** can still be imported when the
    request carries a price for it (`manual_price`): the operator supplies the
    figure the catalogue withholds, validated against the kind the same way the
    model page's price form is, and recorded in the same append-only history
    with the source that says a person typed it. The catalogue's own figure —
    the provider's, or a community fill — always outranks a hand-typed one, and
    the result says so when a manual price is set aside, because a price that
    silently differed from the one reviewed is the failure this screen exists to
    prevent.

    ``fill_missing_prices`` must match what the operator was shown: the price
    written here is stamped with who supplied it (`catalogue` or `community`),
    so the append-only history answers "where did this figure come from"
    without needing to remember which checkbox was ticked (ADR 0053).
    """
    provider, catalogue_url, api_key = await _catalogue_source(
        session, secrets, provider_id, url, scope
    )
    http = await _catalogue_http(scope, provider, providers, control_http, byok_http)
    if _offers_search_models(provider):
        return await _import_search_models(session, scope, http, provider, api_key, payload)
    by_upstream, unpriced, filled, kinds, limits = await _catalogue_with_prices(
        http,
        provider,
        catalogue_url,
        api_key,
        fill_missing=fill_missing_prices,
        entry=catalogue.get(provider.catalogue_id)
        or (
            catalogue.get(provider.plugin)
            if getattr(plugin_registry.resolve(provider.plugin), "price_hints_always", False)
            else None
        ),
        currency=settings.billing_currency.upper(),
    )
    # The ids a manual price may name: what the provider listed and nobody
    # priced, minus the anonymous placeholders discovery never lists. The same
    # terms on both sides of the dialog, so an id nobody was shown cannot be
    # imported by naming it.
    listed_unpriced = set(unpriced) - ANONYMOUS_UNPARSABLE

    # Only the rows in this scope: a deployment import is judged against the
    # deployment's names, a member's against their own. A private name can
    # never clash with a deployment one because it is addressed `my/<name>`.
    existing = (await session.execute(select(ModelDef).where(scope.model_filter()))).scalars().all()
    own_count = len(existing) if scope.private else 0
    # Names clash with aliases too — one name namespace across both (ADR 0101),
    # so importing a model over a live alias would break every caller using it.
    taken_names = {model.name for model in existing}
    # Upstream ids do not: an alias has none, and collecting the nulls here
    # would put a `None` key in a set that is tested against strings. Filtered
    # rather than filtered-by-handling-None, so the set means one thing.
    taken_upstream = {
        (model.provider_id, model.upstream_model) for model in existing if not model.is_alias
    }

    # A self-hosted server is probed for the models being imported, so a model
    # arrives with the context window and tool support the server reported. Only
    # chat models: the probe is a chat request.
    probe = await _probe_listing(
        http,
        provider,
        api_key,
        [
            item.upstream_model
            for item in payload.models
            if kinds.get(item.upstream_model, ModelKind.CHAT) is ModelKind.CHAT
            and (provider.id, item.upstream_model) not in taken_upstream
        ],
    )

    results: list[ModelImportResult] = []
    for item in payload.models:
        # The provider's prefix is what makes "deep" from two vendors two
        # models; the import is where it earns its keep.
        suggested = f"{provider.prefix}{_suggested_name(item.upstream_model)}"
        name = item.name or suggested

        # Duplicate checks run before any insert — an import that reached the
        # database's constraint instead of these reports was a 500 where the
        # response owed the operator a per-item reason. The upstream check
        # comes first (it names the resource rather than a clashing label),
        # and it is per provider: a model is identified upstream by
        # (provider, upstream id), and two providers may serve one id. The name
        # check is universal and last.
        price = by_upstream.get(item.upstream_model)
        if (provider.id, item.upstream_model) in taken_upstream:
            results.append(
                ModelImportResult(
                    upstream_model=item.upstream_model,
                    name=name,
                    imported=False,
                    priced=False,
                    reason="already in the catalogue",
                )
            )
            continue
        if name in taken_names:
            results.append(
                ModelImportResult(
                    upstream_model=item.upstream_model,
                    name=name,
                    imported=False,
                    priced=False,
                    reason=f"the name {name!r} is already taken; choose another",
                )
            )
            continue

        fill_source = filled.get(item.upstream_model)
        from_community = fill_source is not None

        # The catalogue's own figure outranks one typed from memory. Silently
        # would be the worst of both: the operator typed a number, reviewed it,
        # and a different one would have been written — so the result says the
        # hand-typed price was not used, and names who did supply it. The
        # import itself proceeds on the catalogue price exactly as if no manual
        # price had been sent. A catalogue price with no currency is no price —
        # the same "unusable" the import refuses below — and a hand-typed one
        # may fill that gap.
        manual_used = False
        manual_set_aside: str | None = None
        if price is not None and price.currency != "" and item.manual_price is not None:
            manual_set_aside = "the price entered by hand was not used: " + (
                "the catalogue's price hint supplies one"
                if fill_source == "hint"
                else "this self-hosted server's models are free, which is the price recorded"
                if fill_source == PriceSource.SELF_HOSTED_DEFAULT.value
                else "the community file supplies one"
                if from_community
                else "the provider publishes one"
            )

        if price is None or price.currency == "":
            # "Unpriced" is a statement about a model the provider *lists*. An
            # id the catalogue does not name at all is refused at any price: a
            # manual price is a figure for one of the listed-unpriced models,
            # not a licence to invent an upstream id, which would otherwise
            # come in with the chat default for a kind nobody declared.
            if price is None and item.upstream_model not in listed_unpriced:
                results.append(
                    ModelImportResult(
                        upstream_model=item.upstream_model,
                        name=name,
                        imported=False,
                        priced=False,
                        reason="not offered by the provider",
                    )
                )
                continue
            if item.manual_price is None:
                if price is None:
                    # Search backends no longer import tiers: the anchor row is
                    # created with the provider, and a tier is a body field now
                    # (ADR 0071).
                    results.append(
                        ModelImportResult(
                            upstream_model=item.upstream_model,
                            name=name,
                            imported=False,
                            priced=False,
                            reason="not offered by the provider",
                        )
                    )
                    continue
                # ADR 0054 removes the currency refusal the import used to carry:
                # a USD-priced model imports with its USD prices, and conversion
                # happens at admission and settle using the day's rate. What is
                # still skipped is a model with NO usable price at all — an
                # unpriced model serves happily and records a cost of zero,
                # which is a quiet way to give away money.
                results.append(
                    ModelImportResult(
                        upstream_model=item.upstream_model,
                        name=name,
                        imported=False,
                        priced=False,
                        reason="the catalogue carries no usable price for this model",
                    )
                )
                continue
            # Nothing priced it, and the operator did: judge the price against
            # the kind before anything is written, so a per-page figure cannot
            # quietly become a chat model's token rate (or vice versa).
            manual_used = True
            kind = kinds.get(item.upstream_model, ModelKind.CHAT)
            candidate, refusal = await _manual_catalogue_price(
                item.manual_price, kind, settings, request.app.state.fx
            )
            if candidate is None:
                results.append(
                    ModelImportResult(
                        upstream_model=item.upstream_model,
                        name=name,
                        imported=False,
                        priced=False,
                        reason=refusal,
                    )
                )
                continue
            price = candidate

        if scope.private:
            # What a member may add as their own (see `byok.MODEL_KINDS`), and
            # how many; reported per item like every other refusal here.
            if price.kind not in MODEL_KINDS:
                results.append(
                    ModelImportResult(
                        upstream_model=item.upstream_model,
                        name=name,
                        imported=False,
                        priced=False,
                        reason=f"a {price.kind.value} model cannot be added as your own",
                    )
                )
                continue
            if own_count >= MAX_PRIVATE_MODELS:
                results.append(
                    ModelImportResult(
                        upstream_model=item.upstream_model,
                        name=name,
                        imported=False,
                        priced=False,
                        reason=f"you already have {MAX_PRIVATE_MODELS} models, the most one "
                        "account may add",
                    )
                )
                continue
            own_count += 1

        # What the probe found out about a self-hosted model: used only to fill
        # what the listing left empty, and only here, on a row being created.
        found = probe.models.get(item.upstream_model) if probe is not None else None
        model = ModelDef(
            owner_kind="user" if scope.owner is not None else None,
            owner_id=scope.owner.id if scope.owner is not None else None,
            name=name,
            upstream_model=item.upstream_model,
            provider_id=provider.id,
            # A priced entry's own figures first; a manual-price import has none
            # on its candidate, so the listing's limits fill them. The operator's
            # `max_input_tokens` cap is deliberately left null.
            context_window=price.context_window
            or limits.get(item.upstream_model, (None, None))[0]
            or (found.context_window if found is not None else None),
            max_output_tokens=price.max_output_tokens
            or limits.get(item.upstream_model, (None, None))[1],
            # From the catalogue, so an imported embedding model lands on the
            # right route without anyone editing it afterwards (ADR 0028).
            kind=price.kind,
            input_modalities=list(
                price.input_modalities or (found.input_modalities if found is not None else ())
            ),
            output_modalities=list(price.output_modalities),
            supported_features=default_features(
                price.input_modalities,
                (*price.supported_features, *(found.supported_features if found else ())),
            ),
        )
        model.id = uuid.uuid4()
        session.add(model)
        await session.flush()
        scope.audit(session, "model.create", "model", model.id, model.name, after=model_view(model))
        # Who supplied this figure, kept on the row itself. Until ADR 0053 every
        # catalogue import wrote `cortecs` regardless of provider or source, so a
        # community price for an OpenAI model was recorded as Cortecs' own. A
        # hand-typed one is recorded the way the model page's price form records
        # one — `manual` — because it is the same act: a person vouching for a
        # figure.
        source = (
            PriceSource.SELF_HOSTED_DEFAULT
            if fill_source == PriceSource.SELF_HOSTED_DEFAULT.value
            else PriceSource.HINT
            if fill_source == "hint"
            else PriceSource.COMMUNITY
            if from_community
            else PriceSource.MANUAL
            if manual_used
            else PriceSource.CATALOGUE
        )
        imported_price = ModelPrice(
            id=uuid.uuid4(),
            model_id=model.id,
            input_per_mtok=price.input_per_mtok,
            output_per_mtok=price.output_per_mtok,
            cache_read_per_mtok=price.cache_read_per_mtok,
            cache_write_per_mtok=price.cache_write_per_mtok,
            # An OCR model's whole price is here; the token rates are zero.
            per_page=price.per_page,
            per_minute=price.per_minute,
            per_image=price.per_image,
            per_extra_megapixel=price.per_extra_megapixel,
            currency=price.currency,
            effective_from=utcnow(),
            source=source,
        )
        session.add(imported_price)
        scope.audit(
            session,
            "price.create",
            "price",
            imported_price.id,
            model.name,
            after=price_view(imported_price),
        )
        taken_names.add(name)
        taken_upstream.add((provider.id, item.upstream_model))
        results.append(
            ModelImportResult(
                upstream_model=item.upstream_model,
                name=name,
                imported=True,
                priced=True,
                reason=manual_set_aside,
                price_source=(fill_source or ("manual" if manual_used else "provider")),
                warnings=list(found.warnings) if found is not None else [],
            )
        )

    await session.commit()
    return ModelImportResponse(results=results)


# Declared here, after /models/discover and /models/import, and that placement is
# load-bearing: FastAPI matches in declaration order, so a `/models/{model_id}`
# above them would swallow both and answer a discovery request with "422: value
# is not a valid uuid" — a route that exists, reached by nobody.
@router.get("/models/{model_id}", response_model=ModelAdminResponse)
@me_router.get("/models/{model_id}", response_model=ModelAdminResponse)
async def get_model(
    model_id: uuid.UUID, scope: CatalogueScopeDep, session: SessionDep
) -> ModelAdminResponse:
    """One model, with its grants and current price.

    The listing carries the same shape, so this exists for the one thing a
    listing cannot serve: a deep link. The console's model page is addressable —
    a bookmark, a reload, a link pasted into a ticket — and searching the
    catalogue by name to rebuild a page whose id is right there would be both
    slower and wrong, because the name is editable and the id is not.
    """
    model = await _load_model(session, model_id, scope=scope)
    grants = await _grants_by_model(session, [model.id])
    user_grants = await _user_grants_by_model(session, [model.id])
    return _model_response(
        model,
        sorted(grants.get(model.id, [])),
        sorted(user_grants.get(model.id, [])),
        # One extra query on the detail page only (ADR 0101, decision 8). The
        # listing deliberately does not: it would be one per row on a page.
        aliases_pointing_here=await _aliases_pointing_at(session, model.id),
    )


async def _aliases_pointing_at(session: SessionDep, model_id: uuid.UUID) -> list[AliasPointer]:
    """The aliases that resolve to this model, by name.

    Reverse direction over `model_route_targets`, which is what
    `ix_model_route_targets_target` is for. The rows that *point here* are not
    cascaded away by this model's deletion — that is the other half of the same
    fact: the route rows go, the aliases stay behind and read as unavailable.
    """
    rows = (
        await session.execute(
            select(ModelDef.id, ModelDef.name, ModelDef.is_active)
            .join(ModelRouteTarget, ModelRouteTarget.alias_id == ModelDef.id)
            .where(ModelRouteTarget.target_model_id == model_id)
            .order_by(ModelDef.name)
        )
    ).all()
    return [
        AliasPointer(id=alias_id, name=name, is_active=is_active)
        for alias_id, name, is_active in rows
    ]


# -- prices -----------------------------------------------------------------


@router.get("/models/{model_id}/prices", response_model=Page[PriceResponse])
@me_router.get("/models/{model_id}/prices", response_model=Page[PriceResponse])
async def list_prices(
    model_id: uuid.UUID, scope: CatalogueScopeDep, session: SessionDep, page: PageDep
) -> Page[PriceResponse]:
    """Price history, newest first. Nothing here is ever mutated.

    Sliced in Python rather than in SQL: the rows are already loaded with the
    model, and a price history is short. The shape matches the other listings
    so a client does not have to care which.
    """
    model = await _load_model(session, model_id, scope=scope)
    ordered = sorted(model.prices, key=lambda price: price.effective_from, reverse=True)
    return page.slice([response for price in ordered if (response := _price_response(price))])


@router.post(
    "/models/{model_id}/prices",
    response_model=PriceResponse,
    status_code=status.HTTP_201_CREATED,
)
@me_router.post(
    "/models/{model_id}/prices",
    response_model=PriceResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_price(
    request: Request,
    model_id: uuid.UUID,
    payload: PriceCreateRequest,
    scope: CatalogueScopeDep,
    session: SessionDep,
    settings: SettingsDep,
) -> PriceResponse:
    """Append a price.

    Effective-dated, so a future date schedules a change and a past date cannot
    alter what already-recorded requests cost.
    """
    model = await _load_model(session, model_id, scope=scope)

    currency = await _price_currency(payload.currency, settings, request.app.state.fx)

    # A server the administrator runs has no invoice: a unit left blank on its
    # model is a known zero, not an unknown cost, so it is stored as 0 and the
    # row says why (ADR 0008 amendment). Paid providers keep blank as blank.
    self_hosted = model.provider is not None and plugin_registry.is_self_hosted(
        model.provider.plugin
    )
    zero = Decimal(0)

    def unit(value: Decimal | None) -> Decimal | None:
        return zero if value is None and self_hosted else value

    defaulted = self_hosted and any(
        value is None
        for value in (
            payload.cache_read_per_mtok,
            payload.cache_write_per_mtok,
            payload.per_image,
            payload.per_extra_megapixel,
            payload.per_page,
            payload.per_minute,
        )
    )
    price = ModelPrice(
        id=uuid.uuid4(),
        model_id=model.id,
        input_per_mtok=payload.input_per_mtok,
        output_per_mtok=payload.output_per_mtok,
        cache_read_per_mtok=unit(payload.cache_read_per_mtok),
        cache_write_per_mtok=unit(payload.cache_write_per_mtok),
        per_image=unit(payload.per_image),
        # Strings in JSON: an exact amount, never a float.
        per_image_by_size=(
            {size: format(rate, "f") for size, rate in payload.per_image_by_size.items()}
            if payload.per_image_by_size
            else None
        ),
        per_extra_megapixel=unit(payload.per_extra_megapixel),
        per_page=unit(payload.per_page),
        per_minute=unit(payload.per_minute),
        per_search=payload.per_search,
        currency=currency,
        effective_from=payload.effective_from or utcnow(),
        source=PriceSource.SELF_HOSTED_DEFAULT if defaulted else PriceSource.MANUAL,
    )
    session.add(price)
    scope.audit(session, "price.create", "price", price.id, model.name, after=price_view(price))
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError(
            "This model already has a price with that exact effective_from."
        ) from exc
    await session.refresh(price)
    result = _price_response(price)
    assert result is not None
    return result


# -- search prices ----------------------------------------------------------


def _search_price_responses(prices: list[SearchPrice]) -> list[SearchPriceResponse]:
    """Newest first, each marked when it is the row pricing a search made now."""
    now = utcnow()
    in_force: set[uuid.UUID] = set()
    for backend, tier in {(price.backend, price.tier) for price in prices}:
        mine = [price for price in prices if price.backend == backend]
        # The tier's own override when one is in force, else nothing of its own:
        # the backend-wide row is marked under the backend's own empty tier.
        chosen = select_search_price(mine, tier=tier or None, at=now)
        if chosen is not None and chosen.tier == tier:
            in_force.add(chosen.id)
    ordered = sorted(prices, key=lambda price: price.effective_from, reverse=True)
    return [
        SearchPriceResponse(
            id=price.id,
            backend=price.backend,
            tier=price.tier or None,
            per_request=price.per_request,
            currency=price.currency,
            effective_from=price.effective_from,
            source=price.source.value,
            in_force=price.id in in_force,
        )
        for price in ordered
    ]


@router.get("/search-prices", response_model=Page[SearchPriceResponse])
async def list_search_prices(
    admin: AdminUserDep, session: SessionDep, page: PageDep, backend: str | None = None
) -> Page[SearchPriceResponse]:
    """Every search backend's per-request price history, newest first.

    Append-only, so nothing here is ever mutated. A backend with no row is
    *unpriced*, which is a different thing from a row of 0 ("billed out of
    band"): searches through it are recorded at cost 0 with no price reference.
    """
    stmt = select(SearchPrice)
    if backend:
        stmt = stmt.where(SearchPrice.backend == backend)
    rows = list((await session.execute(stmt)).scalars().all())
    return page.slice(_search_price_responses(rows))


@router.post(
    "/search-prices",
    response_model=SearchPriceResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_search_price(
    request: Request,
    payload: SearchPriceCreateRequest,
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
) -> SearchPriceResponse:
    """Append a per-request price for a search backend.

    Effective-dated like a model price, so a future date schedules a change and
    a past date cannot alter what an already-recorded search cost. Refused for a
    backend this gateway has no search provider for: a price typed against a
    misspelt name would sit unused while the real backend stayed unpriced.
    """
    backend = payload.backend.strip().lower()
    known = (
        await session.execute(
            select(Provider.id).where(
                Provider.plugin == backend, Provider.kind == ProviderKind.SEARCH
            )
        )
    ).first()
    if known is None:
        raise BadRequestError(
            f"There is no search backend {backend!r} on this gateway. Add it on the "
            "Web search screen first.",
            code="unknown_search_backend",
        )
    currency = await _price_currency(payload.currency, settings, request.app.state.fx)
    price = SearchPrice(
        id=uuid.uuid4(),
        backend=backend,
        tier=(payload.tier or "").strip(),
        per_request=payload.per_request,
        currency=currency,
        effective_from=payload.effective_from or utcnow(),
        source=PriceSource.MANUAL,
    )
    session.add(price)
    record_audit(
        session,
        admin,
        "search_price.create",
        "search_price",
        price.id,
        backend if not price.tier else f"{backend}/{price.tier}",
        after=search_price_view(price),
    )
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError(
            "This backend already has a price with that exact effective_from."
        ) from exc
    rows = list(
        (await session.execute(select(SearchPrice).where(SearchPrice.backend == backend)))
        .scalars()
        .all()
    )
    return next(row for row in _search_price_responses(rows) if row.id == price.id)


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


async def _refresh_policy_resolver(request: Request) -> None:
    """This worker picks a saved policy decision up now; the others within
    the poll interval. Best effort: a failed refresh leaves the poll to
    catch up."""
    resolver = getattr(request.app.state, "oidc_policy", None)
    if resolver is not None:
        try:
            await resolver.refresh_once()
        except Exception:
            # The ten-second poll catches up; a failed refresh here must not
            # turn a saved decision into an error the console reports.
            logger.warning("oidc policy refresh after save failed", exc_info=True)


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


_CAPABILITY_FLAG_COLUMNS = {
    "code_agents": Group.code_agents_allowed,
    "api_keys": Group.api_keys_allowed,
    "local_connectors": Group.local_connectors_allowed,
    "byok": Group.byok_allowed,
    "console": Group.console_allowed,
}


def _require_chat(settings: Settings, what: str) -> None:
    """Code agents and local connectors are chat concepts: refuse to read or
    write them on a gateway with no chat (`GATEWAY_CHAT__ENABLED` false) rather
    than store a knob that nothing applies and the console does not show."""
    if not settings.chat.enabled:
        raise BadRequestError(
            f"{what} applies only to a deployment with the chat "
            "(GATEWAY_CHAT__ENABLED is false on this gateway)."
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


@router.put(
    "/groups/{group_id}/models/{model_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def grant_model_access(
    group_id: uuid.UUID, model_id: uuid.UUID, admin: AdminUserDep, session: SessionDep
) -> None:
    """Let a group use a model. Idempotent."""
    group = (await session.execute(select(Group).where(Group.id == group_id))).scalar_one_or_none()
    if group is None:
        raise NotFoundError(f"No group with id {group_id}.")
    granted = await _load_model(session, model_id, grantable=True)

    existing = (
        await session.execute(
            select(GroupModelAccess).where(
                GroupModelAccess.group_id == group_id,
                GroupModelAccess.model_id == model_id,
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        session.add(GroupModelAccess(group_id=group_id, model_id=model_id))
        record_audit(
            session,
            admin,
            "grant.group.add",
            "grant",
            f"{group_id}:{model_id}",
            f"{group.name} -> {granted.name}",
            after={"group": group.name, "model": granted.name},
        )
        await session.commit()


@router.delete(
    "/groups/{group_id}/models/{model_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def revoke_model_access(
    group_id: uuid.UUID, model_id: uuid.UUID, admin: AdminUserDep, session: SessionDep
) -> None:
    """Take the model away from a group. Idempotent, and immediate."""
    # A grant that a search policy points at cannot go quietly: the group's
    # unified searches would start 404ing with no administrator action
    # recording why. Point the policy elsewhere — or clear it — first.
    policy = (
        await session.execute(
            select(Group.id, Group.name).where(
                Group.id == group_id, Group.search_model_id == model_id
            )
        )
    ).first()
    if policy is not None:
        raise ConflictError(
            f"Group {policy.name!r} searches through this backend. Point its "
            "search policy at another backend, or clear it, before revoking "
            "access.",
        )
    removed = await session.execute(
        delete(GroupModelAccess).where(
            GroupModelAccess.group_id == group_id,
            GroupModelAccess.model_id == model_id,
        )
    )
    if removed.rowcount:  # type: ignore[attr-defined]
        group_name = (
            await session.execute(select(Group.name).where(Group.id == group_id))
        ).scalar_one_or_none()
        model_name = (
            await session.execute(select(ModelDef.name).where(ModelDef.id == model_id))
        ).scalar_one_or_none()
        record_audit(
            session,
            admin,
            "grant.group.remove",
            "grant",
            f"{group_id}:{model_id}",
            f"{group_name} -> {model_name}",
            before={"group": group_name, "model": model_name},
        )
    await session.commit()


@router.put("/groups/{group_id}/search-backend", status_code=status.HTTP_204_NO_CONTENT)
async def set_group_search_backend(
    group_id: uuid.UUID,
    payload: GroupSearchBackendRequest,
    admin: AdminUserDep,
    session: SessionDep,
) -> None:
    """Point a group's unified-search policy at a backend, or clear it.

    Setting requires the group to already be granted the backend: a policy
    the group may not use would 404 every unified search, which is a
    misconfiguration, not a permission. The grant is made on the Models
    screen first; this screen only chooses among granted backends.
    """
    group = (await session.execute(select(Group).where(Group.id == group_id))).scalar_one_or_none()
    if group is None:
        raise NotFoundError(f"No group with id {group_id}.")
    if payload.model_id is None:
        group.search_model_id = None
        await session.commit()
        return
    model = await _load_model(session, payload.model_id)
    if model.kind != ModelKind.SEARCH:
        raise BadRequestError(
            f"{model.name!r} is a {model.kind.value} model, not a search backend.",
            code="wrong_model_kind",
        )
    granted = (
        await session.execute(
            select(GroupModelAccess).where(
                GroupModelAccess.group_id == group_id,
                GroupModelAccess.model_id == model.id,
            )
        )
    ).scalar_one_or_none()
    if granted is None:
        raise ConflictError(
            f"Group {group.name!r} is not granted {model.name!r}. Grant the "
            "backend to the group on the Models screen first.",
        )
    group.search_model_id = model.id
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


# -- limit rules ------------------------------------------------------------


def _limit_response(rule: LimitRule, measured: Measurement | None = None) -> LimitRuleResponse:
    return LimitRuleResponse(
        id=rule.id,
        name=rule.name,
        scope=rule.scope.value,
        scope_id=rule.scope_id,
        metric=rule.metric.value,
        window_seconds=rule.window_seconds,
        period=rule.period.value if rule.period else None,
        window_label=rule.window_label,
        limit_value=rule.limit_value,
        applies_to=rule.applies_to.value,
        overrides_each_user=rule.overrides_each_user,
        provider_id=rule.shown_provider.id if rule.shown_provider else None,
        provider_name=rule.shown_provider.name if rule.shown_provider else None,
        model_id=rule.model_id,
        model_name=rule.model.name if rule.model else None,
        is_active=rule.is_active,
        current_value=measured.value if measured is not None else None,
        reserved=measured.reserved if measured is not None else None,
        # Requires `resets` to be loaded; every caller here does so explicitly,
        # because touching an unloaded relationship from async code raises
        # MissingGreenlet rather than quietly emitting a query.
        # Whole-rule resets only: a per-user reset moves one user's counter, so
        # it is not "when this rule was last reset" for anyone else reading it.
        last_reset_at=max(
            (reset.effective_at for reset in rule.resets if reset.user_id is None), default=None
        ),
    )


async def _load_rules(session: SessionDep) -> Sequence[LimitRule]:
    return (
        (
            await session.execute(
                select(LimitRule)
                .options(selectinload(LimitRule.resets))
                .order_by(LimitRule.scope, LimitRule.metric)
            )
        )
        .scalars()
        .all()
    )


@router.get("/limits", response_model=Page[LimitRuleResponse])
async def list_limits(
    admin: AdminUserDep, session: SessionDep, quota: QuotaDep, page: PageDep
) -> Page[LimitRuleResponse]:
    """Every rule, with how much of it is used right now.

    ``current_value`` comes from the live counters, so it already accounts for any
    reset. It is absent — not zero — when the counter store cannot be reached.

    Paginated after the counters are read, not before: the same rules are
    already loaded whole to evaluate a request, so reading a page of them from
    the database would save nothing the request path does not pay anyway.
    """
    rules = await _load_rules(session)
    measured = await quota.measure(rules)
    return page.slice([_limit_response(rule, measured.get(rule.id)) for rule in rules])


@router.get("/quota/health", response_model=QuotaHealthResponse)
async def quota_health(
    admin: AdminUserDep, session: SessionDep, quota: QuotaDep
) -> QuotaHealthResponse:
    """Each rule's current window, as the counter and as the ledger see it.

    Read-only. The difference is the thing to look at: the ledger is the
    truth and the counter a cache of it, so a non-zero difference is drift,
    and ``POST /quota/reconcile`` is the repair. Carries no secrets: no key
    names, no connection details, only figures and the ids the limits page
    already lists.
    """
    try:
        health = await quota.health(session)
    except QuotaUnavailable as exc:
        raise ServiceUnavailableError(str(exc)) from exc
    return QuotaHealthResponse(
        windows=[
            QuotaWindowHealth(
                rule_id=w.rule.id,
                rule_name=w.rule.name,
                scope=w.rule.scope.value,
                scope_id=w.rule.scope_id,
                metric=w.rule.metric.value,
                window_label=w.rule.window_label,
                is_active=w.rule.is_active,
                member_id=w.member_id,
                window_id=w.window_id,
                counter_value=w.counter,
                ledger_total=w.ledger,
                reserved=w.reserved,
                difference=w.difference,
                counter_ttl_seconds=w.counter_ttl_seconds,
                stale_in_progress=w.stale_in_progress,
            )
            for w in health.windows
        ],
        rebuild_lock_present=health.lock_present,
        rebuild_lock_ttl_seconds=health.lock_ttl_seconds,
    )


@router.post("/quota/reconcile", response_model=QuotaReconcileResponse)
async def quota_reconcile(
    admin: AdminUserDep, session: SessionDep, quota: QuotaDep
) -> QuotaReconcileResponse:
    """Recompute every active rule's current window from the ledger.

    Replaces the counters, never adds to them, so it is idempotent and safe on
    a live system. What it can lose, and why that is acceptable, is written on
    ``QuotaEngine.reconcile``. Audited as ``quota.reconcile``.
    """
    try:
        done = await quota.reconcile(session)
    except QuotaUnavailable as exc:
        raise ServiceUnavailableError(str(exc)) from exc
    corrected = sum(1 for entry in done if entry.before != entry.after)
    await record_event(
        session,
        actor_type=IdentityEventActor.USER,
        actor_user_id=admin.id,
        actor_label=admin.email or "",
        action=IdentityEventAction.QUOTA_RECONCILE,
        detail={"windows": len(done), "corrected": corrected},
    )
    await session.commit()
    return QuotaReconcileResponse(
        reconciled=[
            QuotaReconcileEntry(
                rule_id=entry.rule.id,
                rule_name=entry.rule.name,
                window_id=entry.window_id,
                before=entry.before,
                after=entry.after,
                member_id=entry.member_id,
            )
            for entry in done
        ],
        corrected=corrected,
    )


async def _check_limit_filter(
    session: SessionDep,
    provider_id: uuid.UUID | None,
    model_id: uuid.UUID | None,
    metric: LimitMetric,
) -> uuid.UUID | None:
    """Validate a rule's filter; return the provider id to store.

    A rule naming a model stores the model alone (``None`` here): the model
    decides, so a model repointed to another provider keeps its rule.

    The filter must name something a quota can count.

    Deployment providers and models only: usage on a member's own key (BYOK) is in
    no quota, so a rule on one would never count anything. An alias is no model
    that serves (billing follows its target), so a rule on one is refused with
    the advice to name the target.

    Search is refused: a built-in web search's count and its cost are recorded on
    the *language model's* row and reserved against that model's target, so a
    filter on a search backend would see only standalone ``/v1/search`` calls
    while a filter on the model's provider includes the search surcharge. A
    ``own_search_requests`` limit has no per-provider meaning for the same reason.
    """
    if (provider_id is not None or model_id is not None) and (
        metric is LimitMetric.OWN_SEARCH_REQUESTS
    ):
        raise UnprocessableError(
            "A search-count limit cannot be limited to a provider or model: a built-in "
            "search is counted on the language model's request, not on the search "
            "backend. Use a limit without a provider or model."
        )
    if provider_id is not None:
        provider = (
            await session.execute(select(Provider).where(Provider.id == provider_id))
        ).scalar_one_or_none()
        if provider is None:
            raise NotFoundError(f"No provider with id {provider_id}.")
        if provider.owner_id is not None:
            raise BadRequestError(
                "A quota cannot name a member's own provider: usage on a member's own "
                "key is in no quota."
            )
        if provider.kind == ProviderKind.SEARCH:
            raise UnprocessableError(
                "A quota cannot name a search backend: a built-in search's cost is "
                "recorded on the language model's request. Limit the model's provider "
                "(its searches are included) or use a search-count limit with no filter."
            )
    if model_id is not None:
        model = (
            await session.execute(select(ModelDef).where(ModelDef.id == model_id))
        ).scalar_one_or_none()
        if model is None:
            raise NotFoundError(f"No model with id {model_id}.")
        if model.is_alias:
            raise BadRequestError(
                "A quota cannot name a model alias: usage is counted against the model "
                "that serves the request. Name the target model instead."
            )
        if model.is_private:
            raise BadRequestError(
                "A quota cannot name a member's own model: usage on a member's own key "
                "is in no quota."
            )
        if model.kind == ModelKind.SEARCH:
            raise UnprocessableError(
                "A quota cannot name a search tier: a built-in search's cost is recorded "
                "on the language model's request. Limit the model's provider instead."
            )
        if provider_id is not None and model.provider_id != provider_id:
            raise BadRequestError("That model does not belong to that provider.")
        # The model alone decides (see LimitRule.provider_id).
        return None
    return provider_id


@router.post("/limits", response_model=LimitRuleResponse, status_code=status.HTTP_201_CREATED)
async def create_limit(
    payload: LimitRuleCreateRequest, admin: AdminUserDep, session: SessionDep, quota: QuotaDep
) -> LimitRuleResponse:
    """Add a quota rule.

    All matching rules must pass, so adding one can only ever tighten the budget —
    there is no priority, because "most specific wins" surprises people when a user
    rule silently raises a group ceiling. The one explicit exception is a user rule
    created with ``overrides_each_user``: for that person it replaces the global
    each-user rule of the same metric and window (see ``QuotaEngine.drop_overridden``).
    """
    scope = LimitScope(payload.scope)
    if scope is LimitScope.GLOBAL and payload.scope_id is not None:
        raise BadRequestError("A global rule must not carry a scope_id.")
    if scope is not LimitScope.GLOBAL and payload.scope_id is None:
        raise BadRequestError(f"A {scope.value} rule needs a scope_id.")
    if payload.applies_to == "each_member" and scope is not LimitScope.GROUP:
        raise BadRequestError("Only a group rule can apply per member.")
    if payload.applies_to == "each_user" and scope is not LimitScope.GLOBAL:
        raise BadRequestError(
            "Only a global rule can apply to each user. For one person, use a user rule."
        )
    if payload.overrides_each_user and scope is not LimitScope.USER:
        raise BadRequestError(
            "Only a user rule can override the each-user ceiling, for that one person."
        )

    # Fail now with a readable message rather than later with a rule that silently
    # matches nothing.
    if scope is LimitScope.GROUP:
        exists = (
            await session.execute(select(Group.id).where(Group.id == payload.scope_id))
        ).scalar_one_or_none()
        if exists is None:
            raise NotFoundError(f"No group with id {payload.scope_id}.")
    elif scope is LimitScope.USER:
        exists = (
            await session.execute(select(User.id).where(User.id == payload.scope_id))
        ).scalar_one_or_none()
        if exists is None:
            raise NotFoundError(f"No user with id {payload.scope_id}.")
    elif scope is LimitScope.API_KEY:
        exists = (
            await session.execute(select(ApiKey.id).where(ApiKey.id == payload.scope_id))
        ).scalar_one_or_none()
        if exists is None:
            raise NotFoundError(f"No API key with id {payload.scope_id}.")

    stored_provider_id = await _check_limit_filter(
        session, payload.provider_id, payload.model_id, LimitMetric(payload.metric)
    )

    rule = LimitRule(
        id=uuid.uuid4(),
        name=payload.name,
        provider_id=stored_provider_id,
        model_id=payload.model_id,
        scope=scope,
        scope_id=payload.scope_id,
        metric=LimitMetric(payload.metric),
        window_seconds=payload.window_seconds,
        period=PeriodKind(payload.period) if payload.period else None,
        limit_value=payload.limit_value,
        is_active=payload.is_active,
        applies_to=LimitAppliesTo(payload.applies_to),
        overrides_each_user=payload.overrides_each_user,
    )
    session.add(rule)
    record_audit(
        session, admin, "limit.create", "limit", rule.id, rule.name, after=limit_view(rule)
    )
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError(
            "A rule already exists for that scope, provider, model, metric, window and "
            "applies-to. "
            "Update it instead of adding a second one."
        ) from exc
    # Reloaded, not refreshed: the provider and model the response names are joined
    # in by the query, and a new row has never been read through it.
    rule = await _load_rule(session, rule.id)
    # Start the counter from the spend already in the ledger for this window. A
    # monthly rule created on the 20th otherwise begins at zero and the cap is
    # wrong for the rest of the month.
    await quota.seed_rule(session, rule)
    measured = await quota.measure([rule])
    return _limit_response(rule, measured.get(rule.id))


async def _load_rule(session: SessionDep, rule_id: uuid.UUID) -> LimitRule:
    rule = (
        await session.execute(
            select(LimitRule).where(LimitRule.id == rule_id).options(selectinload(LimitRule.resets))
        )
    ).scalar_one_or_none()
    if rule is None:
        raise NotFoundError(f"No limit rule with id {rule_id}.")
    return rule


@router.patch("/limits/{rule_id}", response_model=LimitRuleResponse)
async def update_limit(
    rule_id: uuid.UUID,
    payload: LimitRuleUpdateRequest,
    admin: AdminUserDep,
    session: SessionDep,
    quota: QuotaDep,
) -> LimitRuleResponse:
    """Change a rule's name, limit or active flag.

    Not its window or scope: those decide the counter key, so changing one would
    abandon the consumption recorded so far and read as a quota that reset itself.
    """
    rule = await _load_rule(session, rule_id)
    was_active = rule.is_active
    audit_before = limit_view(rule)
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(rule, field, value)
    record_audit(
        session,
        admin,
        "limit.update",
        "limit",
        rule.id,
        rule.name,
        before=audit_before,
        after=limit_view(rule),
    )
    await session.commit()
    await session.refresh(rule, attribute_names=["resets"])
    if rule.is_active and not was_active:
        # An inactive rule's counter is not maintained (only metrics an active
        # rule watches get written), so re-activating one would read whatever
        # was left. Replace it from the ledger; seeding is a replace, so this
        # cannot double anything.
        await quota.seed_rule(session, rule)
    measured = await quota.measure([rule])
    return _limit_response(rule, measured.get(rule.id))


@router.post("/limits/{rule_id}/reset", response_model=QuotaResetResponse)
async def reset_limit(
    rule_id: uuid.UUID,
    payload: LimitRuleResetRequest,
    admin: AdminUserDep,
    session: SessionDep,
) -> QuotaResetResponse:
    """Set a rule's consumption back to zero, effective immediately.

    The feature Cortecs budgets do not have, and the one an administrator actually
    needs mid-project: a group hits its monthly cap on the 20th, the spend is
    legitimate, and the alternative is either raising the limit permanently or
    telling them to wait eleven days.

    Two things this deliberately is not:

    * **Not a change to the bill.** Only what the quota counts moves; the usage
      records behind every report are untouched, so the monthly total is exactly
      what it was a second ago. Enforcement and accounting stay separate.
    * **Not schedulable.** Resets take effect now. A future-dated reset is a
      scheduler, with a scheduler's failure modes, and can be driven from outside
      by calling this endpoint if it is ever wanted.

    The reason is optional; when given it is kept, since the audit trail is the point.
    """
    rule = await _load_rule(session, rule_id)
    subject: User | None = None
    if payload.user_id is not None:
        # A per-user reset zeroes one person's counter of a rule that keeps one
        # per person. On a shared rule there is no such counter, and answering
        # "done" would reset nothing (or, worse, everyone).
        if not is_per_user(rule):
            raise UnprocessableError(
                "A reset for one user applies only to a per-user rule: a group rule "
                "applied to each member, or a global rule applied to each user. "
                "Reset the whole rule instead."
            )
        subject = await session.get(User, payload.user_id)
        if subject is None:
            raise NotFoundError(f"No user with id {payload.user_id}.")
        if rule.scope is LimitScope.GROUP:
            member = await session.scalar(
                select(Membership.user_id).where(
                    Membership.group_id == rule.scope_id, Membership.user_id == subject.id
                )
            )
            if member is None:
                raise NotFoundError(f"User {payload.user_id} is not a member of this rule's group.")
        replacing = await override_replacing(session, rule, subject.id)
        if replacing is not None:
            raise UnprocessableError(
                f"This user is held to their own rule {replacing.name!r} instead of this one, "
                "so resetting this rule for them would change nothing."
            )
    reset = QuotaReset(
        rule_id=rule.id,
        created_by=admin.id,
        reason=payload.reason.strip(),
        user_id=subject.id if subject else None,
    )
    session.add(reset)
    # The audit row records the reset itself; the quota_resets row alone says who,
    # but an erased user takes their per-user resets with them (ON DELETE CASCADE),
    # and the trail must outlive that.
    record_audit(
        session,
        admin,
        "limit.reset",
        "limit",
        rule.id,
        rule.name,
        after={
            "reset": "user" if subject else "rule",
            "user": subject.email or str(subject.id) if subject else None,
            "reason": reset.reason,
        },
    )
    await session.commit()
    await session.refresh(reset)
    return QuotaResetResponse(
        id=reset.id,
        rule_id=reset.rule_id,
        effective_at=reset.effective_at,
        reason=reset.reason,
        created_by=reset.created_by,
        created_by_email=admin.email,
        user_id=reset.user_id,
        user_email=subject.email if subject else None,
    )


@router.get("/limits/{rule_id}/resets", response_model=Page[QuotaResetResponse])
async def list_resets(
    rule_id: uuid.UUID, admin: AdminUserDep, session: SessionDep, page: PageDep
) -> Page[QuotaResetResponse]:
    """Who zeroed this rule, when, and why. Newest first.

    This one grows with time rather than with the organisation — nothing prunes
    it, by design, since it is the audit trail for overriding a budget.
    """
    await _load_rule(session, rule_id)
    subject = aliased(User)
    stmt = (
        select(QuotaReset, User.email, subject.email)
        .outerjoin(User, User.id == QuotaReset.created_by)
        .outerjoin(subject, subject.id == QuotaReset.user_id)
        .where(QuotaReset.rule_id == rule_id)
        .order_by(QuotaReset.effective_at.desc())
    )
    total = await count_of(session, stmt)
    rows = (await session.execute(page.apply(stmt))).all()
    return page.page(
        [
            QuotaResetResponse(
                id=reset.id,
                rule_id=reset.rule_id,
                effective_at=reset.effective_at,
                reason=reset.reason,
                created_by=reset.created_by,
                # Null once the account is erased. The reset row itself survives,
                # which is why created_by is ON DELETE SET NULL, not CASCADE.
                created_by_email=email,
                user_id=reset.user_id,
                user_email=user_email,
            )
            for reset, email, user_email in rows
        ],
        total,
    )


@router.get("/quota-usage", response_model=Page[UserQuotaSummary])
async def list_quota_usage(
    admin: AdminUserDep,
    session: SessionDep,
    quota: QuotaDep,
    page: PageDep,
    q: str = "",
) -> Page[UserQuotaSummary]:
    """Each user's binding quota: the enforced rule they have used most of.

    Paged and searched like the Users list (same ``q``). Invitations that were
    never accepted are left out: they can spend nothing. The figure for each
    user goes through the engine with that user as the subject, so resets
    apply; the full list for one user is ``/quota-usage/{user_id}``.
    """
    stmt = select(User).where(User.issuer != PENDING_USER_ISSUER).order_by(User.email)
    if needle := q.strip():
        stmt = stmt.where(
            _matches(needle, User.email, User.display_name, User.username, User.subject)
        )
    total = await count_of(session, stmt)
    users = list((await session.execute(page.apply(stmt))).scalars().all())
    entries = await user_quota_entries(session, quota, users)
    rows = []
    for user in users:
        mine = entries.get(user.id, [])
        enforced = [e for e in mine if e.replaced_by_rule_id is None]
        rows.append(
            UserQuotaSummary(
                user_id=user.id,
                email=user.email,
                display_name=user.display_name,
                is_active=user.is_active,
                rules=len(enforced),
                most_constrained=next((e for e in enforced if e.percent is not None), None),
            )
        )
    return page.page(rows, total)


@router.get("/quota-usage/{user_id}", response_model=UserQuotaUsage)
async def get_quota_usage(
    user_id: uuid.UUID, admin: AdminUserDep, session: SessionDep, quota: QuotaDep
) -> UserQuotaUsage:
    """Every rule that applies to one user, with their own figure for each.

    Shared rules (a group's total, the deployment's total) carry the shared
    figure and no per-user reset; per-user ones carry the user's own.
    """
    user = await session.get(User, user_id)
    if user is None:
        raise NotFoundError(f"No user with id {user_id}.")
    entries = (await user_quota_entries(session, quota, [user]))[user.id]
    return UserQuotaUsage(
        user_id=user.id, email=user.email, display_name=user.display_name, entries=entries
    )


@router.delete("/limits/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_limit(rule_id: uuid.UUID, admin: AdminUserDep, session: SessionDep) -> None:
    """Remove a rule outright.

    Safe to delete, unlike a model or a key: nothing in the ledger references a
    rule. Counters for it simply stop being read.
    """
    rule = (
        await session.execute(select(LimitRule).where(LimitRule.id == rule_id))
    ).scalar_one_or_none()
    if rule is not None:
        record_audit(
            session,
            admin,
            "limit.delete",
            "limit",
            rule.id,
            rule.name,
            before=limit_view(rule),
        )
    await session.execute(delete(LimitRule).where(LimitRule.id == rule_id))
    await session.commit()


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
    retry loop has the row, and it does not give up.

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
        # An invitation, never a working account: no chat data was ever
        # attached to it, so there is nothing to erase and no queue row to
        # leave behind — just the row and its memberships (CASCADE).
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

    if not settings.chat.erasure_url or not settings.chat.erasure_token.get_secret_value():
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
    # Their private (BYOK) models and providers, and the keys on them, go with
    # them: explicitly and in this order (see `byok.delete_owned_catalogue`).
    await delete_owned_catalogue(session, user.id)
    await session.delete(user)
    erasure = await queue_erasure(session, gateway_user_id=user.id, identities=identities)
    await session.commit()

    if bundled is not None:
        provider, entry = bundled
        users_file = bundled_users_file(provider, secrets)
        try:
            users_file.delete(entry.external_id)
        except UsersFileError as exc:
            if "last user" in str(exc):
                with contextlib.suppress(UsersFileError):
                    users_file.update(entry.external_id, disabled=True)
            else:
                logger.warning(
                    "could not remove bundled login %r on delete: %s", entry.external_id, exc
                )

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


async def _published_by(session: AsyncSession, user_id: uuid.UUID) -> list[str]:
    """Resources this account owns that are shared with everyone, by name.

    Only the `everyone` grants. A base shared with three *named* colleagues
    still cascades away: those people are identifiable and can be told, so only
    the unbounded case is refused. That line is where it is on purpose —
    widening this to "any share blocks erasure" would leave an administrator
    unable to complete an erasure request at all, which is the failure this
    guard must not become.
    """
    # The knowledge bases moved to the chat (ADR 0070), so no resource of
    # this gateway's is shared-with-everyone any more; a chat project's
    # shares live in the chat, which does its own erasure. The machinery is
    # kept because `chat_project` shares still pass through here, and an
    # `everyone` grant on one would belong in this answer.
    return []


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


async def _latest_oidc_config(session: SessionDep) -> OIDCPolicyConfig | None:
    return (
        await session.execute(
            select(OIDCPolicyConfig).order_by(OIDCPolicyConfig.created_at.desc()).limit(1)
        )
    ).scalar_one_or_none()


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


# -- reports ------------------------------------------------------------------


@router.get("/reports/usage", response_model=UsageReport)
async def usage_report(
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    period: str = "",
    start: datetime | None = None,
    end: datetime | None = None,
    group_by: GroupByParam = "group",
    split_by: SplitByParam | None = None,
    group_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    api_key_id: uuid.UUID | None = None,
    model: str | None = None,
) -> UsageReport:
    """Chargeback reporting: spend over a calendar period, broken down.

    ``period`` is a name — ``2026-08``, ``2026-Q3``, ``2026``, ``2026-W33``,
    ``2026-08-15`` — resolved in the billing timezone
    (``GATEWAY_BILLING_TIMEZONE``, default Europe/Rome), so the same request
    returns the same numbers next year. Defaults to the current month. Pass
    ``start`` and ``end`` instead for an arbitrary range.

    The boundaries are the ones calendar quotas use, so a monthly budget and this
    report cannot disagree about when August began.
    """
    return await build_report(
        session,
        ReportFilter(
            period=resolve_period(period, start, end, settings.billing_timezone),
            group_by=GroupBy(group_by),
            split_by=GroupBy(split_by) if split_by else None,
            group_id=group_id,
            user_id=user_id,
            api_key_id=api_key_id,
            model_name=model,
        ),
        currency=settings.billing_currency,
        timezone=settings.billing_timezone,
        metering_enabled=settings.accounting.enabled,
    )


@router.get("/reports/usage.csv", response_class=PlainTextResponse)
async def usage_report_csv(
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    period: str = "",
    start: datetime | None = None,
    end: datetime | None = None,
    group_by: GroupByParam = "group",
    split_by: SplitByParam | None = None,
    group_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    api_key_id: uuid.UUID | None = None,
    model: str | None = None,
) -> Response:
    """The same report as CSV, for finance.

    A separate path rather than a ``format=csv`` parameter, so the JSON endpoint
    keeps one response type and the download has a filename a browser will use.
    """
    report = await usage_report(
        admin,
        session,
        settings,
        period,
        start,
        end,
        group_by,
        split_by,
        group_id,
        user_id,
        api_key_id,
        model,
    )
    filename = f"usage-{report.period.label}-by-{report.group_by}.csv"
    return Response(
        content=report_to_csv(report),
        media_type="text/csv; charset=utf-8",
        headers={"content-disposition": f'attachment; filename="{filename}"'},
    )


# -- request log --------------------------------------------------------------


def _request_log_filter(
    settings: SettingsDep,
    period: str,
    start: datetime | None,
    end: datetime | None,
    user_id: uuid.UUID | None,
    group_id: uuid.UUID | None,
    model: str | None,
    status: UsageStatus | None,
) -> RequestLogFilter:
    return RequestLogFilter(
        period=resolve_period(period, start, end, settings.billing_timezone),
        user_id=user_id,
        group_id=group_id,
        model=model,
        status=status,
    )


@router.get("/requests", response_model=Page[RequestLogRow])
async def request_log(
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    page: PageDep,
    period: str = "",
    start: datetime | None = None,
    end: datetime | None = None,
    user_id: uuid.UUID | None = None,
    group_id: uuid.UUID | None = None,
    model: str | None = None,
    status: UsageStatus | None = None,
) -> Page[RequestLogRow]:
    """One line per request, newest first, with no prompt or completion text.

    ``model`` matches the alias the caller asked for or the model that served
    it. The period is resolved as in the reports (default: the current month).
    """
    f = _request_log_filter(settings, period, start, end, user_id, group_id, model, status)
    return await list_requests(session, f, page)


@router.get("/requests.csv", response_class=PlainTextResponse)
async def request_log_csv(
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    period: str = "",
    start: datetime | None = None,
    end: datetime | None = None,
    user_id: uuid.UUID | None = None,
    group_id: uuid.UUID | None = None,
    model: str | None = None,
    status: UsageStatus | None = None,
) -> Response:
    """The same filtered set as CSV (refused above 100,000 rows, never cut)."""
    f = _request_log_filter(settings, period, start, end, user_id, group_id, model, status)
    return Response(
        content=await requests_to_csv(session, f),
        media_type="text/csv; charset=utf-8",
        headers={"content-disposition": f'attachment; filename="requests-{f.period.label}.csv"'},
    )


# -- usage ------------------------------------------------------------------


@router.get("/usage", response_model=list[GroupUsageRow])
async def usage_by_group(
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    window_seconds: int = 86_400,
) -> list[GroupUsageRow]:
    """Spend per group over a rolling window, highest first."""
    if not 60 <= window_seconds <= 366 * 86_400:
        raise BadRequestError("window_seconds must be between 60 and one year.")

    since = utcnow() - timedelta(seconds=window_seconds)
    rows = (
        await session.execute(
            select(
                UsageRecord.group_id,
                func.count(UsageRecord.id),
                func.coalesce(func.sum(UsageRecord.total_tokens), 0),
                func.coalesce(func.sum(UsageRecord.cost), 0),
                func.coalesce(
                    func.sum(case((UsageRecord.usage_source == UsageSource.ESTIMATED, 1), else_=0)),
                    0,
                ),
            )
            .where(
                UsageRecord.created_at >= since,
                UsageRecord.status != UsageStatus.IN_PROGRESS,
                # Bring-your-own-key usage is not charged to a group.
                UsageRecord.byok.is_(False),
            )
            .group_by(UsageRecord.group_id)
        )
    ).all()

    names: dict[uuid.UUID, str] = _pairs(
        (await session.execute(select(Group.id, Group.name))).all()
    )
    result = [
        GroupUsageRow(
            group_id=group_id,
            # A usage row whose group was deleted keeps its spend visible rather
            # than vanishing from the totals.
            group_name=names.get(group_id, "(deleted group)") if group_id else "(no group)",
            requests=int(requests or 0),
            total_tokens=int(tokens or 0),
            cost=Decimal(str(cost or 0)),
            estimated_requests=int(estimated or 0),
        )
        for group_id, requests, tokens, cost, estimated in rows
    ]
    return sorted(result, key=lambda row: row.cost, reverse=True)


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
