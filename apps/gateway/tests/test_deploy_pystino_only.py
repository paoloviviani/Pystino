"""The Pystino-only deployment in deploy/ holds its own invariants (ADR 0091).

It is not part of the `gateway` package — deliberately: it is meant to be
read on its own, the way an operator would, with no import of gateway code.
These tests load it by path instead of adding it to sys.path permanently.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "deploy"


def _release_env() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in (DEPLOY / "release.env").read_text().splitlines():
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key] = value
    return values


def test_compose_pins_the_same_pystino_version_as_release_env() -> None:
    # So a release bump only has to change release.env: this test is the
    # tripwire that says compose.yaml's own default fell behind it.
    compose = (DEPLOY / "compose.yaml").read_text()
    match = re.search(r"\$\{PYSTINO_VERSION:-([^}]*)\}", compose)
    assert match, "deploy/compose.yaml has no PYSTINO_VERSION default to compare"
    release_version = _release_env()["PYSTINO_VERSION"]
    assert match.group(1) == release_version, (
        f"deploy/compose.yaml's PYSTINO_VERSION default ({match.group(1)!r}) does not "
        f"match deploy/release.env's ({release_version!r}); a release bump must change both"
    )


def test_the_smoke_fixture_defaults_to_the_same_gateway_image_as_compose() -> None:
    # The fake upstream runs from the gateway image. Its default must be the one
    # compose.yaml runs, so it works with no PYSTINO_* in .env; a release that
    # moves compose.yaml's version and not this one fails here.
    compose = (DEPLOY / "compose.yaml").read_text()
    smoke = (DEPLOY / "dev" / "smoke.yml").read_text()
    wanted = re.search(r"^x-gateway-image: &gateway-image (\S+)$", compose, re.MULTILINE)
    found = re.search(r"^  fake-upstream:\n    image: (\S+)$", smoke, re.MULTILINE)
    assert wanted and found
    assert found.group(1) == wanted.group(1)


def test_upstream_images_are_pinned_by_the_kit_and_agree_with_release_env() -> None:
    # The Cerea kit pins Postgres, Valkey and Mongo by digest and the generator writes the
    # same references into release.env (so `pystino release-pin` leaves them alone). The
    # generated compose.yaml's defaults for the images it runs must be those lines.
    compose = (DEPLOY / "compose.yaml").read_text()
    release = _release_env()
    for key in ("POSTGRES_IMAGE", "VALKEY_IMAGE", "MONGO_IMAGE"):
        assert re.search(r"@sha256:[0-9a-f]{64}$", release[key]), (
            f"{key} in release.env is not pinned"
        )
    for key in ("POSTGRES_IMAGE", "VALKEY_IMAGE"):
        match = re.search(rf"\$\{{{key}:-([^}}]*)\}}", compose)
        assert match, f"deploy/compose.yaml has no {key} default"
        assert match.group(1) == release[key]


def test_config_rev_labels_match_their_directories() -> None:
    # deploy/tools/pin is generated from the Cerea kit (ADR 0162); it is run as a
    # program, the way CI and an operator run it, not imported.
    result = subprocess.run(  # noqa: S603 - our own script, a fixed path
        [sys.executable, str(DEPLOY / "tools" / "pin"), "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"deploy/tools/pin --check failed: run deploy/tools/pin\n{result.stdout}{result.stderr}"
    )


def test_pin_check_fails_on_a_stale_label(tmp_path: Path) -> None:
    # A copy of deploy/ with the proxy label deliberately gone stale, so
    # `deploy/tools/pin --check` — what CI runs — has something to catch.
    work = tmp_path / "deploy"
    shutil.copytree(DEPLOY, work)
    text = (work / "compose.yaml").read_text()
    stale, count = re.subn(
        r'(  proxy:\n(?:(?!^  \S).*\n)*?\s+cerea\.config-rev: ")[^"]*(")',
        r"\g<1>sha256:0000000000000000\g<2>",
        text,
        count=1,
        flags=re.MULTILINE,
    )
    assert count == 1, "could not find the proxy service's config-rev label to corrupt"
    (work / "compose.yaml").write_text(stale)

    result = subprocess.run(  # noqa: S603 - our own script, a fixed path
        [sys.executable, str(work / "tools" / "pin"), "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "stale" in result.stdout + result.stderr


def test_generated_files_name_the_kit_they_came_from() -> None:
    for name in (
        "compose.yaml",
        ".env.example",
        "tools/pin",
        "caddy/Caddyfile",
        "authelia/configuration.yml",
    ):
        head = "\n".join((DEPLOY / name).read_text().splitlines()[:8])
        assert "generated from" in head, name


def test_deploy_has_no_chat() -> None:
    compose = (DEPLOY / "compose.yaml").read_text()
    for gone in ("chat-mongo", "CEREA_IMAGE", "hf-chat", "PROXY_DEFAULT"):
        assert gone not in compose, gone
    caddyfile = (DEPLOY / "caddy" / "Caddyfile").read_text()
    assert "handle /chat" not in caddyfile
    assert "reverse_proxy chat:" not in caddyfile
    authelia = (DEPLOY / "authelia" / "configuration.yml").read_text()
    assert "client_id: 'cerea'" not in authelia
    assert "client_id: 'pystino-console'" in authelia
    assert "client_id: 'opencode-enrollment'" in authelia


def test_authelia_config_comments_hold_no_template_expression() -> None:
    # Authelia's template filter executes the whole file, comments included.
    text = (DEPLOY / "authelia" / "configuration.yml").read_text()
    for number, line in enumerate(text.splitlines(), start=1):
        if line.lstrip().startswith("#"):
            assert "{{" not in line, f"line {number}: template syntax in a comment runs"


@pytest.mark.parametrize("path", ["caddy/modes/gateway.caddy", ".gitignore", "proxy.d/README.md"])
def test_expected_files_exist(path: str) -> None:
    assert (DEPLOY / path).is_file(), path


def test_the_published_proxy_refuses_multipath_tcp() -> None:
    # CVE-2026-98432: the public exploit reaches a Linux IPv4 TCP use-after-free
    # through an MPTCP listener, and Caddy (Go 1.24+) opens MPTCP listeners by
    # default. Off in Go and in the proxy's own network namespace.
    compose = (DEPLOY / "compose.yaml").read_text()
    proxy = re.search(r"^  proxy:\n((?:(?:    .*)?\n)*)", compose, re.MULTILINE)
    assert proxy, "deploy/compose.yaml has no proxy service"
    assert "\n      GODEBUG: multipathtcp=0\n" in proxy.group(1)
    assert '\n    sysctls:\n      net.mptcp.enabled: "0"\n' in proxy.group(1)
