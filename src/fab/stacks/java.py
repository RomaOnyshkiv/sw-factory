"""The ``java`` stack profile (SPEC §2a, T25): Maven or Gradle, JUnit 5, Checkstyle, SpotBugs.

The build tool comes from the project: ``pom.xml`` -> Maven, ``build.gradle(.kts)`` /
``settings.gradle(.kts)`` -> Gradle (Maven wins if both exist). The project's wrapper
(``./mvnw`` / ``./gradlew``) is used when it is there, otherwise ``mvn`` / ``gradle`` from PATH.

Checks, in order: build (main + test classes), unit tests (Surefire / ``test``), integration tests
(Failsafe ``*IT`` classes / an ``integrationTest`` task when the build defines one), then
Checkstyle and SpotBugs.

Static analysis is the project's own: fab runs ``checkstyle:check`` / ``spotbugs:check`` (Maven)
or ``checkstyleMain`` / ``spotbugsMain`` (Gradle), so the project pins the tool versions and
rules (an old bundled Checkstyle cannot parse Java 21, for one). A build that does not declare
them fails those checks with the build tool's own message, and goose is told how to add them.
"""

from __future__ import annotations

import os
from pathlib import Path

from fab.domain.enums import CheckKind
from fab.stacks.base import CheckSpec

MAVEN_FILES = ("pom.xml",)
GRADLE_FILES = ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts")
GRADLE_FLAGS = ("--no-daemon", "--console=plain")

PROMPT_CONTEXT = """\
Java stack rules (JDK 21):
- Use Maven (`pom.xml`) unless the project already uses Gradle. Keep the existing build tool and
  its wrapper (`mvnw` / `gradlew`) if there is one.
- JUnit 5 (junit-jupiter) for tests. Unit tests are `*Test` classes under `src/test/java`.
  Integration tests are `*IT` classes: Maven runs them with Failsafe; with Gradle, define an
  `integrationTest` task.
- Static analysis is declared in the build, and the fabric runs it:
  - Maven: the `maven-checkstyle-plugin` (with a current `com.puppycrawl.tools:checkstyle`
    dependency, `google_checks.xml` or the project's config, `violationSeverity` `warning`,
    `failOnViolation` true) and the `com.github.spotbugs:spotbugs-maven-plugin`.
  - Gradle: the `checkstyle` plugin (`maxWarnings = 0`, config at
    `config/checkstyle/checkstyle.xml`) and the `com.github.spotbugs` plugin.
- Follow the Checkstyle rules (Google Java Style by default: 2-space indent, Javadoc on public
  types and methods) and leave no SpotBugs findings.
- The fabric will run, for Maven: `mvn test-compile`, `mvn test`,
  `mvn failsafe:integration-test failsafe:verify`, `mvn checkstyle:check`, `mvn spotbugs:check`;
  for Gradle: `gradle assemble testClasses`, `gradle test`, `gradle integrationTest` (if defined),
  `gradle checkstyleMain`, `gradle spotbugsMain`.
- Never delete, skip or weaken existing tests to make a check pass.
"""


class JavaProfile:
    id = "java"
    noise = ("target/**", "build/**")  # Maven, Gradle outputs
    toolchain: tuple[str, ...] = ("java", "mvn", "gradle")

    def detect(self, workspace: Path) -> bool:
        return _maven(workspace) or _gradle(workspace)

    def checks(self, workspace: Path) -> list[CheckSpec]:
        if _maven(workspace):
            return _maven_checks(workspace)
        return _gradle_checks(workspace)

    def prompt_context(self) -> str:
        return PROMPT_CONTEXT


def _maven(workspace: Path) -> bool:
    return any((workspace / name).is_file() for name in MAVEN_FILES)


def _gradle(workspace: Path) -> bool:
    return any((workspace / name).is_file() for name in GRADLE_FILES)


def _wrapper(workspace: Path, name: str, fallback: str) -> str:
    wrapper = workspace / name
    if wrapper.is_file() and os.access(wrapper, os.X_OK):
        return f"./{name}"
    return fallback


def _maven_checks(workspace: Path) -> list[CheckSpec]:
    mvn = _wrapper(workspace, "mvnw", "mvn")

    def spec(name: str, kind: CheckKind, *goals: str) -> CheckSpec:
        # -B/-ntp: plain logs without download progress (MAVEN_ARGS may add the same, harmless)
        return CheckSpec(name=name, kind=kind, command=(mvn, "-B", "-ntp", *goals))

    return [
        spec("mvn test-compile", CheckKind.BUILD, "test-compile"),
        spec("mvn test", CheckKind.UNIT, "test"),
        spec("failsafe", CheckKind.INTEGRATION, "failsafe:integration-test", "failsafe:verify"),
        spec("checkstyle", CheckKind.STATIC, "checkstyle:check"),
        spec("spotbugs", CheckKind.STATIC, "compile", "spotbugs:check"),
    ]


def _gradle_checks(workspace: Path) -> list[CheckSpec]:
    gradle = _wrapper(workspace, "gradlew", "gradle")

    def spec(name: str, kind: CheckKind, *tasks: str) -> CheckSpec:
        return CheckSpec(name=name, kind=kind, command=(gradle, *GRADLE_FLAGS, *tasks))

    specs = [
        spec("gradle build", CheckKind.BUILD, "assemble", "testClasses"),
        spec("gradle test", CheckKind.UNIT, "test"),
    ]
    if _mentions(workspace, "integrationTest"):
        specs.append(spec("gradle integrationTest", CheckKind.INTEGRATION, "integrationTest"))
    specs += [
        spec("checkstyle", CheckKind.STATIC, "checkstyleMain"),
        spec("spotbugs", CheckKind.STATIC, "spotbugsMain"),
    ]
    return specs


def _mentions(workspace: Path, word: str) -> bool:
    for name in ("build.gradle", "build.gradle.kts"):
        path = workspace / name
        try:
            if path.is_file() and word in path.read_text(encoding="utf-8"):
                return True
        except (OSError, UnicodeDecodeError):
            continue
    return False
