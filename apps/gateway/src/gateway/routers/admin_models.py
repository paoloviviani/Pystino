"""Admin: models, discovery and import, probes, prices and search prices."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from decimal import Decimal
from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Request, status
from sqlalchemy import (
    ColumnElement,
    delete,
    select,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from gateway.accounting.cost import select_price
from gateway.accounting.search_price import load_search_prices, select_search_price
from gateway.admin_audit import (
    model_view,
    price_view,
    record_audit,
    search_price_view,
)
from gateway.byok import (
    MAX_PRIVATE_MODELS,
    MODEL_KINDS,
    CatalogueScope,
    CatalogueScopeDep,
    enforce_ceiling,
    require_model_kind,
)
from gateway.catalogue import Catalogue, CatalogueEntry, reads_generic_list
from gateway.config import (
    Settings,
)
from gateway.deps import (
    AdminUserDep,
    ByokHttpDep,
    CatalogueDep,
    ControlHttpDep,
    ProvidersDep,
    SecretsDep,
    SessionDep,
    SettingsDep,
)
from gateway.errors import (
    BadRequestError,
    UpstreamUnavailableError,
)
from gateway.fx import FXService
from gateway.model_listing import RewrittenListing, rewrite_listing
from gateway.model_status import ModelStatus, model_status, price_fits_kind
from gateway.models import (
    BillingMode,
    GroupModelAccess,
    LimitRule,
    ModelDef,
    ModelKind,
    ModelPrice,
    ModelRouteTarget,
    PriceSource,
    Provider,
    ProviderKind,
    SearchPrice,
    UserModelAccess,
)
from gateway.pagination import Page, PageDep
from gateway.plugins import registry as plugin_registry
from gateway.plugins.search import SearchModelOffer
from gateway.pricing import (
    ANONYMOUS_UNPARSABLE,
    LITELLM_CATALOGUE_URL,
    CataloguePrice,
    CatalogueUnavailable,
    aliases_by_id,
    default_features,
    facts_by_id,
    fetch_catalogue,
    fetch_models_dev,
    highest_public_prices,
    is_pystino_listing,
    kinds_by_id,
    limits_by_id,
    parse_catalogue,
    parse_litellm_catalogue,
    parse_models_dev_catalogue,
    parse_openrouter_catalogue,
    pystino_extras_by_id,
    with_listing_facts,
    with_token_factor,
)
from gateway.pricing import (
    # Aliased: the two routes below take a `fill_missing_prices` query parameter,
    # and a function of the same name in the module scope would read as if the
    # parameter were calling itself.
    fill_missing_prices as fill_prices_from_community,
)
from gateway.providers import ProviderConfigurationError
from gateway.routers.admin_common import (
    BUILTIN_READER_KEPT,
    ConflictError,
    _grants_by_model,
    _is_builtin_reader_provider,
    _load_model,
    _load_provider,
    _matches,
    _model_response,
    _plugin_is_self_hosted,
    _price_response,
    _refuse_while_searched_with,
    _require_decision_provider,
    _user_grants_by_model,
    logger,
)
from gateway.schemas import (
    AliasPointer,
    CatalogueDiscoveryResponse,
    CatalogueDriftRow,
    DiscoveredModel,
    ManualImportPrice,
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
    PriceCreateRequest,
    PriceRefreshItem,
    PriceRefreshRates,
    PriceRefreshRequest,
    PriceRefreshResponse,
    PriceResponse,
    SearchPriceCreateRequest,
    SearchPriceResponse,
)
from gateway.secrets import SecretBox
from gateway.server_probe import ModelProbe, ServerProbe, probe_server
from gateway.types import utcnow

router = APIRouter(prefix="/api/admin", tags=["administration"])
me_router = APIRouter(prefix="/api/me", tags=["bring-your-own-key"])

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
                    cost_reported=_cost_is_reported(model.provider, model.kind),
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
    private: bool = False,
) -> None:
    """409 naming the quota rules that name this model, these models or this provider.

    ``limit_rules`` references both with ON DELETE RESTRICT; this is the readable
    answer ahead of the database's. It runs for search backends too: the console
    never offers one, but a provider re-kinded to search (or a model repointed
    onto a backend) can still carry a rule, and the total delete must not hit
    the FK.

    *private* is a user deleting their own (BYOK) row: only their own quotas can
    name it, and those are not under the administrators' Quotas page. One on a
    revoked key has no button left, so the message says what removes it. One an
    administrator switched off limits nothing, and one on the user themselves is
    not shown to them, so it goes with the row instead of blocking it.
    """
    if model_ids is not None:
        condition: ColumnElement[bool] = LimitRule.model_id.in_(model_ids)
    elif model_id is not None:
        condition = LimitRule.model_id == model_id
    else:
        condition = LimitRule.provider_id == provider_id
    if private:
        await session.execute(delete(LimitRule).where(condition, LimitRule.is_active.is_(False)))
    names = (
        (await session.execute(select(LimitRule.name).where(condition).order_by(LimitRule.name)))
        .scalars()
        .all()
    )
    if names:
        listed = ", ".join(repr(name or "(unnamed)") for name in names)
        if private:
            raise ConflictError(
                f"Your quota(s) {listed} limit this {what}. Delete them on the Quotas page before "
                f"deleting the {what}. A quota on an API key is under that key's Quotas, and "
                "is deleted with the key."
            )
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
    await _refuse_while_searched_with(session, model_id)
    # A quota rule that names the model is a cost cap: deleting the model would
    # remove it (or, were the column nulled, widen it to all usage). Name the
    # rules instead, so the administrator deletes or changes them first.
    await _refuse_while_quota_rules(session, model_id=model_id, what="model", private=scope.private)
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
    aliases: Mapping[str, Sequence[str]] | None = None,
) -> list[CataloguePrice]:
    """Prices from the catalogue entry's hints, for models listed and unpriced.

    A model with no hint under its own id takes the one of an alias the listing
    gives it (``mistral-large-latest`` is ``mistral-large-4-0``), if all its
    aliases that have one agree on the rates.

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
            found = [
                other
                for alias in (aliases or {}).get(model_id, ())
                if (other := entry.price_hint_for(alias, today)) is not None
            ]
            rates = {replace(other, model="", effective_from=today) for other in found}
            hint = found[0] if len(rates) == 1 else None
        if hint is None:
            continue
        known = dict((facts or {}).get(model_id) or {})
        kind = known.get("kind") or ModelKind.CHAT
        units = (*_KIND_RATES.get(kind, ()), *_KIND_ALTERNATIVE_RATES.get(kind, ()))
        if units and all(getattr(hint, unit) is None for unit in units):
            # A page rate on a chat model: nothing on that route is metered in
            # pages, so it would import as free. Where the listing says it is
            # chat, no price; where it says nothing (chat is only the default),
            # the unit says what the model is.
            metered = next((k for u, k in _KIND_OF_UNIT if getattr(hint, u) is not None), None)
            if known.get("output_modalities") or metered is None:
                continue
            known["kind"] = metered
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
                per_mchar=hint.per_mchar,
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
                # Only speech is metered on characters; on any other kind a
                # zero here would be a rate the model cannot have.
                "per_mchar": (
                    Decimal(0)
                    if (facts.get(model_id) or {}).get("kind") is ModelKind.SPEECH
                    else None
                ),
                "per_image": Decimal(0),
                "per_extra_megapixel": Decimal(0),
                "currency": currency,
                **(facts.get(model_id) or {}),
            }
        )
        for model_id in unpriced
        if model_id not in ANONYMOUS_UNPARSABLE
    ]


