"""Pytest helpers around the fake goose."""

from __future__ import annotations

import json
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

FAKE_GOOSE = Path(__file__).with_name("fake_goose.py")


@dataclass
class FakeGoose:
    bin: Path
    scenario: Path
    state: Path

    def set_turns(self, *turns: dict[str, Any]) -> None:
        self.scenario.write_text(yaml.safe_dump({"turns": list(turns)}))

    def calls(self) -> list[dict[str, Any]]:
        log = self.state / "calls.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def child_pid(self) -> int:
        return int((self.state / "child.pid").read_text())


def make_fake_goose(root: Path) -> FakeGoose:
    """Create an executable `goose` wrapper that runs the fake with this interpreter."""
    root.mkdir(parents=True, exist_ok=True)
    scenario, state = root / "scenario.yaml", root / "state"
    wrapper = root / "goose"
    wrapper.write_text(
        "#!/bin/sh\n"
        f'FAKE_GOOSE_SCENARIO="{scenario}" FAKE_GOOSE_STATE="{state}" '
        f'exec "{sys.executable}" "{FAKE_GOOSE}" "$@"\n'
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    fake = FakeGoose(bin=wrapper, scenario=scenario, state=state)
    fake.set_turns()
    return fake
