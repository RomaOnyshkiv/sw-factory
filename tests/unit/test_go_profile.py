"""The go profile's detection and planned checks (no toolchain needed)."""

from __future__ import annotations

from pathlib import Path

from fab.domain.enums import CheckKind
from fab.stacks.base import CHECK_ORDER
from fab.stacks.go import GoProfile, package_patterns

PROFILE = GoProfile()
INTEGRATION = "//go:build integration\n\npackage calc_test\n"


def write(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


def commands(workspace: Path) -> dict[str, tuple[str, ...]]:
    return {s.name: s.command for s in PROFILE.checks(workspace)}


def test_detects_go_mod_or_go_work(tmp_path: Path) -> None:
    assert not PROFILE.detect(tmp_path)
    assert PROFILE.detect(write(tmp_path / "m", {"go.mod": "module m\n"}))
    assert PROFILE.detect(write(tmp_path / "w", {"go.work": "go 1.27\n"}))
    assert not PROFILE.detect(write(tmp_path / "n", {"sub/go.mod": "module m\n"}))


def test_a_module_without_integration_tests(tmp_path: Path) -> None:
    ws = write(tmp_path, {"go.mod": "module m\n", "calc/calc_test.go": "package calc\n"})
    specs = PROFILE.checks(ws)
    assert [(s.name, s.kind) for s in specs] == [
        ("go build", CheckKind.BUILD), ("go test", CheckKind.UNIT),
        ("gofmt", CheckKind.STATIC), ("go vet", CheckKind.STATIC),
        ("staticcheck", CheckKind.STATIC), ("govulncheck", CheckKind.STATIC),
    ]  # fmt: skip
    assert [CHECK_ORDER.index(s.kind) for s in specs] == sorted(
        CHECK_ORDER.index(s.kind) for s in specs
    )
    assert commands(ws) == {
        "go build": ("go", "build", "./..."),
        "go test": ("go", "test", "./..."),
        "gofmt": ("fab-gofmt-check",),
        "go vet": ("go", "vet", "./..."),
        "staticcheck": ("staticcheck", "./..."),
        "govulncheck": ("govulncheck", "./..."),
    }


def test_integration_tests_add_a_check_and_the_tag_for_analysis(tmp_path: Path) -> None:
    ws = write(tmp_path, {"go.mod": "module m\n", "calc/it_test.go": INTEGRATION})
    got = commands(ws)
    assert got["go test integration"] == ("go", "test", "-tags=integration", "./...")
    assert got["go test"] == ("go", "test", "./...")  # the untagged unit run stays as it is
    for name in ("go vet", "staticcheck", "govulncheck"):
        assert "-tags=integration" in got[name]
    assert got["go build"] == ("go", "build", "./...")


def test_integration_tag_must_be_a_test_file_constraint_outside_vendor(tmp_path: Path) -> None:
    ws = write(
        tmp_path,
        {
            "go.mod": "module m\n",
            "calc/calc.go": INTEGRATION,  # not a test file
            "vendor/x/x_test.go": INTEGRATION,  # third-party
            "testdata/t_test.go": INTEGRATION,  # ignored by go
            "calc/other_test.go": "//go:build integrationx || linux\n\npackage calc\n",
            "calc/late_test.go": "package calc\n\n//go:build integration\n" + "x" * 5000,
        },
    )
    assert "go test integration" not in commands(ws)
    write(ws, {"calc/e2e_test.go": "//go:build linux && (integration || e2e)\n\npackage c\n"})
    assert "go test integration" in commands(ws)


def test_go_work_use_directories_become_the_patterns(tmp_path: Path) -> None:
    ws = write(
        tmp_path,
        {
            "go.work": 'go 1.27\n\nuse (\n\t./greet\n\t./app // the command\n\t"./quoted"\n'
            "\t../outside\n\t/abs/mod\n)\n\nuse ./tools\nuse ./greet\n// use ./commented\n",
        },
    )
    assert package_patterns(ws) == ("./greet/...", "./app/...", "./quoted/...", "./tools/...")
    assert commands(ws)["go build"] == ("go", "build", *package_patterns(ws))
    got = commands(ws)
    # govulncheck needs a go.mod where it starts: one run per module
    assert [name for name in got if name.startswith("govulncheck")] == [
        "govulncheck greet", "govulncheck app", "govulncheck quoted", "govulncheck tools",
    ]  # fmt: skip
    assert got["govulncheck app"] == ("govulncheck", "-C", "app", "./...")


def test_go_work_with_the_root_module_or_nothing_usable(tmp_path: Path) -> None:
    root = write(tmp_path / "r", {"go.work": "go 1.27\nuse .\nuse ./sub\n", "go.mod": "module m\n"})
    assert package_patterns(root) == ("./...", "./sub/...")
    assert commands(root)["govulncheck"] == ("govulncheck", "-C", ".", "./...")
    empty = write(tmp_path / "e", {"go.work": "go 1.27\nuse ../elsewhere\n"})
    assert package_patterns(empty) == ("./...",)
    assert commands(empty)["govulncheck"] == ("govulncheck", "./...")
    assert package_patterns(write(tmp_path / "m", {"go.mod": "module m\n"})) == ("./...",)


def test_prompt_context_and_registry() -> None:
    from fab.stacks.registry import Registry

    context = PROFILE.prompt_context()
    assert "staticcheck" in context and "govulncheck" in context and "go.sum" in context
    assert "go" in Registry.from_entry_points().ids
    assert PROFILE.toolchain[:2] == ("go", "gofmt")
