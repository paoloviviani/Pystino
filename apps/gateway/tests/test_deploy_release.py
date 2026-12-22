"""Digest pinning of the release manifest (ADR 0087)."""

from __future__ import annotations

from pathlib import Path

from gateway.deploy import envfile, release

D = "sha256:" + "a" * 64


def test_every_image_reference_is_pinned_and_the_tag_kept(tmp_path: Path) -> None:
    path = tmp_path / "release.env"
    path.write_text(
        "PYSTINO_REGISTRY=ghcr.io/x\nPYSTINO_VERSION=1.0.0\nCEREA_REGISTRY=ghcr.io/x\n"
        "CEREA_VERSION=1.3.2\nPLAYWRIGHT_IMAGE=mcr.microsoft.com/playwright:v1.61.1-noble\n"
    )
    seen: list[str] = []

    def resolver(ref: str) -> str:
        seen.append(ref)
        return D

    changes = release.pin_file(path, resolver)
    assert changes == {
        "CEREA_IMAGE": f"ghcr.io/x/cerea:1.3.2@{D}",
        "PLAYWRIGHT_IMAGE": f"mcr.microsoft.com/playwright:v1.61.1-noble@{D}",
    }
    assert seen == ["ghcr.io/x/cerea:1.3.2", "mcr.microsoft.com/playwright:v1.61.1-noble"]
    assert release.unpinned(envfile.read(path)) == []
    # Re-pinning resolves the tag again (it may have moved) and is a no-op if not.
    assert release.pin_file(path, resolver) == {}


def test_check_names_what_is_unpinned() -> None:
    assert release.unpinned({"CEREA_IMAGE": "c:1", "PLAYWRIGHT_IMAGE": f"p:1@{D}"}) == [
        "CEREA_IMAGE"
    ]


def test_the_upstream_image_lines_belong_to_the_generator(tmp_path: Path) -> None:
    # Postgres, Valkey, Mongo, Caddy and Authelia are pinned by the Cerea kit and written into
    # release.env by tools/gen-pystino-deploy, whose --check CI runs. release-pin must neither
    # add a digest to them (the generator would reject it) nor fail --check on a bare tag.
    assert release.PINNED_KEYS == ("CEREA_IMAGE", "PLAYWRIGHT_IMAGE")
    path = tmp_path / "release.env"
    bare = (
        "POSTGRES_IMAGE=pgvector/pgvector:pg18\nVALKEY_IMAGE=valkey/valkey:8-alpine\n"
        "MONGO_IMAGE=mongo:8.0.38\nCADDY_IMAGE=caddy:2.11-alpine\n"
        "AUTHELIA_IMAGE=authelia/authelia:4.39.22\n"
    )
    path.write_text(bare)

    def resolver(ref: str) -> str:
        raise AssertionError(f"resolved {ref}")

    assert release.pin_file(path, resolver) == {}
    assert path.read_text() == bare
    assert release.unpinned(envfile.read(path)) == []


def test_release_pin_cli_points_at_deploy_release_env_by_default() -> None:
    # cli.py no longer has stackfiles.stack_dir() to ask; it computes the
    # repository root itself. This is the tripwire for that arithmetic.
    from gateway.deploy.cli import ROOT

    assert (ROOT / "deploy" / "release.env").is_file()
