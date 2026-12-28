"""``go``: an example stack profile shipped as a separate package (SPEC §3a, T32).

It uses only fab's public stack API (``fab.stacks.base``) and is found through the
``fab.stacks`` entry point declared in this package's ``pyproject.toml``.
"""

from __future__ import annotations

from pathlib import Path

from fab.domain.enums import CheckKind
from fab.stacks.base import CheckSpec

INSTALLER = Path(__file__).parent / "toolchain" / "go.sh"
"""The toolchain installer for the goose image (run it as root in a derived image)."""

PROMPT_CONTEXT = """\
go stack rules:
- A Go module (`go.mod` at the root). Build with `go build ./...`.
- Unit tests are `*_test.go` files next to the code, run by `go test ./...`; table-driven tests.
- Static analysis is `go vet ./...` and `gofmt -l .` (which must print nothing): format with gofmt.
"""


class GoProfile:
    id = "go"
    toolchain: tuple[str, ...] = ("go", "gofmt")

    def detect(self, workspace: Path) -> bool:
        return (workspace / "go.mod").is_file()

    def checks(self, workspace: Path) -> list[CheckSpec]:
        return [
            CheckSpec(name="go build", kind=CheckKind.BUILD, command=("go", "build", "./...")),
            CheckSpec(name="go test", kind=CheckKind.UNIT, command=("go", "test", "./...")),
            CheckSpec(name="go vet", kind=CheckKind.STATIC, command=("go", "vet", "./...")),
            CheckSpec(
                name="gofmt",
                kind=CheckKind.STATIC,
                # gofmt -l exits 0 even when it lists files; fail if it prints anything
                command=("sh", "-c", 'test -z "$(gofmt -l .)" || { gofmt -l .; exit 1; }'),
            ),
        ]

    def prompt_context(self) -> str:
        return PROMPT_CONTEXT
