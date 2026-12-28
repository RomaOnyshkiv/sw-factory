"""The rust profile's detection and planned checks (no toolchain needed)."""

from __future__ import annotations

from pathlib import Path

from fab.domain.enums import CheckKind
from fab.stacks.base import CHECK_ORDER
from fab.stacks.rust import RustProfile

PROFILE = RustProfile()


def touch(root: Path, *paths: str) -> Path:
    for rel in paths:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
    return root


def commands(workspace: Path) -> dict[str, tuple[str, ...]]:
    return {s.name: s.command for s in PROFILE.checks(workspace)}


def test_detects_cargo_toml(tmp_path: Path) -> None:
    assert not PROFILE.detect(tmp_path)
    assert PROFILE.detect(touch(tmp_path, "Cargo.toml"))


def test_a_library_crate_with_tests_and_a_lockfile(tmp_path: Path) -> None:
    ws = touch(tmp_path, "Cargo.toml", "Cargo.lock", "src/lib.rs", "tests/it.rs")
    specs = PROFILE.checks(ws)
    assert [(s.name, s.kind) for s in specs] == [
        ("cargo build", CheckKind.BUILD), ("cargo test", CheckKind.UNIT),
        ("cargo test integration", CheckKind.INTEGRATION), ("rustfmt", CheckKind.STATIC),
        ("clippy", CheckKind.STATIC), ("cargo audit", CheckKind.STATIC),
    ]  # fmt: skip
    assert [CHECK_ORDER.index(s.kind) for s in specs] == sorted(
        CHECK_ORDER.index(s.kind) for s in specs
    )
    got = commands(ws)
    assert got["cargo build"] == ("cargo", "build", "--workspace", "--all-targets", "--locked")
    assert got["cargo test"] == ("cargo", "test", "--workspace", "--lib", "--bins", "--locked")
    assert got["cargo test integration"][-3:] == ("--test", "*", "--locked")
    assert got["clippy"][-4:] == ("--locked", "--", "-D", "warnings")
    assert got["rustfmt"] == ("cargo", "fmt", "--all", "--check")


def test_a_binary_crate_without_lockfile_or_tests(tmp_path: Path) -> None:
    got = commands(touch(tmp_path, "Cargo.toml", "src/main.rs"))
    assert got["cargo test"] == ("cargo", "test", "--workspace", "--bins")
    assert "cargo test integration" not in got
    assert all("--locked" not in command for command in got.values())


def test_workspace_members_count_but_target_does_not(tmp_path: Path) -> None:
    ws = touch(tmp_path, "Cargo.toml", "crates/core/src/lib.rs", "app/tests/it.rs")
    got = commands(ws)
    assert "--lib" in got["cargo test"] and "cargo test integration" in got
    other = touch(tmp_path / "o", "Cargo.toml", "src/main.rs", "target/debug/src/lib.rs")
    assert "--lib" not in commands(other)["cargo test"]


def test_prompt_context_and_registry() -> None:
    from fab.stacks.registry import Registry

    assert "clippy" in PROFILE.prompt_context() and "Cargo.lock" in PROFILE.prompt_context()
    assert "rust" in Registry.from_entry_points().ids
