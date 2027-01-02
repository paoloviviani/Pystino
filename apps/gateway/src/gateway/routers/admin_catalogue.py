"""Admin CRUD, validation, YAML import, and hot reload for the provider catalogue."""

from __future__ import annotations

from typing import Any

import yaml as pyyaml
from fastapi import APIRouter, status
from sqlalchemy import delete, select

from gateway.admin_audit import record_audit
from gateway.catalogue import (
    CatalogueEntry,
    CatalogueError,
    EntryPatch,
    entry_patch_to_yaml,
    entry_to_patch_dict,
    parse_entry_patch_dict,
    parse_yaml_entries,
    patch_to_stored_payload,
    validate_console_patch,
)
from gateway.catalogue_state import CatalogueState
from gateway.deps import AdminUserDep, CatalogueStateDep, SessionDep
from gateway.errors import BadRequestError
from gateway.models import Provider, ProviderCatalogueEntry
from gateway.routers.admin_common import (
    ConflictError,
    NotFoundError,
    _catalogue_entry_response,
)
from gateway.schemas import (
    CatalogueDeleteResponse,
    CatalogueEntryDetailResponse,
    CatalogueEntryResponse,
    CatalogueEntryWriteRequest,
    CatalogueImportResponse,
    CatalogueStatusResponse,
    CatalogueValidateRequest,
    CatalogueValidateResponse,
    CatalogueYamlImportRequest,
    LinkedProviderSummary,
)
from gateway.types import utcnow

router = APIRouter(prefix="/api/admin", tags=["administration"])


def _entry_response(entry: CatalogueEntry, state: CatalogueState) -> CatalogueEntryResponse:
    return _catalogue_entry_response(
        entry,
        has_console_override=state.has_console_entry(entry.id),
        has_base_layer=state.has_base_entry(entry.id),
    )


def _status_response(state: CatalogueState) -> CatalogueStatusResponse:
    return CatalogueStatusResponse(
        sources=list(state.catalogue.sources),
        entry_count=len(state.catalogue.entries),
        console_count=state.console_count,
        file_reload_error=state.file_reload_error,
        bad_rows=list(state.bad_rows),
    )


def _parse_single_write(
    payload: CatalogueEntryWriteRequest, *, expected_id: str | None = None
) -> EntryPatch:
    if (payload.entry is None) == (payload.yaml is None):
        raise BadRequestError("Give exactly one of 'entry' or 'yaml'.")
    try:
        if payload.yaml is not None:
            patches = parse_yaml_entries(payload.yaml, label="console")
            if len(patches) != 1:
                raise BadRequestError(
                    "Expected exactly one provider entry. Use /import-yaml for multiple entries."
                )
            patch = patches[0]
        else:
            assert payload.entry is not None
            raw = dict(payload.entry)
            if expected_id is not None and "id" not in raw:
                raw["id"] = expected_id
            patch = parse_entry_patch_dict(raw, label="console")
    except CatalogueError as exc:
        raise BadRequestError(str(exc), code="invalid_catalogue_entry") from exc

    if expected_id is not None and patch.id != expected_id:
        raise BadRequestError(
            f"Entry id {patch.id!r} does not match path id {expected_id!r}.",
            code="catalogue_id_mismatch",
        )
    return patch


async def _detail_response(
    session: SessionDep, state: CatalogueState, entry_id: str
) -> CatalogueEntryDetailResponse:
    entry = state.catalogue.get(entry_id)
    if entry is None:
        raise NotFoundError(f"No catalogue entry {entry_id!r}.")
    console_patch = state.console_payload_for(entry_id)
    yaml_payload = console_patch if console_patch is not None else entry_to_patch_dict(entry)
    rows = (
        await session.execute(
            select(Provider.id, Provider.name)
            .where(Provider.catalogue_id == entry_id, Provider.owner_id.is_(None))
            .order_by(Provider.name)
        )
    ).all()
    linked = [LinkedProviderSummary(id=r[0], name=r[1]) for r in rows]
    return CatalogueEntryDetailResponse(
        entry=_entry_response(entry, state),
        console_patch=console_patch,
        yaml=entry_patch_to_yaml(entry_id, yaml_payload),
        linked_provider_count=len(linked),
        linked_providers=linked,
    )


# NOTE: Static sub-paths MUST be declared before `/provider-catalogue/{entry_id}`.


@router.get("/provider-catalogue/status", response_model=CatalogueStatusResponse)
async def get_catalogue_status(
    _admin: AdminUserDep, state: CatalogueStateDep
) -> CatalogueStatusResponse:
    return _status_response(state)


@router.post("/provider-catalogue/reload", response_model=CatalogueStatusResponse)
async def reload_catalogue(
    _admin: AdminUserDep, state: CatalogueStateDep
) -> CatalogueStatusResponse:
    """Re-read ``providers.d`` files and DB rows immediately without restarting."""
    await state.refresh(force=True)
    return _status_response(state)