def _rewritten(payload: Any, provider: Provider, entry: CatalogueEntry | None) -> RewrittenListing:
    """The fetched list as the provider's catalogue entry says to read it.

    ``model_list`` is refused at load for a type with its own list, but a row's
    type can differ from its entry's, so it is judged again here.
    """
    return rewrite_listing(
        payload,
        entry,
        model_list=reads_generic_list(provider.plugin),
        prices=not plugin_registry.is_self_hosted(provider.plugin),
    )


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


#: Which public price list fills the gaps; ``both`` takes the higher price.
PublicSource = Literal["both", "litellm", "models_dev"]
_PUBLIC_LISTS = {"litellm": "LiteLLM", "models_dev": "models.dev"}


class _UnknownTagError(CatalogueUnavailable):
    """models.dev was read and has no provider of the name this one is given."""


def _models_dev_rows(
    payload: Any,
    tag: str,
    named: bool,
    facts: Mapping[str, Mapping[str, Any]],
    rejected: set[str],
) -> list[CataloguePrice]:
    """models.dev's prices for *tag*. A type's own name it has no entry for is
    not an error; an entry the file names, or a file that is not a list, is."""
    is_list = isinstance(payload, dict) and any(
        isinstance(other, dict) and isinstance(other.get("models"), dict)
        for other in payload.values()
    )
    if is_list and tag not in payload:
        if not named:
            return []
        raise _UnknownTagError(f"models.dev has no provider {tag!r}")
    return parse_models_dev_catalogue(payload, tag, facts, rejected)


def _litellm_rows(payload: Any, tag: str | None) -> list[CataloguePrice]:
    """LiteLLM's prices under *tag*. An answer that is not its file is an error,
    not a list with no price for anything."""
    entries = payload.values() if isinstance(payload, dict) else ()
    if not any(isinstance(e, dict) and "litellm_provider" in e for e in entries):
        raise CatalogueUnavailable(f"{LITELLM_CATALOGUE_URL} is not LiteLLM's price file")
    return parse_litellm_catalogue(payload, providers=[tag] if tag else None)[0]


