"""The ``python`` stack profile (SPEC §2a).

Two layouts are supported:

* **uv project**: ``pyproject.toml`` with a ``[project]`` table. ``uv sync`` builds it and every
  tool runs through ``uv run`` inside the project environment.
* **plain venv**: ``requirements*.txt`` and/or ``setup.py`` without ``[project]``. The build creates
  ``.venv`` with uv and installs the requirements plus the check tools into it.

Test suites: ``tests/unit`` is the unit suite when it exists, otherwise everything not marked
``integration``/``e2e``. Integration and e2e come from ``tests/integration`` / ``tests/e2e`` when
the directory exists, otherwise from the pytest markers. They are optional: pytest's exit code 5
("no tests collected") counts as a pass for them, but never for the unit suite.
"""

from __future__ import annotations

import tomllib
from collections.abc import Callable
from pathlib import Path

from fab.domain.enums import CheckKind
from fab.stacks.base import CheckSpec

PYTEST_NO_TESTS = 5
_TOOLS = ("pytest", "ruff", "mypy", "bandit")
_VENV_PYTHON = ".venv/bin/python"

_Run = Callable[..., tuple[str, ...]]
"""Builds the argv that runs one tool (``pytest``, ``ruff`` ...) in the project environment."""

PROMPT_CONTEXT = """\
Python stack rules:
- Use a `pyproject.toml` with a `[project]` table, managed by uv (`uv add`, `uv add --dev`).
  Declare `pytest` (and any pytest plugins) in the `dev` dependency group.
- Put the package under `src/<package>/`.
- Unit tests go in `tests/unit/`. Integration tests go in `tests/integration/` and e2e tests in
  `tests/e2e/`; register the `integration` and `e2e` markers if you use them.
- The fabric will run: `uv sync`, `pytest` (unit, integration, e2e), `ruff check`,
  `ruff format --check`, `mypy` and `bandit`. Keep all of them clean; add type hints everywhere.
- Never delete, skip or weaken existing tests to make a check pass.
"""


class PythonProfile:
    id = "python"
    noise = ("build/**", "dist/**", "*.egg-info/**", "htmlcov/**")
    toolchain: tuple[str, ...] = ("uv",)

    def detect(self, workspace: Path) -> bool:
        return (
            (workspace / "pyproject.toml").is_file()
            or (workspace / "setup.py").is_file()
            or any(p.is_file() for p in workspace.glob("requirements*.txt"))
        )

    def checks(self, workspace: Path) -> list[CheckSpec]:
        if _is_uv_project(workspace):
            build = [CheckSpec(name="uv sync", kind=CheckKind.BUILD, command=("uv", "sync"))]

            def run(tool: str, *args: str) -> tuple[str, ...]:
                # pytest comes from the project; linters are layered on with --with, so a project
                # that does not declare them is still checked.
                prefix = ("uv", "run") if tool == "pytest" else ("uv", "run", "--with", tool)
                return (*prefix, tool, *args)

        else:
            build = _venv_build(workspace)

            def run(tool: str, *args: str) -> tuple[str, ...]:
                return (_VENV_PYTHON, "-m", tool, *args)

        return [*build, *_test_checks(workspace, run), *_static_checks(workspace, run)]

    def prompt_context(self) -> str:
        return PROMPT_CONTEXT


def _is_uv_project(workspace: Path) -> bool:
    pyproject = workspace / "pyproject.toml"
    if not pyproject.is_file():
        return False
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        return True  # let `uv sync` report the broken file as a build failure
    return "project" in data


def _venv_build(workspace: Path) -> list[CheckSpec]:
    pip = ("uv", "pip", "install", "--python", _VENV_PYTHON)
    specs = [
        CheckSpec(
            name="create venv",
            kind=CheckKind.BUILD,
            command=("uv", "venv", "--allow-existing", ".venv"),
        )
    ]
    for req in sorted(p.name for p in workspace.glob("requirements*.txt") if p.is_file()):
        specs.append(
            CheckSpec(name=f"install {req}", kind=CheckKind.BUILD, command=(*pip, "-r", req))
        )
    if (workspace / "setup.py").is_file() or (workspace / "pyproject.toml").is_file():
        specs.append(
            CheckSpec(name="install project", kind=CheckKind.BUILD, command=(*pip, "-e", "."))
        )
    specs.append(
        CheckSpec(name="install check tools", kind=CheckKind.BUILD, command=(*pip, *_TOOLS))
    )
    return specs


def _test_checks(workspace: Path, run: _Run) -> list[CheckSpec]:
    tests = workspace / "tests"
    unit = (
        run("pytest", "tests/unit")
        if (tests / "unit").is_dir()
        else run("pytest", "-m", "not integration and not e2e")
    )
    specs = [CheckSpec(name="pytest unit", kind=CheckKind.UNIT, command=unit)]
    for kind in (CheckKind.INTEGRATION, CheckKind.E2E):
        suite = (
            run("pytest", f"tests/{kind.value}")
            if (tests / kind.value).is_dir()
            else run("pytest", "-m", kind.value)
        )
        specs.append(
            CheckSpec(
                name=f"pytest {kind.value}",
                kind=kind,
                command=suite,
                ok_exit_codes=(0, PYTEST_NO_TESTS),
            )
        )
    return specs


def _static_checks(workspace: Path, run: _Run) -> list[CheckSpec]:
    has_src = (workspace / "src").is_dir()
    bandit_target = ("-r", "src") if has_src else ("-r", ".", "-x", "./tests,./.venv")
    return [
        CheckSpec(name="ruff check", kind=CheckKind.STATIC, command=run("ruff", "check", ".")),
        CheckSpec(
            name="ruff format", kind=CheckKind.STATIC, command=run("ruff", "format", "--check", ".")
        ),
        CheckSpec(
            name="mypy", kind=CheckKind.STATIC, command=run("mypy", "src" if has_src else ".")
        ),
        CheckSpec(
            name="bandit", kind=CheckKind.STATIC, command=run("bandit", "-q", *bandit_target)
        ),
    ]
