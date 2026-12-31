"""The ``go`` stack profile (SPEC §2a, T34): go build/test, gofmt, go vet, staticcheck, govulncheck.

Detected by ``go.mod`` (one module) or ``go.work`` (a workspace) at the root. With a ``go.work``
the package patterns are its ``use`` directories (``./a/... ./b/...``), because ``./...`` matches
nothing in a workspace whose root is not a module. Go itself refuses to build when ``go.mod`` or
``go.sum`` is out of date (``-mod=readonly`` is the default), so no lock flag is needed.

Checks, in order:

- build: ``go build`` of every package;
- unit: ``go test`` (``*_test.go`` without build tags);
- integration: ``go test -tags=integration`` when some ``*_test.go`` has a
  ``//go:build ... integration`` constraint (it runs the untagged tests again too);
- static: ``fab-gofmt-check`` (``gofmt -l`` must list nothing; vendor/ and testdata/ are left
  out), ``go vet``, ``staticcheck`` and ``govulncheck`` (the Go vulnerability database, so the
  network is needed; in a workspace, one ``govulncheck -C <module>`` per module, since it needs a
  ``go.mod`` where it starts). With integration tests these get ``-tags=integration`` too, so
  the tagged files are analysed as well.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

from fab.domain.enums import CheckKind
from fab.stacks.base import CheckSpec

INTEGRATION_TAG = "integration"
SKIP_DIRS = frozenset({".git", "vendor", "testdata", "node_modules", ".fab"})
MAX_TEST_FILES = 5_000
HEADER_BYTES = 4096  # build constraints must come before the package clause

_BUILD_LINE = re.compile(r"^//go:build[ \t]+(.+)$", re.MULTILINE)
_PACKAGE = re.compile(r"^package[ \t]", re.MULTILINE)
_USE_BLOCK = re.compile(r"^[ \t]*use[ \t]*\((.*?)\)", re.MULTILINE | re.DOTALL)
_USE_LINE = re.compile(r"^[ \t]*use[ \t]+([^\s(]\S*)", re.MULTILINE)

PROMPT_CONTEXT = """\
Go stack rules (Go 1.27):
- A Go module with `go.mod` (and `go.sum`) at the root, or a `go.work` workspace listing its
  modules with `use`. Keep `go.mod`/`go.sum` tidy (`go mod tidy`): the build refuses stale ones.
  The `go` directive must not be newer than 1.27 and there is no `toolchain` download.
- Unit tests are `*_test.go` files next to the code (package `x` or `x_test`), table-driven with
  `t.Run` subtests where it helps. Integration tests carry `//go:build integration`.
- The fabric runs: `go build`, `go test`, `go test -tags=integration` (if such tests exist),
  `gofmt -l` (must list nothing), `go vet`, `staticcheck` and `govulncheck` over every package.
- Format with gofmt, leave no vet or staticcheck findings (fix them; no `//lint:ignore` without a
  reason), handle every error, and avoid modules with known vulnerabilities.
- Prefer the standard library; add a dependency only when the task needs it.
- Never delete, skip (`t.Skip`) or weaken existing tests to make a check pass.
"""


class GoProfile:
    id = "go"
    toolchain: tuple[str, ...] = (
        "go",
        "gofmt",
        "fab-gofmt-check",
        "staticcheck",
        "govulncheck",
    )

    def detect(self, workspace: Path) -> bool:
        return (workspace / "go.mod").is_file() or (workspace / "go.work").is_file()

    def checks(self, workspace: Path) -> list[CheckSpec]:
        patterns = package_patterns(workspace)
        integration = _has_integration_tests(workspace)
        tags = (f"-tags={INTEGRATION_TAG}",) if integration else ()

        def spec(name: str, kind: CheckKind, *argv: str) -> CheckSpec:
            return CheckSpec(name=name, kind=kind, command=argv)

        specs = [
            spec("go build", CheckKind.BUILD, "go", "build", *patterns),
            spec("go test", CheckKind.UNIT, "go", "test", *patterns),
        ]
        if integration:
            specs.append(
                spec("go test integration", CheckKind.INTEGRATION, "go", "test", *tags, *patterns)
            )
        specs += [
            spec("gofmt", CheckKind.STATIC, "fab-gofmt-check"),
            spec("go vet", CheckKind.STATIC, "go", "vet", *tags, *patterns),
            spec("staticcheck", CheckKind.STATIC, "staticcheck", *tags, *patterns),
        ]
        modules = _work_modules(workspace)
        if not modules:
            specs.append(spec("govulncheck", CheckKind.STATIC, "govulncheck", *tags, *patterns))
        else:  # govulncheck needs a go.mod where it starts: one run per workspace module
            for module in modules:
                name = "govulncheck" if module == "." else f"govulncheck {module}"
                specs.append(
                    spec(name, CheckKind.STATIC, "govulncheck", "-C", module, *tags, "./...")
                )
        return specs

    def prompt_context(self) -> str:
        return PROMPT_CONTEXT


def package_patterns(workspace: Path) -> tuple[str, ...]:
    """``./...`` for a module; each ``use`` directory of a ``go.work`` inside the workspace."""
    modules = _work_modules(workspace)
    if not modules:
        return ("./...",)
    return tuple("./..." if m == "." else f"./{m}/..." for m in modules)


def _work_modules(workspace: Path) -> tuple[str, ...] | None:
    """The ``use`` directories of a ``go.work`` that lie inside the workspace (None: no go.work)."""
    work = workspace / "go.work"
    if not work.is_file():
        return None
    text = re.sub(r"//[^\n]*", "", work.read_text(encoding="utf-8", errors="replace"))
    dirs = [d for block in _USE_BLOCK.findall(text) for d in block.split()]
    dirs += _USE_LINE.findall(text)
    modules: list[str] = []
    for raw in dirs:
        path = PurePosixPath(raw.strip('"`'))
        if path.is_absolute() or ".." in path.parts:
            continue  # a module outside the workspace is not ours to build
        if str(path) not in modules:
            modules.append(str(path))
    return tuple(modules)


def _has_integration_tests(workspace: Path) -> bool:
    for count, path in enumerate(_test_files(workspace)):
        if count >= MAX_TEST_FILES:
            break
        try:
            with path.open(encoding="utf-8", errors="replace") as file:
                header = file.read(HEADER_BYTES)
        except OSError:
            continue
        clause = _PACKAGE.search(header)
        if clause:
            header = header[: clause.start()]  # constraints count only before the package clause
        for constraint in _BUILD_LINE.findall(header):
            if INTEGRATION_TAG in re.findall(r"[\w.]+", constraint):
                return True
    return False


def _test_files(workspace: Path) -> Iterator[Path]:
    for path in sorted(workspace.rglob("*_test.go")):
        if not SKIP_DIRS.intersection(path.relative_to(workspace).parts[:-1]):
            yield path