@router.post("/provider-catalogue/validate", response_model=CatalogueValidateResponse)
async def validate_catalogue(
    payload: CatalogueValidateRequest,
    _admin: AdminUserDep,
    state: CatalogueStateDep,
) -> CatalogueValidateResponse:
    """Dry-run validation of a structured entry or YAML document without saving."""
    if (payload.entry is None) == (payload.yaml is None):
        raise BadRequestError("Give exactly one of 'entry' or 'yaml'.")
    try:
        patches = (
            parse_yaml_entries(payload.yaml, label="console")
            if payload.yaml is not None
            else [parse_entry_patch_dict(payload.entry or {}, label="console")]
        )
    except CatalogueError as exc:
        return CatalogueValidateResponse(valid=False, errors=list(exc.errors))

    errors: list[str] = []
    entries: list[CatalogueEntryResponse] = []
    normalized_docs: list[dict[str, Any]] = []
    base = state.base_patches()
    for patch in patches:
        try:
            merged = validate_console_patch(base, patch)
        except CatalogueError as exc:
            errors.extend(exc.errors)
            continue
        entries.append(
            _catalogue_entry_response(
                merged,
                has_console_override=True,
                has_base_layer=state.has_base_entry(patch.id),
            )
        )
        normalized_docs.append({"id": patch.id, **patch_to_stored_payload(patch)})

    if errors:
        return CatalogueValidateResponse(valid=False, errors=errors)

    normalized_yaml = pyyaml.safe_dump(
        {"providers": normalized_docs}, sort_keys=False, allow_unicode=True
    )
    return CatalogueValidateResponse(
        valid=True,
        errors=[],
        entries=entries,
        normalized_yaml=normalized_yaml,
        patches=[{k: v for k, v in d.items() if k != "id"} for d in normalized_docs],
    )


@router.post("/provider-catalogue/import-yaml", response_model=CatalogueImportResponse)
async def import_catalogue_yaml(
    payload: CatalogueYamlImportRequest,
    admin: AdminUserDep,
    session: SessionDep,
    state: CatalogueStateDep,
) -> CatalogueImportResponse:
    """Import one or more entries from a ``providers.d``-format YAML document atomically."""
    try:
        patches = parse_yaml_entries(payload.yaml, label="import")
    except CatalogueError as exc:
        raise BadRequestError(str(exc), code="invalid_catalogue_entry") from exc

    base = state.base_patches()
    validation_errors: list[str] = []
    for patch in patches:
        try:
            validate_console_patch(base, patch)
        except CatalogueError as exc:
            validation_errors.extend(exc.errors)
    if validation_errors:
        raise BadRequestError("\n".join(validation_errors), code="invalid_catalogue_entry")

    existing_rows = {
        row.id: row
        for row in (
            await session.execute(
                select(ProviderCatalogueEntry).where(
                    ProviderCatalogueEntry.id.in_([p.id for p in patches])
                )
            )
        )
        .scalars()
        .all()
    }
    if not payload.overwrite and existing_rows:
        taken = ", ".join(sorted(existing_rows))
        raise ConflictError(
            f"Console catalogue entries already exist for: {taken}. "
            "Enable overwrite to replace them."
        )

    created: list[str] = []
    updated: list[str] = []
    now = utcnow()
    for patch in patches:
        stored = patch_to_stored_payload(patch)
        existing = existing_rows.get(patch.id)
        if existing is None:
            session.add(
                ProviderCatalogueEntry(
                    id=patch.id,
                    payload=stored,
                    created_by=admin.id,
                    updated_by=admin.id,
                    created_at=now,
                    updated_at=now,
                )
            )
            record_audit(
                session,
                admin,
                "provider_catalogue.create",
                "provider_catalogue",
                patch.id,
                patch.id,
                after=stored,
            )
            created.append(patch.id)
        else:
            before = dict(existing.payload or {})
            existing.payload = stored
            existing.updated_by = admin.id
            existing.updated_at = now
            record_audit(
                session,
                admin,
                "provider_catalogue.update",
                "provider_catalogue",
                patch.id,
                patch.id,
                before=before,
                after=stored,
            )
            updated.append(patch.id)

    await session.commit()
    await state.refresh(force=True)
    return CatalogueImportResponse(
        created=created,
        updated=updated,
        entries=[
            _entry_response(entry, state)
            for p in patches
            if (entry := state.catalogue.get(p.id)) is not None
        ],
    )


@router.get("/provider-catalogue/{entry_id}", response_model=CatalogueEntryDetailResponse)
async def get_catalogue_entry(
    entry_id: str,
    _admin: AdminUserDep,
    session: SessionDep,
    state: CatalogueStateDep,
) -> CatalogueEntryDetailResponse:
    return await _detail_response(session, state, entry_id)


