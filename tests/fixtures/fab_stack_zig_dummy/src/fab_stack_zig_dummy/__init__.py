"""``zig``: an example stack profile shipped as a separate package (SPEC §3a, T32).

It uses only fab's public stack API (``fab.stacks.base``) and is found through the
``fab.stacks`` entry point declared in this package's ``pyproject.toml``.
"""

from __future__ import annotations

from pathlib import Path

from fab.domain.enums import CheckKind
from fab.stacks.base import CheckSpec

INSTALLER = Path(__file__).parent / "toolchain" / "zig.sh"
"""The toolchain installer for the goose image (run it as root in a derived image)."""

PROMPT_CONTEXT = """\
zig stack rules:
- A Zig package (`build.zig` at the root). Build with `zig build`.
- Unit tests are `test "..." { }` blocks next to the code, run by `zig build test`.
- Format with `zig fmt`; the fabric runs `zig fmt --check .`.
"""


class ZigProfile:
    id = "zig"
    noise = (".zig-cache/**", "zig-out/**")  # zig's build cache and install prefix
    toolchain: tuple[str, ...] = ("zig",)

    def detect(self, workspace: Path) -> bool:
        return (workspace / "build.zig").is_file()

    def checks(self, workspace: Path) -> list[CheckSpec]:
        return [
            CheckSpec(name="zig build", kind=CheckKind.BUILD, command=("zig", "build")),
            CheckSpec(name="zig test", kind=CheckKind.UNIT, command=("zig", "build", "test")),
            CheckSpec(
                name="zig fmt", kind=CheckKind.STATIC, command=("zig", "fmt", "--check", ".")
            ),
        ]

    def prompt_context(self) -> str:
        return PROMPT_CONTEXT
