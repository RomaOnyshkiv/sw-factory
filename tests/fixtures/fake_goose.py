"""Fake `goose run` for tests: replays a scenario instead of calling a model.

Environment:
  FAKE_GOOSE_SCENARIO  path to a YAML scenario (required)
  FAKE_GOOSE_STATE     directory for turn counter + call log (default: scenario's directory)

Scenario::

    turns:                      # consumed in order, one per invocation
      - expect:                 # optional; a mismatch exits 97 and records the reason
          resume: true
          prompt_contains: "answers"
        stdout: ["line one", "line two"]
        write:                  # paths relative to cwd; dict/list values are written as JSON
          SPEC.md: "# Spec"
          .fab/stage_done.json: {stage: plan, summary: done}
        delete: [old.txt]
        spawn_child_sleep: 30   # start a grandchild that sleeps (process-group kill tests)
        sleep: 0                # seconds to sleep before exiting
        exit_code: 0

Every call is appended to <state>/calls.jsonl as {argv, cwd, prompt, env, turn}.
Running out of turns exits 98.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # in the goose image: scenarios are written as JSON (valid YAML too)
    yaml = None  # type: ignore[assignment]

ENV_SEEN = (
    "GITHUB_TOKEN",
    "JIRA_API_TOKEN",
    "FAB_API_KEYS",
    "FAB_RUNNER_TOKEN",
    "GOOSE_PROVIDER",
    "GOOSE_MODEL",
)


def parse_args(argv: list[str]) -> dict[str, Any]:
    if not argv or argv[0] != "run":
        sys.exit(f"fake goose: unsupported command {argv!r}")
    opts: dict[str, Any] = {"resume": False}
    it = iter(argv[1:])
    for arg in it:
        if arg in ("-n", "--name"):
            opts["name"] = next(it)
        elif arg in ("-i", "--instructions"):
            opts["instructions"] = next(it)
        elif arg in ("-r", "--resume"):
            opts["resume"] = True
        elif arg in ("--provider", "--model", "--max-turns"):
            opts[arg.lstrip("-").replace("-", "_")] = next(it)
        else:
            sys.exit(f"fake goose: unexpected argument {arg!r}")
    return opts


def main() -> int:
    scenario_path = Path(os.environ["FAKE_GOOSE_SCENARIO"])
    state_dir = Path(os.environ.get("FAKE_GOOSE_STATE", scenario_path.parent))
    state_dir.mkdir(parents=True, exist_ok=True)
    opts = parse_args(sys.argv[1:])
    prompt = Path(opts["instructions"]).read_text() if "instructions" in opts else ""

    counter = state_dir / "turn"
    turn = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(turn + 1))
    with (state_dir / "calls.jsonl").open("a") as log:
        log.write(json.dumps({
            "argv": sys.argv[1:], "cwd": os.getcwd(), "prompt": prompt, "turn": turn,
            "opts": opts, "env": {k: os.environ[k] for k in ENV_SEEN if k in os.environ},
        }) + "\n")  # fmt: skip

    text = scenario_path.read_text()
    turns = (yaml.safe_load(text) if yaml is not None else json.loads(text))["turns"]
    if turn >= len(turns):
        print(f"fake goose: no turn #{turn} in scenario", file=sys.stderr)
        return 98
    spec: dict[str, Any] = turns[turn]

    expect = spec.get("expect", {})
    if "resume" in expect and expect["resume"] != opts["resume"]:
        print(f"fake goose: expected resume={expect['resume']}", file=sys.stderr)
        return 97
    if "prompt_contains" in expect and expect["prompt_contains"] not in prompt:
        print(f"fake goose: prompt lacks {expect['prompt_contains']!r}", file=sys.stderr)
        return 97

    for line in spec.get("stdout", []):
        print(line, flush=True)
    for rel, content in (spec.get("write") or {}).items():
        target = Path(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content if isinstance(content, str) else json.dumps(content))
    for rel in spec.get("delete", []):
        Path(rel).unlink(missing_ok=True)
    if child := spec.get("spawn_child_sleep"):
        proc = subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({child})"])  # noqa: S603
        (state_dir / "child.pid").write_text(str(proc.pid))
    time.sleep(float(spec.get("sleep", 0)))
    return int(spec.get("exit_code", 0))


if __name__ == "__main__":
    sys.exit(main())