@router.post(
    "/provider-catalogue",
    response_model=CatalogueEntryDetailResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_catalogue_entry(
    payload: CatalogueEntryWriteRequest,
    admin: AdminUserDep,
    session: SessionDep,
    state: CatalogueStateDep,
) -> CatalogueEntryDetailResponse:
    """Create a brand-new custom provider catalogue entry."""
    patch = _parse_single_write(payload)
    if state.has_base_entry(patch.id) or state.has_console_entry(patch.id):
        raise ConflictError(
            f"A catalogue entry with id {patch.id!r} already exists. Edit or override it instead."
        )
    if await session.get(ProviderCatalogueEntry, patch.id) is not None:
        raise ConflictError(f"A catalogue entry with id {patch.id!r} already exists.")

    try:
        validate_console_patch(state.base_patches(), patch)
    except CatalogueError as exc:
        raise BadRequestError(str(exc), code="invalid_catalogue_entry") from exc

    stored = patch_to_stored_payload(patch)
    now = utcnow()
    session.add(
        ProviderCatalogueEntry(
            id=patch.id,
            payload=stored,
            created_by=admin.id,
            updated_by=admin.id,
            created_at=now,
            updated_at=now,
        )
    )
    record_audit(
        session,
        admin,
        "provider_catalogue.create",
        "provider_catalogue",
        patch.id,
        patch.id,
        after=stored,
    )
    await session.commit()
    await state.refresh(force=True)
    return await _detail_response(session, state, patch.id)


@router.put("/provider-catalogue/{entry_id}", response_model=CatalogueEntryDetailResponse)
async def upsert_catalogue_entry(
    entry_id: str,
    payload: CatalogueEntryWriteRequest,
    admin: AdminUserDep,
    session: SessionDep,
    state: CatalogueStateDep,
) -> CatalogueEntryDetailResponse:
    """Update a custom entry, or create/update a console override on a built-in/file entry."""
    patch = _parse_single_write(payload, expected_id=entry_id)
    try:
        validate_console_patch(state.base_patches(), patch)
    except CatalogueError as exc:
        raise BadRequestError(str(exc), code="invalid_catalogue_entry") from exc

    stored = patch_to_stored_payload(patch)
    now = utcnow()
    existing = await session.get(ProviderCatalogueEntry, entry_id)
    if existing is None:
        session.add(
            ProviderCatalogueEntry(
                id=entry_id,
                payload=stored,
                created_by=admin.id,
                updated_by=admin.id,
                created_at=now,
                updated_at=now,
            )
        )
        record_audit(
            session,
            admin,
            "provider_catalogue.create",
            "provider_catalogue",
            entry_id,
            entry_id,
            after=stored,
        )
    else:
        before = dict(existing.payload or {})
        existing.payload = stored
        existing.updated_by = admin.id
        existing.updated_at = now
        record_audit(
            session,
            admin,
            "provider_catalogue.update",
            "provider_catalogue",
            entry_id,
            entry_id,
            before=before,
            after=stored,
        )

    await session.commit()
    await state.refresh(force=True)
    return await _detail_response(session, state, entry_id)


@router.delete("/provider-catalogue/{entry_id}", response_model=CatalogueDeleteResponse)
async def delete_catalogue_entry(
    entry_id: str,
    admin: AdminUserDep,
    session: SessionDep,
    state: CatalogueStateDep,
) -> CatalogueDeleteResponse:
    """Delete a console entry (or reset a built-in/file entry by removing its console override)."""
    existing = await session.get(ProviderCatalogueEntry, entry_id)
    if existing is None:
        if state.has_base_entry(entry_id):
            raise BadRequestError(
                f"{entry_id!r} is a built-in or file entry with no console override to remove.",
                code="cannot_delete_base_entry",
            )
        raise NotFoundError(f"No console catalogue entry {entry_id!r}.")

    before = dict(existing.payload or {})
    linked_count = len(
        (await session.execute(select(Provider.id).where(Provider.catalogue_id == entry_id))).all()
    )
    await session.execute(
        delete(ProviderCatalogueEntry).where(ProviderCatalogueEntry.id == entry_id)
    )
    record_audit(
        session,
        admin,
        "provider_catalogue.delete",
        "provider_catalogue",
        entry_id,
        entry_id,
        before=before,
    )
    await session.commit()
    await state.refresh(force=True)

    restored = state.catalogue.get(entry_id)
    return CatalogueDeleteResponse(
        deleted_id=entry_id,
        reverted_to_base=restored is not None,
        entry=_entry_response(restored, state) if restored is not None else None,
        affected_providers=linked_count,
    )
