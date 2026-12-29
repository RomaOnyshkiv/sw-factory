"""Hardware-in-the-loop (SPEC §2a "ESP32 rules", T31).

With ``FAB_HIL_ENABLED`` and ``FAB_HIL_PORT``, VERIFY ends, once every other check has passed,
by asking for a ``hil_flash`` approval: a *flash plan* that names the port, every file that will
be written to the board (with size and sha256) and every command. Only an approval of that exact
plan (its id is a hash over all of it) lets the HIL checks run; after a fix changes the firmware
the plan id changes and the human is asked again. A rejection skips HIL for that plan.

The plan comes from the profile's optional ``hil(workspace, port) -> HilSteps`` hook.

Hard rule, enforced here on every argument before anything runs: nothing that names eFuses,
secure boot or flash encryption is ever executed (SPEC "Never"). The HIL test code itself is
project code; the prompt forbids the same there.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from fab.stacks.base import CheckSpec, HilSteps, StackProfile

FORBIDDEN = re.compile(
    r"efuse|espsecure|secure[-_ ]?boot|secure[-_](?:encrypt|decrypt|sign|generate|digest)"
    r"|flash[-_ ]?encrypt|--encrypt|encrypt[-_]flash|burn[-_]?key|write[-_]protect",
    re.IGNORECASE,
)
PLAN_MARKER = "flash plan"


class HilRefused(Exception):
    """A HIL command would touch eFuses, secure boot or flash encryption."""


def guard(spec: CheckSpec) -> CheckSpec:
    for arg in spec.command:
        if FORBIDDEN.search(arg):
            raise HilRefused(
                f"refused HIL command {spec.name!r}: argument {arg!r} touches eFuses, secure boot "
                "or flash encryption, which fab never does"
            )
    return spec


@dataclass(frozen=True)
class PlannedFile:
    name: str
    size: int
    sha256: str


@dataclass(frozen=True)
class FlashPlan:
    id: str
    stack: str
    port: str
    files: tuple[PlannedFile, ...]
    checks: tuple[CheckSpec, ...]

    def describe(self) -> str:
        """The approval text. Its first line carries the plan id the decision is matched by."""
        lines = [
            f"{PLAN_MARKER} {self.id}: write to the {self.stack} board on {self.port} and run "
            "its hardware tests.",
            "",
            f"Build files the flash uses ({len(self.files)}; approval covers these exact bytes):",
            *(f"- {f.name} ({f.size} bytes, sha256 {f.sha256})" for f in self.files),
            "",
            "Commands:",
            *(f"- {c.name}: {' '.join(c.command)}" for c in self.checks),
            "",
            "Approve to flash and test; reject to finish verification without the board.",
            "eFuses, secure boot and flash encryption are never touched.",
        ]
        return "\n".join(lines)


def plan_for(profile: StackProfile, workspace: Path, port: str) -> FlashPlan | None:
    """The flash plan for this workspace, or ``None`` if the stack has no HIL steps."""
    hook = getattr(profile, "hil", None)
    if not callable(hook):
        return None
    steps: HilSteps = hook(workspace, port)
    if not steps.checks:
        return None
    checks = tuple(guard(spec) for spec in steps.checks)
    root = workspace.resolve()
    files: list[PlannedFile] = []
    for path in steps.files:
        resolved = Path(path).resolve()
        if not resolved.is_file() or not resolved.is_relative_to(root):
            continue
        data = resolved.read_bytes()
        name = resolved.relative_to(root).as_posix()
        files.append(PlannedFile(name, len(data), hashlib.sha256(data).hexdigest()))
    digest = hashlib.sha256(
        json.dumps(
            {
                "stack": profile.id,
                "port": port,
                "files": [[f.name, f.sha256] for f in files],
                "commands": [list(c.command) for c in checks],
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()[:16]
    return FlashPlan(digest, profile.id, port, tuple(files), checks)


def approved_plan_id(context: str | None) -> str | None:
    """The plan id an interaction's context was written for (see :meth:`FlashPlan.describe`)."""
    match = re.match(rf"{PLAN_MARKER} ([0-9a-f]{{16}}):", context or "")
    return match.group(1) if match else None
