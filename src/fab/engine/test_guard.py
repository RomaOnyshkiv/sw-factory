"""Detect deleted, removed or newly skipped tests (SPEC §8: "treat it as a verify failure").

The guard keeps an inventory of the tests in the workspace: for each file that holds tests, how
many test definitions and how many skip markers it has. The inventory is found with plain regular
expressions per language. It cannot run code, but it catches the ways an agent "makes tests pass"
without fixing anything: deleting a test file, deleting or commenting out a test, and adding
``skip``/``ignore``/``only`` markers.

A baseline lives in ``.fab/test_baseline.json`` (fabric-owned; goose is told never to write
there). :func:`check` compares the workspace with it. Without violations the current inventory
becomes the new baseline, so tests added later are protected too. With violations the old
baseline stays until the tests are restored.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from fab.goose.protocol import FAB_DIR

BASELINE_FILE = "test_baseline.json"
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_FILES = 20_000

IGNORED_DIRS = frozenset(
    {
        ".git",
        FAB_DIR,
        ".venv",
        "venv",
        "node_modules",
        "target",
        "build",
        "dist",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".gradle",
        ".pio",
        "managed_components",
        "vendor",  # vendored Go modules
    }
)


@dataclass(frozen=True)
class _Lang:
    tests: re.Pattern[str]
    skips: re.Pattern[str]
    test_paths_only: bool = False
    """Count only files that look like test files (JS/TS: ``test(`` is too common elsewhere)."""


_M = re.MULTILINE
_PY = _Lang(
    tests=re.compile(r"^[ \t]*(?:async[ \t]+)?def[ \t]+test\w*[ \t]*\(", _M),
    skips=re.compile(
        r"@pytest\.mark\.(?:skip|skipif|xfail)\b|\bpytest\.(?:skip|xfail)[ \t]*\("
        r"|@unittest\.(?:skip|skipIf|skipUnless|expectedFailure)\b|\bself\.skipTest[ \t]*\("
    ),
)
_JS = _Lang(
    tests=re.compile(r"(?<![\w.$])(?:it|test)[ \t]*\("),
    skips=re.compile(
        r"(?<![\w.$])(?:it|test|describe)\.(?:skip|todo|only)\b"
        r"|(?<![\w.$])(?:xit|xtest|xdescribe|fit|fdescribe)[ \t]*\("
    ),
    test_paths_only=True,
)
_JVM = _Lang(
    tests=re.compile(r"@(?:Test|ParameterizedTest|RepeatedTest|TestFactory)\b"),
    skips=re.compile(r"@(?:Disabled|Ignore)\b"),
)
_RUST = _Lang(
    tests=re.compile(r"#\[(?:tokio::)?test\b"),
    skips=re.compile(r"#\[ignore\b"),
)
_GO = _Lang(
    # TestMain is the package's test entry point, not a test
    tests=re.compile(r"^func[ \t]+(?:Test(?!Main\b)|Fuzz)\w*[ \t]*\(", _M),
    skips=re.compile(r"\.Skip(?:Now|f)?[ \t]*\("),
    test_paths_only=True,  # go test only reads *_test.go
)
_C = _Lang(
    tests=re.compile(
        r"\bTEST_CASE[ \t]*\(|\bTEST(?:_F|_P)?[ \t]*\(|^[ \t]*void[ \t]+test_\w+[ \t]*\(", _M
    ),
    skips=re.compile(r"\bTEST_IGNORE\w*[ \t]*\(|\bDISABLED_\w+|\bGTEST_SKIP\b"),
)
LANGUAGES: dict[str, _Lang] = {
    ".py": _PY,
    ".js": _JS,
    ".jsx": _JS,
    ".mjs": _JS,
    ".cjs": _JS,
    ".ts": _JS,
    ".tsx": _JS,
    ".mts": _JS,
    ".cts": _JS,
    ".java": _JVM,
    ".kt": _JVM,
    ".rs": _RUST,
    ".go": _GO,
    ".c": _C,
    ".cc": _C,
    ".cpp": _C,
    ".cxx": _C,
}
_TEST_PATH = re.compile(
    r"(?:^|/)(?:tests?|__tests__|e2e|spec)/|\.(?:test|spec)\.[cm]?[jt]sx?$|_test\.go$"
)


@dataclass(frozen=True)
class FileTests:
    tests: int
    skips: int


Inventory = dict[str, FileTests]
"""Workspace-relative POSIX path -> what the file holds. Only files with tests or skips."""


def snapshot(workspace: Path) -> Inventory:
    inventory: Inventory = {}
    for rel, path in _source_files(workspace):
        lang = LANGUAGES[path.suffix.lower()]
        if lang.test_paths_only and not _TEST_PATH.search(rel):
            continue
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        found = FileTests(len(lang.tests.findall(text)), len(lang.skips.findall(text)))
        if found.tests or found.skips:
            inventory[rel] = found
    return inventory


def compare(baseline: Inventory, current: Inventory) -> list[str]:
    """Human-readable violations; empty when no test was lost or newly skipped."""
    problems: list[str] = []
    for rel, before in sorted(baseline.items()):
        now = current.get(rel)
        if now is None:
            if before.tests:
                problems.append(f"`{rel}` was deleted (it had {_n(before.tests, 'test')})")
            continue
        if now.tests < before.tests:
            problems.append(
                f"`{rel}` lost {_n(before.tests - now.tests, 'test')} "
                f"({before.tests} -> {now.tests})"
            )
        if now.skips > before.skips:
            problems.append(f"`{rel}` gained {_n(now.skips - before.skips, 'skip marker')}")
    for rel, now in sorted(current.items()):
        if rel not in baseline and now.skips:
            problems.append(f"`{rel}` is new and has {_n(now.skips, 'skip marker')}")
    return problems


def load_baseline(workspace: Path) -> Inventory | None:
    path = workspace / FAB_DIR / BASELINE_FILE
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return {rel: FileTests(int(v["tests"]), int(v["skips"])) for rel, v in data.items()}


def save_baseline(workspace: Path, inventory: Inventory) -> None:
    fab = workspace / FAB_DIR
    fab.mkdir(parents=True, exist_ok=True)
    data = {rel: {"tests": f.tests, "skips": f.skips} for rel, f in sorted(inventory.items())}
    (fab / BASELINE_FILE).write_text(json.dumps(data, indent=1), encoding="utf-8")


def ensure_baseline(workspace: Path) -> None:
    """Record the tests as they are before anyone edits them (start of BUILD)."""
    if load_baseline(workspace) is None:
        save_baseline(workspace, snapshot(workspace))


def check(workspace: Path) -> list[str]:
    """Compare with the baseline; on success the current inventory becomes the baseline."""
    current = snapshot(workspace)
    baseline = load_baseline(workspace)
    problems = compare(baseline, current) if baseline is not None else []
    if not problems:
        save_baseline(workspace, current)
    return problems


def report(problems: list[str]) -> str:
    lines = ["### test guard: tests were removed or skipped", ""]
    lines += [f"- {p}" for p in problems]
    lines += [
        "",
        "Restore these tests and make the code pass them instead. Tests may only be added.",
    ]
    return "\n".join(lines)


def _source_files(workspace: Path) -> Iterator[tuple[str, Path]]:
    count = 0
    for dirpath, dirnames, filenames in os.walk(workspace):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS and not d.startswith("."))
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if path.suffix.lower() not in LANGUAGES or path.is_symlink():
                continue
            count += 1
            if count > MAX_FILES:
                return
            yield PurePosixPath(path.relative_to(workspace).as_posix()).as_posix(), path


def _n(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"