async def _public_prices(
    http: Any,
    provider: Provider,
    entry: CatalogueEntry | None,
    unpriced: Sequence[str],
    facts: Mapping[str, Mapping[str, Any]],
    source: PublicSource,
    warnings: list[str] | None,
) -> tuple[list[CataloguePrice], dict[str, list[str]]]:
    """What the public price lists say about the models left unpriced.

    Each list is read under the entry's name for the provider, else the type's;
    models.dev is not read under the type's name for ``generic`` or a server of
    one's own. A row that is free (0 and 0) is no price: the lists file local
    models as free under the names of hosted services. A list that cannot be
    read is named in *warnings* and nothing is filled: with "both", the other
    alone could be lower than what was previewed.
    """
    plugin = plugin_registry.resolve(provider.plugin)
    names_of = getattr(plugin, "public_price_names", None)
    wanted = {
        model_id: names_of(model_id) if callable(names_of) else (model_id,)
        for model_id in unpriced
        if model_id not in ANONYMOUS_UNPARSABLE
    }
    own_tag = (entry.models_dev_tag if entry is not None else None) or getattr(
        plugin, "models_dev_tag", None
    )
    type_tag = (
        None
        if provider.plugin in (None, "generic") or plugin_registry.is_self_hosted(provider.plugin)
        else provider.plugin
    )

    lists: dict[str, list[CataloguePrice]] = {}
    failed: dict[str, CatalogueUnavailable] = {}
    rejected: set[str] = set()
    for name in _PUBLIC_LISTS:
        if source not in ("both", name) or (name == "models_dev" and not (own_tag or type_tag)):
            continue
        try:
            if name == "litellm":
                tag = (
                    (entry.price_file_tag if entry is not None else None)
                    or getattr(plugin, "price_file_tag", None)
                    or provider.plugin
                )
                rows = _litellm_rows(await fetch_catalogue(http, LITELLM_CATALOGUE_URL, None), tag)
            else:
                rows = _models_dev_rows(
                    await fetch_models_dev(http),
                    own_tag or type_tag or "",
                    own_tag is not None,
                    facts,
                    rejected,
                )
        except CatalogueUnavailable as exc:
            failed[name] = exc
            continue
        priced = {r.model_id: r for r in rows if r.input_per_mtok or r.output_per_mtok}
        lists[name] = with_listing_facts(
            [
                replace(priced[other], model_id=model_id)
                for model_id, others in wanted.items()
                for other in others
                if other in priced
            ],
            facts,
        )

    for name, error in failed.items():
        label = _PUBLIC_LISTS[name]
        if warnings is None:
            continue
        other = next(n for key, n in _PUBLIC_LISTS.items() if key != name)
        if isinstance(error, _UnknownTagError):
            alone = f", or choose {other} alone" if source == "both" else ""
            warnings.append(
                f"{error}: check models_dev_tag in the provider's catalogue entry{alone}, or "
                "type the price."
            )
        elif source == "both" and lists:
            warnings.append(
                f"{label} could not be read ({error}), so the higher of the two prices cannot "
                f"be checked and no price is filled. Try again, choose {other} alone, or type "
                "the price."
            )
        else:
            warnings.append(
                f"Prices from {label} could not be read ({error}). Try again, choose another "
                "source, or type the price."
            )
    # One list alone could be lower than the two together, and what was
    # previewed: with "both", it is both or nothing. What models.dev rejects is
    # not priced from LiteLLM alone either.
    if failed:
        return [], {}
    refused = {m for m, others in wanted.items() if rejected.intersection(others)}
    return highest_public_prices(
        {name: [r for r in rows if r.model_id not in refused] for name, rows in lists.items()}
    )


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
    use_hints: bool = True,
    currency: str = "EUR",
    public_source: PublicSource = "both",
    price_lists: dict[str, list[str]] | None = None,
    warnings: list[str] | None = None,
    listing_warnings: list[str] | None = None,
) -> tuple[
    dict[str, CataloguePrice],
    list[str],
    dict[str, str],
    dict[str, ModelKind],
    dict[str, tuple[int | None, int | None]],
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
]:
    """The provider's catalogue, optionally with public prices in the gaps.

    Returns ``(prices by upstream id, unpriced ids, {id filled: "hint" or
    "community"}, kinds, limits, facts, extras)``. ``facts`` is what each entry
    says besides a price (modalities, features, kind, limits) and ``extras`` the
    Pystino-only metadata of a Pystino upstream, or the reasoning efforts a plugin
    (``catalogue_carries_efforts``) or the catalogue entry knows; empty for any
    other. A listing with no prices — another Pystino's — would otherwise lose
    all of it.

    *entry* rewrites the list before it is read (``model_list``, ``models``) and
    names the provider in the public price lists. ``use_hints`` off leaves its
    ``prices`` out, which is what a price refresh wants.

    A catalogue price hint is tried before the public lists, and only when
    ``fill_missing`` is set or the plugin says ``price_hints_always``.
    ``public_source`` chooses the lists; ``price_lists`` is filled with which of
    them priced each model. What a plugin could not read of the list itself
    (Ollama Cloud's second list) goes to ``listing_warnings``.

    The provider's list is read because the operator asked, so its failure is an
    error. A public list that cannot be read is named in ``warnings``: ticking
    the fill and silently getting the unpriced rows back would look identical to
    a list that has no price.
    """
    # A plugin that *is* the thing being served knows what it offers, and
    # asking the network would mean asking a service with no such endpoint.
    # Pressing Discover on the local extractor used to answer "could not fetch
    # http://extractor:8080/models: 404" — an error naming a URL the operator
    # never typed, for a provider that cannot fail in that way.
    plugin = plugin_registry.resolve(provider.plugin)
    payload = plugin.builtin_catalogue()
    fetcher = getattr(plugin, "fetch_catalogue", None)
    if payload is None:
        # A plugin whose counterparty lists models its own way (Anthropic:
        # x-api-key, paginated) fetches for itself; every other uses the
        # generic bearer fetch.
        try:
            payload = (
                await fetcher(http, catalogue_url, api_key)
                if callable(fetcher)
                else await fetch_catalogue(http, catalogue_url, api_key)
            )
        except CatalogueUnavailable as exc:
            raise UpstreamUnavailableError(f"Could not read the provider catalogue: {exc}") from exc

    # What a plugin's own fetch could not read (Ollama's second list).
    if listing_warnings is not None and callable(fetcher) and isinstance(payload, dict):
        listing_warnings.extend(payload.get("gateway_warnings") or [])

    listing = _rewritten(payload, provider, entry)
    payload = listing.payload

    published, unpriced = _catalogue_parser(provider)(payload)

    filled: dict[str, str] = {}
    if getattr(plugin, "self_hosted", False) and unpriced:
        # A server the administrator runs has no price list and nothing to charge:
        # its models import at zero rather than being refused as unpriced.
        free = _free_prices(unpriced, facts_by_id(payload), currency)
        published = [*published, *free]
        filled.update({price.model_id: PriceSource.SELF_HOSTED_DEFAULT.value for price in free})
        unpriced = [u for u in unpriced if u not in filled]
    # Hints and the community file are list prices; an endpoint may charge a
    # multiple of them (Mistral's regional ones).
    factor_of = getattr(plugin, "token_price_factor", None)
    token_factor = factor_of(provider.base_url) if callable(factor_of) else Decimal(1)
    # A counterparty with no price API (Anthropic, Mistral) has its dated hints applied
    # without the operator asking; the community file still needs the tick.
    hints_wanted = fill_missing or bool(getattr(plugin, "price_hints_always", False))
    if use_hints and hints_wanted and entry is not None and unpriced:
        # The catalogue's dated hints come before the public lists: they are
        # the operator's (or the release's) own statement about this provider,
        # and only for a model the provider listed and left unpriced, exactly
        # as with those lists. They count as filled, so the console and the
        # price row say the figure did not come from the provider.
        hinted = with_token_factor(
            _fill_from_hints(
                entry, published, unpriced, facts_by_id(payload), aliases_by_id(payload)
            ),
            token_factor,
        )
        published = [*published, *hinted]
        filled.update({h.model_id: "hint" for h in hinted})
        unpriced = [u for u in unpriced if u not in filled]
    if fill_missing and unpriced:
        public, supplied = await _public_prices(
            http, provider, entry, unpriced, facts_by_id(payload), public_source, warnings
        )
        prices, unpriced, from_public = fill_prices_from_community(
            published, unpriced, with_token_factor(public, token_factor)
        )
        filled.update(dict.fromkeys(from_public, "community"))
        if price_lists is not None:
            price_lists.update({model_id: supplied[model_id] for model_id in from_public})
    else:
        prices = list(published)

    extras = (
        pystino_extras_by_id(payload)
        if getattr(plugin, "carries_model_metadata", False)
        or getattr(plugin, "catalogue_carries_efforts", False)
        or is_pystino_listing(payload)
        else {}
    )
    for model_id, efforts in listing.reasoning_efforts.items():
        # None, not []: an empty list means "unknown" on a model.
        extras.setdefault(model_id, {})["reasoning_efforts"] = efforts or None

    return (
        {price.model_id: price for price in prices},
        unpriced,
        filled,
        kinds_by_id(payload),
        limits_by_id(payload),
        facts_by_id(payload),
        extras,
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
    public_source: PublicSource = "both",
) -> CatalogueDiscoveryResponse:
    """Compare the provider's catalogue with ours.

    Nothing is created. The catalogue stays an allowlist an administrator curates
    — auto-adopting whatever a provider publishes would let their release notes
    silently change what users can spend money on. What this removes is the
    tedium of finding out *what* is on offer.

    Reports drift in both directions. Models we serve that the provider no longer
    offers are the more dangerous half: they keep appearing in ``/v1/models`` and
    fail only when someone calls them.

    ``fill_missing_prices`` consults the public price lists (LiteLLM's,
    models.dev or both, by ``public_source``) for models the provider listed and
    left unpriced (ADR 0053). Every row says who supplied its figures, because an
    operator adopting them is entitled to know that before clicking Import, not afterwards.
    """
    provider, catalogue_url, api_key = await _catalogue_source(
        session, secrets, provider_id, url, scope
    )
    # A private provider's catalogue is read through the guarded client, after
    # the network guard has judged its host: the URL is the member's.
    http = await _catalogue_http(scope, provider, providers, control_http, byok_http)
    if _offers_search_models(provider):
        return await _discover_search_models(session, http, provider, api_key)
    price_lists: dict[str, list[str]] = {}
    price_warnings: list[str] = []
    listing_warnings: list[str] = []
    by_upstream, unpriced, filled, kinds, limits, facts, extras = await _catalogue_with_prices(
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
        public_source=public_source,
        price_lists=price_lists,
        warnings=price_warnings,
        listing_warnings=listing_warnings,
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
                per_mchar=price.per_mchar,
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
                max_input_tokens=(extras.get(upstream_id) or {}).get("max_input_tokens"),
                kind=price.kind.value,
                input_modalities=list(price.input_modalities),
                output_modalities=list(price.output_modalities),
                supported_features=default_features(
                    price.input_modalities, price.supported_features
                ),
                blocked_reason=None,
                price_source=filled.get(upstream_id, "provider"),
                price_lists=price_lists.get(upstream_id, []),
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
        known = facts.get(upstream_id) or {}
        prices_optional = _price_is_optional(provider.plugin, kind)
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
                input_modalities=list(known.get("input_modalities") or ())
                or (["text"] if kind == ModelKind.SEARCH else []),
                output_modalities=list(known.get("output_modalities") or ())
                or (["text"] if kind == ModelKind.SEARCH else []),
                supported_features=default_features(
                    known.get("input_modalities") or (), known.get("supported_features") or ()
                ),
                max_input_tokens=(extras.get(upstream_id) or {}).get("max_input_tokens"),
                blocked_reason=None
                if kind == ModelKind.SEARCH or prices_optional
                # The console offers a price field on the row itself, so the
                # reason must not send anyone round to the fill checkbox or
                # the add-model form as if they were the only ways in — the
                # figure the provider withholds can be typed here.
                else (
                    "the provider publishes no price: enter one to import it"
                    if not fill_missing_prices
                    else "the public price lists could not be checked: try again, or enter "
                    "a price to import it"
                    if price_warnings
                    else (
                        "neither the provider nor the public price lists give a "
                        "price: enter one to import it"
                    )
                ),
                # "reported": no price is needed, the other gateway's charge is the
                # cost (the console says so on the row).
                price_source="reported" if prices_optional and kind != ModelKind.SEARCH else None,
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
        warnings=[
            *listing_warnings,
            *price_warnings,
            *(probe.warnings if probe is not None else ()),
        ],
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
    catalogue: CatalogueDep,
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
    plugin = plugin_registry.resolve(model.provider.plugin)
    if not getattr(plugin, "self_hosted", False):
        # Another Pystino, by plugin or (a provider seeded from the environment
        # names none) by what its listing says it is.
        return await _resync_from_pystino(
            model,
            upstream_model,
            scope,
            session,
            secrets,
            control_http,
            byok_http,
            providers,
            catalogue.get(model.provider.catalogue_id),
        )
    if model.kind is not ModelKind.CHAT:
        raise BadRequestError("Only chat models can be probed.")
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


_NOT_PROBEABLE = (
    "Only a self-hosted server (vLLM, SGLang, llama.cpp) or another Pystino gateway can be probed."
)


async def _resync_from_pystino(
    model: ModelDef,
    upstream_model: str,
    scope: CatalogueScope,
    session: SessionDep,
    secrets: SecretBox,
    control_http: Any,
    byok_http: Any,
    providers: Any,
    entry: CatalogueEntry | None,
) -> ModelProbeResponse:
    """What another Pystino now says about a model, proposed against what we hold.

    The re-sync half of discovery: discovery lists only models not yet imported,
    so a change made upstream (a larger context window, a new feature, another
    reasoning default) would otherwise never reach an existing model. Writes
    nothing; the console fills the form and the administrator saves. The upstream
    is the authority here, so a value is proposed whenever it differs, not only
    where ours is empty (contrast the self-hosted probe). Features are only
    ever added: an administrator may have switched one on that a listing does
    not mention.
    """
    if model.provider_id is None:
        raise BadRequestError("An alias is not served by a server of its own.")
    provider, catalogue_url, api_key = await _catalogue_source(
        session, secrets, model.provider_id, None, scope
    )
    http = await _catalogue_http(scope, provider, providers, control_http, byok_http)
    try:
        listing = await fetch_catalogue(http, catalogue_url, api_key)
    except CatalogueUnavailable as exc:
        if not getattr(plugin_registry.resolve(provider.plugin), "carries_model_metadata", False):
            # An ordinary provider that cannot be read is simply not a server
            # this can probe; say that, not "unavailable".
            raise BadRequestError(_NOT_PROBEABLE, code="not_self_hosted") from exc
        raise UpstreamUnavailableError(f"Could not read the gateway's model list: {exc}") from exc
    if not (
        getattr(plugin_registry.resolve(provider.plugin), "carries_model_metadata", False)
        or is_pystino_listing(listing)
    ):
        raise BadRequestError(_NOT_PROBEABLE, code="not_self_hosted")
    rewritten = _rewritten(listing, provider, entry)
    listing = rewritten.payload
    facts = facts_by_id(listing).get(upstream_model)
    if facts is None:
        raise UpstreamUnavailableError(
            f"The other gateway no longer lists {upstream_model!r} (or not to this key)."
        )
    extras = pystino_extras_by_id(listing).get(upstream_model) or {}
    if (efforts := rewritten.reasoning_efforts.get(upstream_model)) is not None:
        extras = {**extras, "reasoning_efforts": efforts or None}

    def changed(new: Any, current: Any) -> Any:
        return new if new is not None and new != current else None

    have = set(model.supported_features or [])
    inputs = list(facts.get("input_modalities") or ())
    return ModelProbeResponse(
        server="Pystino",
        reported_context_window=facts.get("context_window"),
        proposal=ModelProbeProposal(
            context_window=changed(facts.get("context_window"), model.context_window),
            max_output_tokens=changed(facts.get("max_output_tokens"), model.max_output_tokens),
            max_input_tokens=changed(extras.get("max_input_tokens"), model.max_input_tokens),
            default_reasoning_effort=changed(
                extras.get("default_reasoning_effort"), model.default_reasoning_effort
            ),
            reasoning_efforts=changed(extras.get("reasoning_efforts"), model.reasoning_efforts)
            or [],
            add_features=sorted(set(facts.get("supported_features") or ()) - have),
            input_modalities=inputs
            if inputs and inputs != list(model.input_modalities or [])
            else [],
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
    # newer ones); the check below accepts either, see `per_image`. By token it
    # needs both rates, as on the price form.
    ModelKind.IMAGE: ("input_per_mtok", "output_per_mtok"),
    ModelKind.OCR: ("per_page",),
    ModelKind.TRANSCRIPTION: ("per_minute",),
    # Speech is priced on the text sent to the synthesizer, per character (see
    # `per_mchar` below) or else per input token.
    ModelKind.SPEECH: ("input_per_mtok",),
    # Metered on input tokens, and a provider may quote an output rate (zero
    # on every decision model seen), so both are required: a rate of zero is
    # accepted, an absent one is not (ADR 0100).
    ModelKind.DECISION: ("input_per_mtok", "output_per_mtok"),
    # Input tokens only: a reranker emits scores, not text.
    ModelKind.RERANK: ("input_per_mtok",),
}


#: The rate that can stand in for the ones above.
_KIND_ALTERNATIVE_RATES: dict[ModelKind, tuple[str, ...]] = {
    ModelKind.IMAGE: ("per_image",),
    ModelKind.SPEECH: ("per_mchar",),
}


#: The kind a rate in this unit can only belong to.
_KIND_OF_UNIT: tuple[tuple[str, ModelKind], ...] = (
    ("per_page", ModelKind.OCR),
    ("per_minute", ModelKind.TRANSCRIPTION),
    ("per_mchar", ModelKind.SPEECH),
    ("per_image", ModelKind.IMAGE),
)


_RATE_PHRASES: dict[str, str] = {
    "input_per_mtok": "an input rate per million tokens",
    "output_per_mtok": "an output rate per million tokens",
    "per_page": "a rate per page",
    "per_minute": "a rate per minute of audio",
}


def _named_kind(kind: ModelKind) -> str:
    return f"{'an' if kind.value[0] in 'aeio' else 'a'} {kind.value}"


def _rates_to_enter(chosen: ModelKind) -> str:
    """The rates a typed price needs for *chosen*, worded for a refusal."""
    rates = " and ".join(
        _RATE_PHRASES[name]
        for name in _KIND_RATES.get(chosen, ("input_per_mtok", "output_per_mtok"))
    )
    if chosen is ModelKind.SPEECH:
        rates = f"a rate per million characters or {rates}"
    elif chosen is ModelKind.IMAGE:
        rates = f"a rate per image or {rates}"
    return rates


def _missing_price_rates(
    payload: PriceCreateRequest, kind: ModelKind, *, self_hosted: bool
) -> str | None:
    """The rates a price appended to a *kind* model still lacks, or None.

    The console's "Add price" form holds the same rule. It is looser than
    ``_manual_catalogue_price`` in one way: a transcription model may be priced
    on tokens alone (``gpt-4o-transcribe`` is billed that way). OCR is metered
    on pages only (``TokenCounts.from_ocr_usage``), so it needs the page rate
    whatever token rates are given: without one every request bills zero. On a
    self-hosted server zero is the true cost, so both token rates still do.

    A search model is priced by ``per_search`` alone; both token rates are
    still accepted, as they were before that.
    """
    given_in = payload.input_per_mtok is not None
    given_out = payload.output_per_mtok is not None
    tokens = [
        name
        for name, given in (("input_per_mtok", given_in), ("output_per_mtok", given_out))
        if not given
    ]

    if kind in (ModelKind.EMBEDDING, ModelKind.RERANK):
        return None if given_in else _RATE_PHRASES["input_per_mtok"]
    if kind is ModelKind.SEARCH:
        if payload.per_search is not None or not tokens:
            return None
        return "a rate per search"
    if kind is ModelKind.SPEECH:
        if given_in or payload.per_mchar is not None:
            return None
        return f"a rate per million characters or {_RATE_PHRASES['input_per_mtok']}"
    if kind is ModelKind.OCR:
        if payload.per_page is not None or (self_hosted and not tokens):
            return None
        if not self_hosted:
            return _RATE_PHRASES["per_page"]

    if not tokens:
        return None
    phrases = " and ".join(_RATE_PHRASES[name] for name in tokens)
    # Kinds with a unit of their own: that rate alone prices the model. One
    # token rate beside it is half a token price, so the other is missing.
    if kind is ModelKind.TRANSCRIPTION:
        own, has_own = _RATE_PHRASES["per_minute"], payload.per_minute is not None
    elif kind is ModelKind.OCR:
        own, has_own = _RATE_PHRASES["per_page"], payload.per_page is not None
    elif kind is ModelKind.IMAGE:
        own = "a rate per image"
        has_own = payload.per_image is not None or payload.per_image_by_size is not None
    else:
        return phrases
    if given_in or given_out:
        return phrases
    return None if has_own else f"{own}, or {phrases}"


def _misfit_reason(priced_for: ModelKind, chosen: ModelKind) -> str:
    """Why a priced row cannot be imported as *chosen* without a typed price."""
    return (
        f"the provider's price is for {_named_kind(priced_for)} model: enter "
        f"{_rates_to_enter(chosen)} to import it as {_named_kind(chosen)} model"
    )


def _price_is_optional(plugin_name: str | None, kind: ModelKind) -> bool:
    """Whether a model of *kind* on this plugin needs no price of its own.

    Another Pystino reports what it charged, except for speech: the reply is
    audio and carries no figure, so a speech model needs a typed price.
    """
    if not getattr(plugin_registry.resolve(plugin_name), "prices_optional", False):
        return False
    return kind is not ModelKind.SPEECH or plugin_registry.reports_speech_cost(plugin_name)


def _cost_is_reported(provider: Provider, kind: ModelKind) -> bool:
    """Whether this provider's models are billed from the cost it reports, with no price needed.

    Pass-through billing on a type that says a price is optional for it (another
    Pystino, whose reported charge is the cost): a typed price is the fallback.
    """
    return provider.billing_mode is BillingMode.PROVIDER_REPORTED and _price_is_optional(
        provider.plugin, kind
    )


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
    no_tokens = manual.input_per_mtok is None and manual.output_per_mtok is None
    if kind is ModelKind.IMAGE and manual.per_image is not None and no_tokens:
        missing = []
    if kind is ModelKind.SPEECH and manual.per_mchar is not None:
        missing = []
    if missing:
        phrases = " and ".join(_RATE_PHRASES[name] for name in missing)
        if kind is ModelKind.SPEECH:
            phrases = f"a rate per million characters or {phrases}"
        elif kind is ModelKind.IMAGE and no_tokens:
            phrases = f"a rate per image or {phrases}"
        return None, (
            f"{_named_kind(kind)} model needs {phrases}: the price entered by hand is missing them"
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
            per_mchar=manual.per_mchar,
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
    public_source: PublicSource = "both",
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

    ``fill_missing_prices`` and ``public_source`` must match what the operator
    was shown: the price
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
    entry = catalogue.get(provider.catalogue_id) or (
        catalogue.get(provider.plugin)
        if getattr(plugin_registry.resolve(provider.plugin), "price_hints_always", False)
        else None
    )
    price_warnings: list[str] = []
    listing_warnings: list[str] = []
    by_upstream, unpriced, filled, kinds, limits, facts, extras = await _catalogue_with_prices(
        http,
        provider,
        catalogue_url,
        api_key,
        fill_missing=fill_missing_prices,
        entry=entry,
        currency=settings.billing_currency.upper(),
        public_source=public_source,
        warnings=price_warnings,
        listing_warnings=listing_warnings,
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
        # The kind the administrator chose in the dialog, over what discovery
        # inferred. A decision model needs a provider that can serve one; that
        # is refused for this item alone, as on the model form.
        chosen_kind = ModelKind(item.kind) if item.kind is not None else None
        if chosen_kind is ModelKind.DECISION:
            try:
                _require_decision_provider(provider, name)
            except BadRequestError as exc:
                results.append(
                    ModelImportResult(
                        upstream_model=item.upstream_model,
                        name=name,
                        imported=False,
                        priced=False,
                        reason=str(exc),
                    )
                )
                continue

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

        # A price that cannot bill the chosen kind (token rates on what is now
        # a transcription model, see `price_fits_kind`) is set aside and the row
        # handled as if the provider had listed it unpriced. Only its rates and
        # source are dropped: what it says about the model itself (context
        # window, modalities, features) is held nowhere else for some sources.
        set_aside: CataloguePrice | None = None
        if (
            price is not None
            and chosen_kind is not None
            and chosen_kind is not price.kind
            and not price_fits_kind(
                chosen_kind,
                price,
                self_hosted=fill_source == PriceSource.SELF_HOSTED_DEFAULT.value
                or plugin_registry.is_self_hosted(provider.plugin),
            )
        ):
            set_aside, price, fill_source = price, None, None
        priced_for = set_aside.kind if set_aside is not None else None
        unpriced_here = set_aside is not None or item.upstream_model in listed_unpriced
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
        reported_only = False
        manual_set_aside: str | None = None
        if price is not None and price.currency != "" and item.manual_price is not None:
            manual_set_aside = "the price entered by hand was not used: " + (
                "the catalogue's price hint supplies one"
                if fill_source == "hint"
                else "this self-hosted server's models are free, which is the price recorded"
                if fill_source == PriceSource.SELF_HOSTED_DEFAULT.value
                else "a public price list supplies one"
                if from_community
                else "the provider publishes one"
            )

        if (
            item.manual_price is None
            and price is None
            and unpriced_here
            and _price_is_optional(
                provider.plugin,
                chosen_kind or kinds.get(item.upstream_model, ModelKind.CHAT),
            )
            and kinds.get(item.upstream_model, ModelKind.CHAT) is not ModelKind.SEARCH
        ):
            # Another gateway that reports what it charged: the model needs no
            # price here, its reported cost is the one billed. A candidate with
            # the kind and nothing else, and no price row is written.
            reported_only = True
            price = CataloguePrice(
                model_id=item.upstream_model,
                input_per_mtok=Decimal(0),
                output_per_mtok=Decimal(0),
                currency=settings.billing_currency.upper(),
                kind=kinds.get(item.upstream_model, ModelKind.CHAT),
            )

        if price is None or price.currency == "":
            # "Unpriced" is a statement about a model the provider *lists*. An
            # id the catalogue does not name at all is refused at any price: a
            # manual price is a figure for one of the listed-unpriced models,
            # not a licence to invent an upstream id, which would otherwise
            # come in with the chat default for a kind nobody declared.
            if price is None and not unpriced_here:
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
                    reason = "not offered by the provider"
                    if priced_for is not None and chosen_kind is not None:
                        reason = _misfit_reason(priced_for, chosen_kind)
                    elif chosen_kind is not None and getattr(
                        plugin_registry.resolve(provider.plugin), "prices_optional", False
                    ):
                        # Listed, and offered for import without a price, but
                        # not as this kind (speech).
                        reason = (
                            "the provider lists it without a price: enter "
                            f"{_rates_to_enter(chosen_kind)} to import it as "
                            f"{_named_kind(chosen_kind)} model"
                        )
                    elif fill_missing_prices and unpriced_here:
                        # Listed, so "not offered" would be wrong: say why there
                        # is no price.
                        reason = next(
                            iter(price_warnings),
                            "no price for it in the provider's list, the provider file "
                            "or the public price lists; type one to import it",
                        )
                    results.append(
                        ModelImportResult(
                            upstream_model=item.upstream_model,
                            name=name,
                            imported=False,
                            priced=False,
                            reason=reason,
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
            kind = chosen_kind or kinds.get(item.upstream_model, ModelKind.CHAT)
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
            if (chosen_kind or price.kind) not in MODEL_KINDS:
                results.append(
                    ModelImportResult(
                        upstream_model=item.upstream_model,
                        name=name,
                        imported=False,
                        priced=False,
                        reason=f"a {(chosen_kind or price.kind).value} model cannot be "
                        "added as your own",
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
        # What the listing says about the model besides a price. A price typed by
        # hand (or filled from a hint) has none of it on its candidate, so a
        # model imported that way arrived with no features, and a client then
        # refused tools for it. The price's own facts still come first.
        known = facts.get(item.upstream_model) or {}
        carried = extras.get(item.upstream_model) or {}
        # A price set aside for its unit still describes the model.
        described = (price, set_aside) if set_aside is not None else (price,)
        in_modalities = next(
            (p.input_modalities for p in described if p.input_modalities), ()
        ) or tuple(known.get("input_modalities") or ())
        out_modalities = next(
            (p.output_modalities for p in described if p.output_modalities), ()
        ) or tuple(known.get("output_modalities") or ())
        stated_features = next(
            (p.supported_features for p in described if p.supported_features), ()
        ) or tuple(known.get("supported_features") or ())
        stated_window = next((p.context_window for p in described if p.context_window), None)
        stated_max_output = next(
            (p.max_output_tokens for p in described if p.max_output_tokens), None
        )
        model = ModelDef(
            owner_kind="user" if scope.owner is not None else None,
            owner_id=scope.owner.id if scope.owner is not None else None,
            name=name,
            upstream_model=item.upstream_model,
            provider_id=provider.id,
            # A priced entry's own figures first; a manual-price import has none
            # on its candidate, so the listing's limits fill them. The operator's
            # `max_input_tokens` cap is deliberately left null.
            context_window=stated_window
            or limits.get(item.upstream_model, (None, None))[0]
            or (found.context_window if found is not None else None),
            max_output_tokens=stated_max_output or limits.get(item.upstream_model, (None, None))[1],
            # Only a Pystino upstream carries these (see `pystino_extras_by_id`),
            # and Mistral's plugin the reasoning efforts.
            display_name=carried.get("display_name"),
            description=carried.get("description"),
            max_input_tokens=carried.get("max_input_tokens"),
            default_reasoning_effort=carried.get("default_reasoning_effort"),
            reasoning_efforts=carried.get("reasoning_efforts"),
            # From the catalogue, so an imported embedding model lands on the
            # right route without anyone editing it afterwards (ADR 0028).
            kind=chosen_kind or price.kind,
            input_modalities=list(
                in_modalities or (found.input_modalities if found is not None else ())
            ),
            output_modalities=list(out_modalities),
            supported_features=default_features(
                in_modalities,
                (
                    *stated_features,
                    *(found.supported_features if found else ()),
                ),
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
        if not reported_only:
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
                per_mchar=price.per_mchar,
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
                priced=not reported_only,
                reason=manual_set_aside,
                price_source=(
                    "reported"
                    if reported_only
                    else (fill_source or ("manual" if manual_used else "provider"))
                ),
                warnings=[*listing_warnings, *(found.warnings if found is not None else ())],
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

    if missing := _missing_price_rates(payload, model.kind, self_hosted=self_hosted):
        raise BadRequestError(
            f"{_named_kind(model.kind).capitalize()} model needs {missing}.",
            code="price_rate_missing",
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
            payload.per_mchar,
        )
    )
    price = ModelPrice(
        id=uuid.uuid4(),
        model_id=model.id,
        # Zero only for a rate this kind does not need (checked above).
        input_per_mtok=payload.input_per_mtok if payload.input_per_mtok is not None else zero,
        output_per_mtok=payload.output_per_mtok if payload.output_per_mtok is not None else zero,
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
        per_mchar=unit(payload.per_mchar),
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


# -- refreshing prices from the provider ------------------------------------

_RATE_FIELDS = (
    "input_per_mtok",
    "output_per_mtok",
    "cache_read_per_mtok",
    "cache_write_per_mtok",
    "per_image",
    "per_extra_megapixel",
    "per_page",
    "per_minute",
    "per_mchar",
)


def _rates(price: Any) -> PriceRefreshRates:
    return PriceRefreshRates(
        **{field: getattr(price, field) for field in _RATE_FIELDS}, currency=price.currency
    )


def _same_rates(a: Any, b: Any, kind: ModelKind) -> bool:
    """Equal rates, comparing amounts as numbers (``2`` and ``2.00`` are one price).

    A kind that is not metered on characters reads a blank and a zero
    ``per_mchar`` as the same price.
    """

    def rate(price: Any, field: str) -> Any:
        value = getattr(price, field)
        if field == "per_mchar" and kind is not ModelKind.SPEECH:
            return value or None
        return value

    return a.currency == b.currency and all(
        rate(a, field) == rate(b, field) for field in _RATE_FIELDS
    )


async def _price_refresh_plan(
    session: AsyncSession,
    *,
    provider_id: uuid.UUID,
    scope: CatalogueScope,
    settings: Settings,
    secrets: SecretBox,
    control_http: Any,
    byok_http: Any,
    providers: Any,
    catalogue: Catalogue,
) -> list[tuple[ModelDef, ModelPrice | None, Any, str]]:
    """Compare each served model's price in force with what the provider publishes now.

    Reads only what the provider itself publishes: no community file, no
    catalogue hint, so a refreshed price is always the provider's own figure.
    The entry's ``model_list`` still applies: it is how that figure is read.
    Aliases and search tiers are not part of it.
    """
    provider, catalogue_url, api_key = await _catalogue_source(
        session, secrets, provider_id, None, scope
    )
    http = await _catalogue_http(scope, provider, providers, control_http, byok_http)
    by_upstream, unpriced_ids, _filled, *_ = await _catalogue_with_prices(
        http,
        provider,
        catalogue_url,
        api_key,
        fill_missing=False,
        entry=catalogue.get(provider.catalogue_id),
        use_hints=False,
        currency=settings.billing_currency.upper(),
    )
    models = (
        (
            await session.execute(
                select(ModelDef)
                .where(
                    ModelDef.provider_id == provider.id,
                    ModelDef.is_alias.is_(False),
                    ModelDef.kind != ModelKind.SEARCH,
                )
                .options(selectinload(ModelDef.prices))
                .order_by(ModelDef.name)
            )
        )
        .scalars()
        .all()
    )
    plan: list[tuple[ModelDef, ModelPrice | None, Any, str]] = []
    for model in models:
        current = select_price(list(model.prices))
        published = by_upstream.get(model.upstream_model or "")
        if published is None:
            plan.append((model, current, None, "not_listed"))
        elif current is None:
            plan.append((model, None, published, "changed"))
        elif _same_rates(current, published, model.kind):
            plan.append((model, current, published, "unchanged"))
        else:
            plan.append((model, current, published, "changed"))
    # Models the provider lists but leaves unpriced come back as not in
    # `by_upstream`; tell them apart from ones it dropped.
    unpriced = set(unpriced_ids)
    return [
        (m, c, p, "unpriced" if st == "not_listed" and m.upstream_model in unpriced else st)
        for m, c, p, st in plan
    ]


def _refresh_items(
    plan: list[tuple[ModelDef, ModelPrice | None, Any, str]],
) -> list[PriceRefreshItem]:
    return [
        PriceRefreshItem(
            model_id=model.id,
            name=model.name,
            upstream_model=model.upstream_model or "",
            status=status_,
            current=_rates(current) if current is not None else None,
            new=_rates(published) if published is not None else None,
        )
        for model, current, published, status_ in plan
    ]


@router.get("/providers/{provider_id}/price-refresh", response_model=PriceRefreshResponse)
async def preview_price_refresh(
    provider_id: uuid.UUID,
    scope: CatalogueScopeDep,
    session: SessionDep,
    settings: SettingsDep,
    secrets: SecretsDep,
    control_http: ControlHttpDep,
    byok_http: ByokHttpDep,
    providers: ProvidersDep,
    catalogue: CatalogueDep,
) -> PriceRefreshResponse:
    """What refreshing this provider's prices would change. Writes nothing."""
    plan = await _price_refresh_plan(
        session,
        provider_id=provider_id,
        scope=scope,
        settings=settings,
        secrets=secrets,
        control_http=control_http,
        byok_http=byok_http,
        providers=providers,
        catalogue=catalogue,
    )
    return PriceRefreshResponse(items=_refresh_items(plan))


@router.post("/providers/{provider_id}/price-refresh", response_model=PriceRefreshResponse)
async def apply_price_refresh(
    provider_id: uuid.UUID,
    payload: PriceRefreshRequest,
    scope: CatalogueScopeDep,
    session: SessionDep,
    settings: SettingsDep,
    secrets: SecretsDep,
    control_http: ControlHttpDep,
    byok_http: ByokHttpDep,
    providers: ProvidersDep,
    catalogue: CatalogueDep,
) -> PriceRefreshResponse:
    """Append the provider's current price for the chosen models, effective now.

    Prices are append-only and dated, so what was already recorded keeps the
    rate it was charged at. A model whose rate is unchanged, that the provider
    no longer lists, or that it lists without a price is left alone. Without
    ``model_ids`` every changed model is refreshed.
    """
    plan = await _price_refresh_plan(
        session,
        provider_id=provider_id,
        scope=scope,
        settings=settings,
        secrets=secrets,
        control_http=control_http,
        byok_http=byok_http,
        providers=providers,
        catalogue=catalogue,
    )
    wanted = set(payload.model_ids) if payload.model_ids is not None else None
    applied = 0
    for model, _current, published, status_ in plan:
        if status_ != "changed" or (wanted is not None and model.id not in wanted):
            continue
        new_price = ModelPrice(
            id=uuid.uuid4(),
            model_id=model.id,
            **{field: getattr(published, field) for field in _RATE_FIELDS},
            currency=published.currency,
            effective_from=utcnow(),
            source=PriceSource.CATALOGUE,
        )
        session.add(new_price)
        scope.audit(
            session, "price.create", "price", new_price.id, model.name, after=price_view(new_price)
        )
        applied += 1
    await session.commit()
    items = _refresh_items(plan)
    for item in items:
        if item.status == "changed" and (wanted is None or item.model_id in wanted):
            item.status = "unchanged"
            item.current = item.new
    return PriceRefreshResponse(items=items, applied=applied)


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
