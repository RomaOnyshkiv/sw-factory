"""The ``node`` stack profile (SPEC §2a, T26): npm, pnpm or yarn; jest/vitest; eslint; tsc; audit.

Detected by ``package.json``. The package manager comes from the lockfile (``pnpm-lock.yaml`` ->
pnpm, ``yarn.lock`` -> yarn, otherwise npm), or from the ``packageManager`` field when there is
no lockfile. pnpm and yarn run through corepack (``corepack pnpm ...``), which takes their version
from ``packageManager``: nothing but Node itself has to be installed.

Checks, in order:

- build: a frozen install (``npm ci`` / ``pnpm install --frozen-lockfile`` /
  ``yarn install --immutable``, or a plain install without a lockfile), then the ``build`` script
  if there is one;
- unit: the ``test`` script (jest, vitest, ... ; vitest runs once, not in watch mode, without a
  terminal);
- integration / e2e: the ``test:integration`` / ``test:e2e`` scripts when defined (Playwright
  belongs in ``test:e2e``);
- static: ``tsc --noEmit`` when there is a ``tsconfig.json``, the ``lint`` script (or
  ``eslint .``), and an audit of the production dependencies at ``high`` severity.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fab.domain.enums import CheckKind
from fab.stacks.base import CheckSpec

AUDIT_LEVEL = "high"

PROMPT_CONTEXT = """\
Node.js stack rules (Node 24 LTS):
- Keep the project's package manager (lockfile: package-lock.json / pnpm-lock.yaml / yarn.lock);
  new projects use npm. Always commit the lockfile, and set "packageManager" for pnpm and yarn.
- package.json scripts the fabric runs: "build" (if the project builds), "test" (unit tests:
  vitest or jest; they must run once and exit), "test:integration" and "test:e2e" if you have
  those suites (Playwright goes in "test:e2e"), and "lint" (eslint; otherwise `eslint .` is run).
- TypeScript: a tsconfig.json with "strict": true; the fabric runs `tsc --noEmit`.
- The fabric also audits production dependencies (`npm audit --omit=dev --audit-level=high` or the
  pnpm/yarn equivalent): avoid dependencies with known high or critical advisories.
- Never delete, skip or weaken existing tests to make a check pass.
"""


@dataclass(frozen=True)
class Manager:
    name: str  # npm | pnpm | yarn
    berry: bool = False  # yarn >= 2

    @property
    def cmd(self) -> tuple[str, ...]:
        return ("npm",) if self.name == "npm" else ("corepack", self.name)

    def install(self, locked: bool) -> tuple[str, ...]:
        if self.name == "npm":
            return ("npm", "ci") if locked else ("npm", "install")
        if not locked:
            return (*self.cmd, "install")
        if self.name == "pnpm":
            return (*self.cmd, "install", "--frozen-lockfile")
        return (*self.cmd, "install", "--immutable" if self.berry else "--frozen-lockfile")

    def run(self, script: str) -> tuple[str, ...]:
        return (*self.cmd, "run", script)

    def exec(self, tool: str, *args: str) -> tuple[str, ...]:
        if self.name == "npm":
            return ("npm", "exec", "--no", "--", tool, *args)
        if self.name == "pnpm":
            return (*self.cmd, "exec", tool, *args)
        return (*self.cmd, tool, *args)  # yarn runs a dependency's binary by name

    def audit(self) -> tuple[str, ...]:
        if self.name == "npm":
            return ("npm", "audit", "--omit=dev", f"--audit-level={AUDIT_LEVEL}")
        if self.name == "pnpm":
            return (*self.cmd, "audit", "--prod", "--audit-level", AUDIT_LEVEL)
        if self.berry:
            return (*self.cmd, "npm", "audit", "--environment", "production",
                    "--severity", AUDIT_LEVEL)  # fmt: skip
        return (*self.cmd, "audit", "--groups", "dependencies", "--level", AUDIT_LEVEL)


class NodeProfile:
    id = "node"
    noise = ("coverage/**",)  # jest / vitest coverage reports
    toolchain: tuple[str, ...] = ("node", "npm", "corepack")

    def detect(self, workspace: Path) -> bool:
        return (workspace / "package.json").is_file()

    def checks(self, workspace: Path) -> list[CheckSpec]:
        package = _package(workspace)
        raw_scripts = package.get("scripts")
        scripts: dict[str, Any] = raw_scripts if isinstance(raw_scripts, dict) else {}
        manager, locked = manager_for(workspace, package)

        def spec(name: str, kind: CheckKind, command: tuple[str, ...]) -> CheckSpec:
            return CheckSpec(name=name, kind=kind, command=command)

        specs = [spec(f"{manager.name} install", CheckKind.BUILD, manager.install(locked))]
        if "build" in scripts:
            specs.append(spec("build", CheckKind.BUILD, manager.run("build")))
        specs.append(spec("test", CheckKind.UNIT, manager.run("test")))
        for script, kind in (("test:integration", CheckKind.INTEGRATION),
                             ("test:e2e", CheckKind.E2E)):  # fmt: skip
            if script in scripts:
                specs.append(spec(script, kind, manager.run(script)))
        if (workspace / "tsconfig.json").is_file():
            specs.append(spec("tsc", CheckKind.STATIC, manager.exec("tsc", "--noEmit")))
        lint = manager.run("lint") if "lint" in scripts else manager.exec("eslint", ".")
        specs.append(spec("lint", CheckKind.STATIC, lint))
        specs.append(spec("audit", CheckKind.STATIC, manager.audit()))
        return specs

    def prompt_context(self) -> str:
        return PROMPT_CONTEXT


def manager_for(workspace: Path, package: dict[str, Any]) -> tuple[Manager, bool]:
    """The package manager and whether a lockfile pins the install."""
    declared = str(package.get("packageManager") or "")
    name, _, version = declared.partition("@")
    if (workspace / "pnpm-lock.yaml").is_file():
        return Manager("pnpm"), True
    if (workspace / "yarn.lock").is_file():
        return Manager("yarn", berry=_yarn_berry(workspace, name, version)), True
    if (workspace / "package-lock.json").is_file() or (workspace / "npm-shrinkwrap.json").is_file():
        return Manager("npm"), True
    if name in ("pnpm", "yarn"):
        return Manager(name, berry=_yarn_berry(workspace, name, version)), False
    return Manager("npm"), False


def _yarn_berry(workspace: Path, name: str, version: str) -> bool:
    if (workspace / ".yarnrc.yml").is_file():
        return True
    major = version.split(".", 1)[0]
    return name == "yarn" and major.isdigit() and int(major) >= 2


def _package(workspace: Path) -> dict[str, Any]:
    try:
        data = json.loads((workspace / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}  # the install check reports the broken file
    return data if isinstance(data, dict) else {}
