"""The ``rust`` stack profile (SPEC §2a, T27): cargo build/test, rustfmt, clippy, cargo-audit.

Detected by ``Cargo.toml`` (a package or a workspace). Every cargo command covers the whole
workspace. ``--locked`` is added when ``Cargo.lock`` is committed, so a stale lockfile fails the
build instead of being rewritten.

Checks, in order:

- build: ``cargo build --all-targets`` (tests and examples compile too);
- unit: the unit tests in library and binary targets (``--lib --bins``; ``--lib`` only when a
  ``src/lib.rs`` exists, since cargo rejects it otherwise);
- integration: ``cargo test --test '*'`` when there is a ``tests/`` directory;
- static: ``cargo fmt --all --check``, ``cargo clippy ... -- -D warnings`` and ``cargo audit``
  (RustSec advisories for the locked dependencies).
"""

from __future__ import annotations

from pathlib import Path

from fab.domain.enums import CheckKind
from fab.stacks.base import CheckSpec

# package roots: the root itself and members up to two levels down (crates/<name>, <name>)
MEMBER_GLOBS = ("", "*/", "*/*/")

PROMPT_CONTEXT = """\
Rust stack rules (stable toolchain, edition 2024 for new crates):
- Cargo project; commit Cargo.lock (binaries and libraries alike). The fabric builds with
  `--locked`, so keep it in step with Cargo.toml.
- Unit tests in `#[cfg(test)] mod tests` next to the code; integration tests in `tests/*.rs`.
- The fabric runs: `cargo build --all-targets`, `cargo test --lib --bins`,
  `cargo test --test '*'` (if `tests/` exists), `cargo fmt --all --check`,
  `cargo clippy --all-targets -- -D warnings` and `cargo audit`.
- Format with rustfmt, leave no clippy warnings (fix them; do not `#[allow]` them away without a
  reason in a comment), and avoid dependencies with RustSec advisories.
- No `unsafe` unless the task needs it, with a `// SAFETY:` comment.
- Never delete, skip (`#[ignore]`) or weaken existing tests to make a check pass.
"""


class RustProfile:
    id = "rust"
    noise = ("target/**",)  # cargo's build directory
    toolchain: tuple[str, ...] = ("cargo", "rustc", "rustfmt", "cargo-clippy", "cargo-audit")

    def detect(self, workspace: Path) -> bool:
        return (workspace / "Cargo.toml").is_file()

    def checks(self, workspace: Path) -> list[CheckSpec]:
        locked = ("--locked",) if (workspace / "Cargo.lock").is_file() else ()

        def cargo(name: str, kind: CheckKind, *args: str) -> CheckSpec:
            return CheckSpec(name=name, kind=kind, command=("cargo", *args))

        unit_targets = ("--lib", "--bins") if _has(workspace, "src/lib.rs") else ("--bins",)
        specs = [
            cargo("cargo build", CheckKind.BUILD, "build", "--workspace", "--all-targets", *locked),
            cargo("cargo test", CheckKind.UNIT, "test", "--workspace", *unit_targets, *locked),
        ]
        if _has(workspace, "tests"):
            specs.append(
                cargo(
                    "cargo test integration",
                    CheckKind.INTEGRATION,
                    "test",
                    "--workspace",
                    "--test",
                    "*",
                    *locked,
                )
            )
        specs += [
            cargo("rustfmt", CheckKind.STATIC, "fmt", "--all", "--check"),
            cargo(
                "clippy",
                CheckKind.STATIC,
                "clippy",
                "--workspace",
                "--all-targets",
                *locked,
                "--",
                "-D",
                "warnings",
            ),
            cargo("cargo audit", CheckKind.STATIC, "audit"),
        ]
        return specs

    def prompt_context(self) -> str:
        return PROMPT_CONTEXT


def _has(workspace: Path, relative: str) -> bool:
    """Whether the root package or a workspace member has ``relative`` (skipping ``target/``)."""
    for prefix in MEMBER_GLOBS:
        for path in workspace.glob(prefix + relative):
            if "target" not in path.relative_to(workspace).parts:
                return True
    return False
