"""What the ``esp32-micropython`` and ``esp32-circuitpython`` profiles share (SPEC §2a, T28).

Board Python projects are checked without a board:

- build: ``fab-mpy-compile <mpy-cross>`` compiles every module with the port's own ``mpy-cross``
  (a syntax or bytecode error fails here, as it would on the device);
- unit: pytest on host CPython (``tests/``, minus ``tests/unix`` and ``tests/hil``), with the
  hardware modules replaced by fakes in the tests;
- static: ruff, and mypy against the port's stubs.

The tools come from the goose image (``deploy/toolchains/esp32-*.sh``); pytest, ruff and mypy run
through ``uv run --no-project --with``, so the project needs no Python packaging of its own.
"""

from __future__ import annotations

from pathlib import Path

from fab.domain.enums import CheckKind
from fab.stacks.base import CheckSpec, HilSteps

DEVICE_TEST_DIRS = ("tests/unix", "tests/hil")
"""Not host-CPython tests: the unix port runs one, the board the other (HIL, T31)."""
PYTEST_NO_TESTS = 5


def uv_tool(*packages: str) -> tuple[str, ...]:
    with_args = [arg for package in packages for arg in ("--with", package)]
    return ("uv", "run", "--no-project", *with_args)


def compile_check(mpy_cross: str) -> CheckSpec:
    return CheckSpec(
        name="mpy-cross", kind=CheckKind.BUILD, command=("fab-mpy-compile", mpy_cross, ".")
    )


def host_tests(pythonpath: str, *, optional: bool) -> CheckSpec:
    """pytest on CPython. ``optional``: no host tests is fine (other tests cover the code)."""
    ignore = [f"--ignore={path}" for path in DEVICE_TEST_DIRS]
    return CheckSpec(
        name="pytest host",
        kind=CheckKind.UNIT,
        command=(
            *uv_tool("pytest"),
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-o",
            f"pythonpath={pythonpath}",
            "tests",
            *ignore,
        ),
        ok_exit_codes=(0, PYTEST_NO_TESTS) if optional else (0,),
    )


def ruff_check() -> CheckSpec:
    return CheckSpec(
        name="ruff check", kind=CheckKind.STATIC, command=(*uv_tool("ruff"), "ruff", "check", ".")
    )


def has_tests(workspace: Path, relative: str = "tests") -> bool:
    return any((workspace / relative).rglob("test_*.py"))


def mentions(workspace: Path, names: tuple[str, ...], words: tuple[str, ...]) -> bool:
    """Whether any of the files ``names`` (globs) contains one of ``words``."""
    for pattern in names:
        for path in workspace.glob(pattern):
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if any(word in text for word in words):
                return True
    return False


def board_hil(workspace: Path, port: str, *, circuitpython: bool) -> HilSteps:
    """``fab-mpy-hil``: copy the app and ``tests/hil/`` to the board, run the tests there."""
    tests = sorted((workspace / "tests" / "hil").glob("test_*.py"))
    if not tests:
        return HilSteps(checks=[], files=[])
    if circuitpython:
        root = [workspace / n for n in ("code.py", "boot.py") if (workspace / n).is_file()]
    else:
        root = sorted(workspace.glob("*.py"))
    lib = sorted(p for p in (workspace / "lib").rglob("*") if p.is_file())
    flag = ("--circuitpython",) if circuitpython else ()
    check = CheckSpec(
        name="hil board tests", kind=CheckKind.HIL, command=("fab-mpy-hil", port, *flag)
    )
    return HilSteps(checks=[check], files=[*root, *lib, *tests])
