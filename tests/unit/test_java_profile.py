"""The java profile's detection and planned checks (no toolchain needed)."""

from __future__ import annotations

from pathlib import Path

import pytest

from fab.domain.enums import CheckKind
from fab.stacks.base import CHECK_ORDER
from fab.stacks.java import JavaProfile

PROFILE = JavaProfile()


def touch(path: Path, text: str = "", *, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if executable:
        path.chmod(0o755)


@pytest.mark.parametrize(
    "marker", ["pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle.kts"]
)
def test_detects_maven_and_gradle(tmp_path: Path, marker: str) -> None:
    assert not PROFILE.detect(tmp_path)
    touch(tmp_path / marker)
    assert PROFILE.detect(tmp_path)


def test_maven_checks_use_mvn_or_the_wrapper(tmp_path: Path) -> None:
    touch(tmp_path / "pom.xml")
    specs = PROFILE.checks(tmp_path)
    assert [s.name for s in specs] == [
        "mvn test-compile", "mvn test", "failsafe", "checkstyle", "spotbugs",
    ]  # fmt: skip
    assert all(s.command[:3] == ("mvn", "-B", "-ntp") for s in specs)
    assert [CHECK_ORDER.index(s.kind) for s in specs] == sorted(
        CHECK_ORDER.index(s.kind) for s in specs
    )
    touch(tmp_path / "mvnw", "#!/bin/sh\n", executable=True)
    assert PROFILE.checks(tmp_path)[0].command[0] == "./mvnw"


def test_a_non_executable_wrapper_is_not_used(tmp_path: Path) -> None:
    touch(tmp_path / "pom.xml")
    touch(tmp_path / "mvnw", "#!/bin/sh\n")
    assert PROFILE.checks(tmp_path)[0].command[0] == "mvn"


def test_maven_wins_when_both_build_files_exist(tmp_path: Path) -> None:
    touch(tmp_path / "pom.xml")
    touch(tmp_path / "build.gradle")
    assert PROFILE.checks(tmp_path)[0].name == "mvn test-compile"


def test_gradle_checks_and_the_optional_integration_task(tmp_path: Path) -> None:
    touch(tmp_path / "build.gradle.kts", "plugins { java }\n")
    specs = PROFILE.checks(tmp_path)
    assert [s.name for s in specs] == ["gradle build", "gradle test", "checkstyle", "spotbugs"]
    assert specs[0].command == (
        "gradle",
        "--no-daemon",
        "--console=plain",
        "assemble",
        "testClasses",
    )
    touch(tmp_path / "build.gradle.kts", 'tasks.register<Test>("integrationTest") {}\n')
    touch(tmp_path / "gradlew", "#!/bin/sh\n", executable=True)
    specs = PROFILE.checks(tmp_path)
    assert "gradle integrationTest" in [s.name for s in specs]
    assert {s.command[0] for s in specs} == {"./gradlew"}
    assert (
        next(s for s in specs if s.kind is CheckKind.INTEGRATION).command[-1] == "integrationTest"
    )


def test_prompt_context_and_registry() -> None:
    from fab.stacks.registry import Registry

    assert "JUnit 5" in PROFILE.prompt_context() and "spotbugs" in PROFILE.prompt_context()
    assert "java" in Registry.from_entry_points().ids
