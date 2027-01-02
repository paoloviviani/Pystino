"""Tests for console-managed provider catalogue entries and zero-restart hot reload."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from conftest import Seeded
from fastapi import FastAPI
from gateway.catalogue import (
    CatalogueError,
    entry_patch_to_yaml,
    parse_entry_patch_dict,
    parse_yaml_entries,
    patch_to_stored_payload,
)
from gateway.catalogue_state import CatalogueState
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_admin import as_user, make_admin

# -- pure helpers --------------------------------------------------------------


def test_parse_entry_patch_dict_accepts_iso_dates_and_strict_types() -> None:
    patch = parse_entry_patch_dict(
        {
            "id": "acme-llm",
            "name": "Acme LLM",
            "plugin": "generic",
            "base_url": "https://api.acme.example/v1",
            "prices": {
                "acme-token-model": [
                    {
                        "effective_from": "2027-01-01",
                        "currency": "USD",
                        "input_per_mtok": "1.50",
                        "output_per_mtok": "3.00",
                    }
                ]
            },
        }
    )
    assert patch.id == "acme-llm"
    stored = patch_to_stored_payload(patch)
    assert "id" not in stored
    assert stored["name"] == "Acme LLM"
    rendered = entry_patch_to_yaml(patch.id, stored)
    assert "acme-llm" in rendered

    with pytest.raises(CatalogueError):
        parse_entry_patch_dict(
            {
                "id": "bad-type",
                "name": "Bad",
                "plugin": "generic",
                "models": {"m": {"context_window": "4096"}},
            }
        )


def test_parse_entry_patch_dict_scans_secrets_and_preserves_explicit_null() -> None:
    with pytest.raises(CatalogueError, match=r"secret|api_key"):
        parse_entry_patch_dict(
            {
                "id": "leaked",
                "name": "Leaked",
                "plugin": "generic",
                "api_key": "sk-secret",
            }
        )

    patch = parse_entry_patch_dict(
        {
            "id": "override-me",
            "region": None,
        }
    )
    stored = patch_to_stored_payload(patch)
    assert "region" in stored and stored["region"] is None
    assert "name" not in stored


def test_parse_yaml_entries_single_and_document() -> None:
    single = parse_yaml_entries(
        "id: single-llm\nname: Single LLM\nplugin: generic\nbase_url: https://s.example/v1\n"
    )
    assert [p.id for p in single] == ["single-llm"]

    multi = parse_yaml_entries(
        """
providers:
  - id: first-llm
    name: First
    plugin: generic
  - id: second-llm
    name: Second
    plugin: anthropic
"""
    )
    assert [p.id for p in multi] == ["first-llm", "second-llm"]

    with pytest.raises(CatalogueError, match="twice"):
        parse_yaml_entries(
            """
providers:
  - id: dup
    name: A
    plugin: generic
  - id: dup
    name: B
    plugin: generic
