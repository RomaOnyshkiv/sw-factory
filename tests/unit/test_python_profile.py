"""The python profile's *planned* checks for each project layout (no toolchain needed)."""

from __future__ import annotations

from pathlib import Path

import pytest

from fab.domain.enums import CheckKind
from fab.stacks.base import CHECK_ORDER, ordered
from fab.stacks.python import PYTEST_NO_TESTS, PythonProfile

PROFILE = PythonProfile()
UV_PROJECT = "[project]\nname = 'app'\nversion = '0.1.0'\n"


def write(root: Path, rel: str, text: str = "") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def commands(root: Path) -> dict[str, tuple[str, ...]]:
    return {spec.name: spec.command for spec in PROFILE.checks(root)}


@pytest.mark.parametrize(
    "marker", ["pyproject.toml", "setup.py", "requirements.txt", "requirements-dev.txt"]
)
def test_detect(tmp_path: Path, marker: str) -> None:
    assert not PROFILE.detect(tmp_path)
    write(tmp_path, marker)
    assert PROFILE.detect(tmp_path)


def test_detect_ignores_directories_named_like_markers(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").mkdir()
    (tmp_path / "pyproject.toml").mkdir()
    assert not PROFILE.detect(tmp_path)


def test_uv_project_layout(tmp_path: Path) -> None:
    write(tmp_path, "pyproject.toml", UV_PROJECT)
    write(tmp_path, "src/app/__init__.py")
    write(tmp_path, "tests/unit/test_a.py")
    write(tmp_path, "tests/integration/test_b.py")

    assert commands(tmp_path) == {
        "uv sync": ("uv", "sync"),
        "pytest unit": ("uv", "run", "pytest", "tests/unit"),
        "pytest integration": ("uv", "run", "pytest", "tests/integration"),
        "pytest e2e": ("uv", "run", "pytest", "-m", "e2e"),
        "ruff check": ("uv", "run", "--with", "ruff", "ruff", "check", "."),
        "ruff format": ("uv", "run", "--with", "ruff", "ruff", "format", "--check", "."),
        "mypy": ("uv", "run", "--with", "mypy", "mypy", "src"),
        "bandit": ("uv", "run", "--with", "bandit", "bandit", "-q", "-r", "src"),
    }


def test_flat_uv_project_uses_markers_and_whole_tree(tmp_path: Path) -> None:
    write(tmp_path, "pyproject.toml", UV_PROJECT)

    cmds = commands(tmp_path)
    assert cmds["pytest unit"] == ("uv", "run", "pytest", "-m", "not integration and not e2e")
    assert cmds["pytest integration"] == ("uv", "run", "pytest", "-m", "integration")
    assert cmds["mypy"][-1] == "."
    assert cmds["bandit"][-4:] == ("-r", ".", "-x", "./tests,./.venv")


def test_plain_venv_layout(tmp_path: Path) -> None:
    write(tmp_path, "requirements.txt", "requests\n")
    write(tmp_path, "requirements-dev.txt", "pytest\n")
    write(tmp_path, "setup.py", "from setuptools import setup\nsetup()\n")
    pip = ("uv", "pip", "install", "--python", ".venv/bin/python")

    cmds = commands(tmp_path)
    assert list(cmds)[:5] == [
        "create venv",
        "install requirements-dev.txt",
        "install requirements.txt",
        "install project",
        "install check tools",
    ]
    assert cmds["create venv"] == ("uv", "venv", "--allow-existing", ".venv")
    assert cmds["install requirements.txt"] == (*pip, "-r", "requirements.txt")
    assert cmds["install project"] == (*pip, "-e", ".")
    assert cmds["install check tools"] == (*pip, "pytest", "ruff", "mypy", "bandit")
    assert cmds["pytest unit"][:3] == (".venv/bin/python", "-m", "pytest")
    assert cmds["ruff check"] == (".venv/bin/python", "-m", "ruff", "check", ".")


def test_requirements_only_project_has_no_editable_install(tmp_path: Path) -> None:
    write(tmp_path, "requirements.txt")
    assert "install project" not in commands(tmp_path)


def test_pyproject_without_project_table_is_a_plain_venv(tmp_path: Path) -> None:
    write(tmp_path, "pyproject.toml", "[tool.ruff]\nline-length = 100\n")
    write(tmp_path, "requirements.txt")
    cmds = commands(tmp_path)
    assert "uv sync" not in cmds
    assert "install project" in cmds  # pip can still install a setuptools-style pyproject


def test_broken_pyproject_is_left_for_uv_sync_to_report(tmp_path: Path) -> None:
    write(tmp_path, "pyproject.toml", "[project\n")
    assert commands(tmp_path)["uv sync"] == ("uv", "sync")


def test_checks_are_in_canonical_order(tmp_path: Path) -> None:
    write(tmp_path, "pyproject.toml", UV_PROJECT)
    specs = PROFILE.checks(tmp_path)
    assert specs == ordered(specs)
    assert {s.kind for s in specs} == set(CHECK_ORDER) - {CheckKind.HIL}


def test_only_optional_suites_accept_no_tests_collected(tmp_path: Path) -> None:
    write(tmp_path, "pyproject.toml", UV_PROJECT)
    codes = {spec.kind: spec.ok_exit_codes for spec in PROFILE.checks(tmp_path)}
    assert codes[CheckKind.UNIT] == (0,)
    assert codes[CheckKind.INTEGRATION] == (0, PYTEST_NO_TESTS)
    assert codes[CheckKind.E2E] == (0, PYTEST_NO_TESTS)


def test_prompt_context_names_the_checks_and_forbids_weakening_tests() -> None:
    text = PROFILE.prompt_context()
    for needle in ("uv", "tests/unit/", "ruff", "mypy", "bandit", "Never delete"):
        assert needle in text
