"""The node profile's package-manager detection and planned checks (no toolchain needed)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fab.domain.enums import CheckKind
from fab.stacks.base import CHECK_ORDER
from fab.stacks.node import NodeProfile

PROFILE = NodeProfile()
NPM_AUDIT = ("npm", "audit", "--omit=dev", "--audit-level=high")


def project(tmp_path: Path, package: dict[str, Any] | str, *files: str) -> Path:
    text = package if isinstance(package, str) else json.dumps(package)
    (tmp_path / "package.json").write_text(text)
    for name in files:
        (tmp_path / name).write_text("")
    return tmp_path


def commands(workspace: Path) -> dict[str, tuple[str, ...]]:
    return {s.name: s.command for s in PROFILE.checks(workspace)}


def test_detects_package_json(tmp_path: Path) -> None:
    assert not PROFILE.detect(tmp_path)
    assert PROFILE.detect(project(tmp_path, {}))


@pytest.mark.parametrize(
    ("lockfile", "install", "audit"),
    [
        ("package-lock.json", ("npm", "ci"), NPM_AUDIT),
        ("npm-shrinkwrap.json", ("npm", "ci"), NPM_AUDIT),
        ("pnpm-lock.yaml", ("corepack", "pnpm", "install", "--frozen-lockfile"),
         ("corepack", "pnpm", "audit", "--prod", "--audit-level", "high")),
        ("yarn.lock", ("corepack", "yarn", "install", "--frozen-lockfile"),
         ("corepack", "yarn", "audit", "--groups", "dependencies", "--level", "high")),
    ],
)  # fmt: skip
def test_the_lockfile_picks_the_package_manager(
    tmp_path: Path, lockfile: str, install: tuple[str, ...], audit: tuple[str, ...]
) -> None:
    got = commands(project(tmp_path, {}, lockfile))
    install_name = next(name for name in got if name.endswith(" install"))
    assert got[install_name] == install and got["audit"] == audit


def test_yarn_berry(tmp_path: Path) -> None:
    got = commands(project(tmp_path, {"packageManager": "yarn@4.19.0+sha512.x"}, "yarn.lock"))
    assert got["yarn install"] == ("corepack", "yarn", "install", "--immutable")
    assert got["audit"][:4] == ("corepack", "yarn", "npm", "audit")
    rc = (
        project(tmp_path / "rc", {}, "yarn.lock", ".yarnrc.yml")
        if (tmp_path / "rc").mkdir() is None
        else None
    )
    assert rc is not None and commands(rc)["yarn install"][-1] == "--immutable"


def test_without_a_lockfile_package_manager_decides(tmp_path: Path) -> None:
    assert commands(project(tmp_path, {}))["npm install"] == ("npm", "install")
    pnpm = tmp_path / "p"
    pnpm.mkdir()
    assert commands(project(pnpm, {"packageManager": "pnpm@10.0.0"}))["pnpm install"] == (
        "corepack", "pnpm", "install",
    )  # fmt: skip


def test_scripts_decide_the_optional_checks(tmp_path: Path) -> None:
    package = {"scripts": {"build": "tsc", "test": "vitest run", "test:integration": "x",
                           "test:e2e": "playwright test", "lint": "eslint src"}}  # fmt: skip
    specs = PROFILE.checks(project(tmp_path, package, "package-lock.json", "tsconfig.json"))
    assert [(s.name, s.kind) for s in specs] == [
        ("npm install", CheckKind.BUILD), ("build", CheckKind.BUILD), ("test", CheckKind.UNIT),
        ("test:integration", CheckKind.INTEGRATION), ("test:e2e", CheckKind.E2E),
        ("tsc", CheckKind.STATIC), ("lint", CheckKind.STATIC), ("audit", CheckKind.STATIC),
    ]  # fmt: skip
    assert [CHECK_ORDER.index(s.kind) for s in specs] == sorted(
        CHECK_ORDER.index(s.kind) for s in specs
    )
    by_name = {s.name: s.command for s in specs}
    assert by_name["tsc"] == ("npm", "exec", "--no", "--", "tsc", "--noEmit")
    assert by_name["lint"] == ("npm", "run", "lint")


def test_without_a_lint_script_eslint_runs_directly(tmp_path: Path) -> None:
    assert commands(project(tmp_path, {}, "pnpm-lock.yaml"))["lint"] == (
        "corepack", "pnpm", "exec", "eslint", ".",
    )  # fmt: skip
    yarn = tmp_path / "y"
    yarn.mkdir()
    assert commands(project(yarn, {}, "yarn.lock"))["lint"] == ("corepack", "yarn", "eslint", ".")


def test_a_broken_package_json_still_plans_the_install(tmp_path: Path) -> None:
    specs = PROFILE.checks(project(tmp_path, "{not json"))
    assert specs[0].name == "npm install"  # npm reports the broken file


def test_registered() -> None:
    from fab.stacks.registry import Registry

    assert "node" in Registry.from_entry_points().ids
    assert "packageManager" in PROFILE.prompt_context()
