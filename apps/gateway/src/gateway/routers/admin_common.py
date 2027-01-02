"""Shared by the admin section routers: the error types and the lookup and
response helpers more than one section uses.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from decimal import Decimal

from fastapi import Request, status
from sqlalchemy import (
    ColumnElement,
    Row,
    func,
    or_,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, selectinload

from gateway.accounting.cost import select_price
from gateway.byok import (
    CatalogueScope,
    require_plugin,
)
from gateway.catalogue import Catalogue, CatalogueEntry
from gateway.config import (
    Settings,
)
from gateway.deps import (
    SessionDep,
)
from gateway.errors import (
    BadRequestError,
    GatewayError,
)
from gateway.models import (
    Group,
    GroupModelAccess,
    ModelDef,
    ModelPrice,
    OIDCPolicyConfig,
    Provider,
    ProviderKind,
    User,
    UserModelAccess,
)
from gateway.plugins import registry as plugin_registry
from gateway.schemas import (
    AliasPointer,
    CatalogueEntryResponse,
    CatalogueModelFactsResponse,
    CatalogueModelListResponse,
    CatalogueOriginResponse,
    CataloguePriceHintResponse,
    CatalogueRetentionResponse,
    CatalogueSourceResponse,
    ModelAdminResponse,
    PriceResponse,
    ProviderResponse,
)
from gateway.secrets import SecretBox, SecretsUnavailableError, hint_for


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


logger = logging.getLogger("gateway.routers.admin")


#: The built-in extractor's provider and models are the deployment's own readers: always there.
BUILTIN_READER_KEPT = (
    "The built-in reader can't be removed; deactivate it or limit who may use it instead."
)


def _is_builtin_reader_provider(provider: Provider | None) -> bool:
    return provider is not None and (
        provider.kind == ProviderKind.INTERNAL or provider.plugin == "extractor"
    )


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


def _plugin_syncs_metadata(name: str | None) -> bool:
    """Whether the named plugin is another Pystino (its model metadata can be re-synced)."""
    try:
        return bool(getattr(plugin_registry.resolve(name), "carries_model_metadata", False))
    except plugin_registry.UnknownPluginError:
        return False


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
        per_mchar=price.per_mchar,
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
        provider_syncs_metadata=_plugin_syncs_metadata(model.provider.plugin),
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


def _catalogue_entry_response(
    entry: CatalogueEntry,
    *,
    has_console_override: bool = False,
    has_base_layer: bool = False,
) -> CatalogueEntryResponse:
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
                per_mchar=h.per_mchar,
            )
            for h in entry.prices
        ],
        origins=[
            CatalogueOriginResponse(field=name, layer=origin.layer, file=origin.file)
            for name, origin in sorted(entry.origins.items())
        ],
        model_list=(
            CatalogueModelListResponse(
                currency=entry.model_list.currency,
                price_per=entry.model_list.price_per,
                fields=dict(entry.model_list.fields),
                inputs=dict(entry.model_list.inputs),
                features=dict(entry.model_list.features),
            )
            if entry.model_list is not None
            else None
        ),
        models={
            model_id: CatalogueModelFactsResponse(
                kind=mf.kind,
                context_window=mf.context_window,
                max_output_tokens=mf.max_output_tokens,
                input_modalities=(
                    list(mf.input_modalities) if mf.input_modalities is not None else None
                ),
                features=list(mf.features) if mf.features is not None else None,
                reasoning_efforts=(
                    list(mf.reasoning_efforts) if mf.reasoning_efforts is not None else None
                ),
            )
            for model_id, mf in sorted(entry.models.items())
        },
        price_file_tag=entry.price_file_tag,
        models_dev_tag=entry.models_dev_tag,
        thinking_field=entry.thinking_field,
        has_console_override=has_console_override,
        has_base_layer=has_base_layer,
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


async def _latest_oidc_config(session: SessionDep) -> OIDCPolicyConfig | None:
    return (
        await session.execute(
            select(OIDCPolicyConfig).order_by(OIDCPolicyConfig.created_at.desc()).limit(1)
        )
    ).scalar_one_or_none()


async def _refuse_while_searched_with(session: AsyncSession, model_id: uuid.UUID) -> None:
    """Refuse to delete a model or alias a group searches with.

    The column is ON DELETE SET NULL, which would silently switch those groups'
    search off. Name them instead, so the administrator chooses again first.
    """
    pointed = (
        await session.execute(select(Group.name).where(Group.search_model_id == model_id))
    ).all()
    if pointed:
        names = ", ".join(sorted(f"{name!r}" for (name,) in pointed))
        raise ConflictError(
            f"Groups {names} search with this backend. Choose another backend or "
            "Off for them on Web search before deleting it.",
        )