"""
        )


# -- CatalogueState hot reload -------------------------------------------------


async def test_catalogue_state_override_reload_fails_safely(tmp_path: Path) -> None:
    builtin = tmp_path / "builtin"
    override = tmp_path / "override"
    builtin.mkdir()
    override.mkdir()
    (builtin / "base.yaml").write_text(
        "providers:\n  - id: base-one\n    name: Base One\n    plugin: generic\n"
    )
    override_file = override / "extra.yaml"
    override_file.write_text(
        "providers:\n  - id: file-one\n    name: File One\n    plugin: generic\n"
    )

    swapped: list[int] = []
    state = CatalogueState(
        builtin_dir=builtin,
        override_dir=override,
        on_change=lambda cat: swapped.append(len(cat.entries)),
    )
    state.load_files_initial()
    assert state.catalogue.get("base-one") is not None
    assert state.catalogue.get("file-one") is not None

    # Corrupt the override file: runtime reload keeps the previous good layer.
    override_file.write_text("providers: [not valid: yaml: : :")
    await state.refresh(force=True)
    assert state.file_reload_error is not None
    assert state.catalogue.get("file-one") is not None

    # Fix it and add a new entry: reload clears the error and picks up the new entry.
    override_file.write_text(
        "providers:\n"
        "  - id: file-one\n    name: File One Updated\n    plugin: generic\n"
        "  - id: file-two\n    name: File Two\n    plugin: generic\n"
    )
    await state.refresh(force=True)
    assert state.file_reload_error is None
    assert state.catalogue.get("file-one") is not None
    assert state.catalogue.get("file-one").name == "File One Updated"
    assert state.catalogue.get("file-two") is not None


async def test_catalogue_state_override_dir_disappearing_keeps_files(tmp_path: Path) -> None:
    builtin = tmp_path / "builtin"
    override = tmp_path / "override"
    builtin.mkdir()
    override.mkdir()
    (builtin / "base.yaml").write_text(
        "providers:\n  - id: base-one\n    name: Base One\n    plugin: generic\n"
    )
    override_file = override / "extra.yaml"
    override_file.write_text(
        "providers:\n  - id: file-one\n    name: File One\n    plugin: generic\n"
    )

    state = CatalogueState(builtin_dir=builtin, override_dir=override)
    state.load_files_initial()
    assert state.catalogue.get("file-one") is not None

    override_file.unlink()
    override.rmdir()
    await state.refresh(force=True)
    assert state.file_reload_error is not None
    assert state.catalogue.get("file-one") is not None


# -- admin API routes ----------------------------------------------------------


async def test_admin_catalogue_crud_validate_import_and_reset(
    app: FastAPI,
    client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded: Seeded,
) -> None:
    as_user(app, await make_admin(session_factory, seeded))

    # Validate dry-run
    val = await client.post(
        "/api/admin/provider-catalogue/validate",
        json={
            "yaml": (
                "id: custom-acme\n"
                "name: Custom Acme\n"
                "plugin: generic\n"
                "base_url: https://acme.example/v1\n"
                "region: eu\n"
            )
        },
    )
    assert val.status_code == 200, val.text
    assert val.json()["valid"] is True
    assert val.json()["entries"][0]["id"] == "custom-acme"

    # Create
    created = await client.post(
        "/api/admin/provider-catalogue",
        json={
            "entry": {
                "id": "custom-acme",
                "name": "Custom Acme",
                "plugin": "generic",
                "base_url": "https://acme.example/v1",
                "region": "eu",
            }
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["entry"]["has_console_override"] is True
    assert created.json()["entry"]["has_base_layer"] is False

    # Duplicate create -> 409
    dup = await client.post(
        "/api/admin/provider-catalogue",
        json={"entry": {"id": "custom-acme", "name": "Dup", "plugin": "generic"}},
    )
    assert dup.status_code == 409

    # Status reflects the new console entry immediately
    st = await client.get("/api/admin/provider-catalogue/status")
    assert st.status_code == 200
    assert st.json()["console_count"] >= 1

    # Import YAML (conflict without overwrite, then succeed with overwrite)
    import_yaml = (
        "providers:\n"
        "  - id: custom-acme\n"
        "    name: Custom Acme v2\n"
        "    plugin: generic\n"
        "    base_url: https://acme.example/v1\n"
        "    region: us\n"
    )
    conflict = await client.post(
        "/api/admin/provider-catalogue/import-yaml",
        json={"yaml": import_yaml, "overwrite": False},
    )
    assert conflict.status_code == 409

    imported = await client.post(
        "/api/admin/provider-catalogue/import-yaml",
        json={"yaml": import_yaml, "overwrite": True},
    )
    assert imported.status_code == 200, imported.text
    assert imported.json()["updated"] == ["custom-acme"]
    assert imported.json()["entries"][0]["name"] == "Custom Acme v2"

    # Override an existing built-in entry, then delete to revert to base
    listing = await client.get("/api/admin/provider-catalogue")
    assert listing.status_code == 200
    builtin_id = next(e["id"] for e in listing.json() if e["has_base_layer"])

    override = await client.put(
        f"/api/admin/provider-catalogue/{builtin_id}",
        json={"entry": {"region": "eu"}},
    )
    assert override.status_code == 200, override.text
    assert override.json()["entry"]["has_console_override"] is True
    assert override.json()["entry"]["has_base_layer"] is True
    assert override.json()["entry"]["region"] == "eu"

    reverted = await client.delete(f"/api/admin/provider-catalogue/{builtin_id}")
    assert reverted.status_code == 200, reverted.text
    assert reverted.json()["reverted_to_base"] is True
    assert reverted.json()["entry"] is not None

    # Delete the custom entry completely
    deleted = await client.delete("/api/admin/provider-catalogue/custom-acme")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["reverted_to_base"] is False
    assert deleted.json()["entry"] is None


async def test_non_admin_cannot_write_catalogue(
    app: FastAPI,
    client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded: Seeded,
) -> None:
    as_user(app, await make_admin(session_factory, seeded, admin=False))
    res = await client.post(
        "/api/admin/provider-catalogue",
        json={"entry": {"id": "nope", "name": "Nope", "plugin": "generic"}},
    )
    assert res.status_code == 403
