"""Admin: providers, the provider catalogue and provider plugins."""

from __future__ import annotations

import time
import uuid
from collections.abc import Sequence

from fastapi import APIRouter, Response, status
from sqlalchemy import (
    Row,
    delete,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError

from gateway import provider_credit
from gateway.admin_audit import (
    headers_snapshot,
    provider_view,
)
from gateway.byok import (
    CatalogueScopeDep,
    check_private_url,
    enforce_ceiling,
    refuse_my_prefix,
    require_headers,
    require_plugin,
)
from gateway.deps import (
    CatalogueDep,
    CatalogueStateDep,
    ProvidersDep,
    SecretsDep,
    SessionDep,
)
from gateway.errors import (
    BadRequestError,
)
from gateway.models import (
    BillingMode,
    Group,
    GroupModelAccess,
    ModelDef,
    ModelKind,
    ModelPrice,
    Provider,
    ProviderKind,
    UserModelAccess,
)
from gateway.pagination import Page, PageDep, count_of
from gateway.plugins import registry as plugin_registry
from gateway.providers import ProviderConfigurationError
from gateway.routers.admin_common import (
    BUILTIN_READER_KEPT,
    ConflictError,
    _byok_plugin_ok,
    _catalogue_entry_or_400,
    _catalogue_entry_response,
    _is_builtin_reader_provider,
    _load_provider,
    _model_counts,
    _provider_response,
    _store_api_key,
    _unpriced_count,
    _unpriced_counts,
)
from gateway.routers.admin_models import (
    _refuse_while_quota_rules,
)
from gateway.schemas import (
    CatalogueEntryResponse,
    ProviderCreateRequest,
    ProviderPluginResponse,
    ProviderResponse,
    ProviderTestResponse,
    ProviderUpdateRequest,
    SearchBackendDeleteResponse,
)

router = APIRouter(prefix="/api/admin", tags=["administration"])
me_router = APIRouter(prefix="/api/me", tags=["bring-your-own-key"])


@router.get("/provider-catalogue", response_model=list[CatalogueEntryResponse])
@me_router.get("/provider-catalogue", response_model=list[CatalogueEntryResponse])
async def list_provider_catalogue(
    scope: CatalogueScopeDep, catalogue: CatalogueDep, state: CatalogueStateDep
) -> list[CatalogueEntryResponse]:
    """The provider catalogue merged across built-in, file override, and console layers.

    Not paginated: a few dozen entries, never a listing that grows with use.
    """
    entries = catalogue.ordered()
    if scope.private:
        # Only the entries a member could actually add: language-model
        # providers. The rest are deployment infrastructure.
        entries = [entry for entry in entries if _byok_plugin_ok(entry.plugin)]
        return [_catalogue_entry_response(entry) for entry in entries]
    return [
        _catalogue_entry_response(
            entry,
            has_console_override=state.has_console_entry(entry.id),
            has_base_layer=state.has_base_entry(entry.id),
        )
        for entry in entries
    ]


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


@router.post("/providers/{provider_id}/mark-healthy", response_model=ProviderResponse)
async def mark_provider_healthy(
    provider_id: uuid.UUID,
    scope: CatalogueScopeDep,
    session: SessionDep,
    catalogue: CatalogueDep,
) -> ProviderResponse:
    """Clear a provider's "out of credit" mark by hand.

    The mark clears itself with the next successful request, but aliases only
    let one request through every few minutes, and a refusal the provider gave
    for one route (a model that needs its own subscription, say) can mark a
    provider whose account has credit. This puts it back in rotation at once.
    If it really is empty, the next refusal marks it again.
    """
    provider = await _load_provider(session, provider_id, scope)
    if provider.out_of_credit_at is not None:
        scope.audit(
            session,
            "provider.mark_healthy",
            "provider",
            provider.id,
            provider.name,
            before={"out_of_credit_at": provider.out_of_credit_at.isoformat()},
            after={"out_of_credit_at": None},
        )
        # Commits, and the audit row with it.
        await provider_credit.clear(session, provider.id)
        await session.refresh(provider)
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
    groups that searched with one of those tiers are switched to Off (named in
    the response, so the console can say so rather than letting the
    administrator discover it as a 404 later, and recorded in the audit log),
    and the provider row goes last. Historical spend stays readable the way a model delete leaves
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
    await _refuse_while_quota_rules(
        session, provider_id=provider_id, what="provider", private=scope.private
    )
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
    pointed: Sequence[Row[tuple[uuid.UUID, str, str]]] = []
    if tier_ids:
        pointed = (
            await session.execute(
                select(Group.id, Group.name, ModelDef.name)
                .join(ModelDef, ModelDef.id == Group.search_model_id)
                .where(Group.search_model_id.in_(tier_ids))
            )
        ).all()
    cleared = sorted(name for (_group_id, name, _backend) in pointed)

    # The cascade, in one transaction: the groups' choice first (it names a tier that is
    # about to stop existing), then the tiers' children, then the tiers, then
    # the backend. Any failure rolls the whole thing back — a deletion that
    # cleared the choice but kept the backend would be its own half-deleted
    # state, the exact shape this route exists to prevent.
    if pointed:
        await session.execute(
            update(Group)
            .where(Group.id.in_([group_id for (group_id, _name, _backend) in pointed]))
            .values(search_model_id=None)
        )
        for group_id, group_name, backend_name in pointed:
            scope.audit(
                session,
                "group.update",
                "group",
                group_id,
                group_name,
                before={"search_backend": backend_name},
                after={"search_backend": None},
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
