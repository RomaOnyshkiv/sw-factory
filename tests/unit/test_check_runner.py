from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest

from fab.domain.enums import CheckKind
from fab.domain.models import Check
from fab.engine.checks import (
    EXIT_CANCELLED,
    EXIT_NOT_FOUND,
    EXIT_TIMEOUT,
    LocalCheckRunner,
    summarize,
)
from fab.proc import child_env
from fab.stacks.base import CheckSpec

PY = sys.executable


def spec(
    code: str,
    *,
    kind: CheckKind = CheckKind.UNIT,
    name: str = "check",
    ok: tuple[int, ...] = (0,),
    timeout_s: float | None = None,
) -> CheckSpec:
    return CheckSpec(
        name=name, kind=kind, command=(PY, "-c", code), ok_exit_codes=ok, timeout_s=timeout_s
    )


async def test_passing_check_records_output_and_duration(tmp_path: Path) -> None:
    lines: list[str] = []
    check = await LocalCheckRunner().run(
        spec("import os; print('hello'); print(os.getcwd())"), tmp_path, on_output=lines.append
    )
    assert check.passed
    assert check.exit_code == 0
    assert check.command == [PY, "-c", "import os; print('hello'); print(os.getcwd())"]
    assert lines == ["hello", str(tmp_path.resolve())] or lines == ["hello", str(tmp_path)]
    assert check.log_tail.splitlines()[0] == "hello"
    assert check.duration_s >= 0


async def test_failing_check_keeps_stderr_in_the_tail(tmp_path: Path) -> None:
    check = await LocalCheckRunner().run(
        spec("import sys; print('boom', file=sys.stderr); sys.exit(3)"), tmp_path
    )
    assert not check.passed
    assert check.exit_code == 3
    assert "boom" in check.log_tail


async def test_extra_ok_exit_codes_count_as_pass(tmp_path: Path) -> None:
    check = await LocalCheckRunner().run(spec("raise SystemExit(5)", ok=(0, 5)), tmp_path)
    assert check.passed
    assert check.ok_exit_codes == [0, 5]


async def test_log_tail_keeps_only_the_last_lines_and_bytes(tmp_path: Path) -> None:
    runner = LocalCheckRunner(tail_lines=3)
    check = await runner.run(spec("for i in range(10): print(i)"), tmp_path)
    assert check.log_tail == "7\n8\n9"

    runner = LocalCheckRunner(tail_bytes=10)
    check = await runner.run(spec("print('x' * 50)"), tmp_path)
    assert check.log_tail == "…" + "x" * 10


async def test_missing_binary_is_a_failed_check_not_a_crash(tmp_path: Path) -> None:
    missing = CheckSpec(name="lint", kind=CheckKind.STATIC, command=("no-such-tool-xyz", "."))
    check = await LocalCheckRunner().run(missing, tmp_path)
    assert check.exit_code == EXIT_NOT_FOUND
    assert not check.passed
    assert "command not found: no-such-tool-xyz" in check.log_tail


async def test_missing_binary_with_a_file_on_path_does_not_blame_the_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    not_a_dir = tmp_path / "java"
    not_a_dir.write_text("")
    monkeypatch.setenv("PATH", f"{os.environ['PATH']}{os.pathsep}{not_a_dir}")
    missing = CheckSpec(name="lint", kind=CheckKind.STATIC, command=("no-such-tool-xyz", "."))
    check = await LocalCheckRunner().run(missing, tmp_path)
    assert check.exit_code == EXIT_NOT_FOUND
    assert "command not found: no-such-tool-xyz" in check.log_tail


async def test_missing_workspace_is_a_failed_check(tmp_path: Path) -> None:
    check = await LocalCheckRunner().run(spec("pass"), tmp_path / "nope")
    assert check.exit_code == EXIT_NOT_FOUND


async def test_workspace_that_is_a_file_is_a_failed_check(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("")
    check = await LocalCheckRunner().run(spec("pass"), tmp_path / "file")
    assert check.exit_code == EXIT_NOT_FOUND
    assert "not a directory" in check.log_tail


async def test_timeout_kills_the_whole_process_group(tmp_path: Path) -> None:
    pidfile = tmp_path / "child.pid"
    code = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pidfile)!r}, 'w').write(str(child.pid))\n"
        "print('started', flush=True)\n"
        "time.sleep(60)\n"
    )
    started = time.monotonic()
    check = await LocalCheckRunner(kill_grace_s=1).run(spec(code, timeout_s=1.5), tmp_path)
    assert time.monotonic() - started < 10
    assert check.exit_code == EXIT_TIMEOUT
    assert "timed out after 2s" in check.log_tail
    assert "started" in check.log_tail
    child = int(pidfile.read_text())
    await asyncio.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)


async def test_default_timeout_applies_when_spec_has_none(tmp_path: Path) -> None:
    runner = LocalCheckRunner(default_timeout_s=0.5, kill_grace_s=1)
    check = await runner.run(spec("import time; time.sleep(30)"), tmp_path)
    assert check.exit_code == EXIT_TIMEOUT


async def test_cancel_event_stops_the_check(tmp_path: Path) -> None:
    cancel = asyncio.Event()
    runner = LocalCheckRunner(kill_grace_s=1)
    task = asyncio.create_task(
        runner.run(spec("import time; time.sleep(30)"), tmp_path, cancel=cancel)
    )
    await asyncio.sleep(0.3)
    cancel.set()
    check = await asyncio.wait_for(task, timeout=10)
    assert check.exit_code == EXIT_CANCELLED
    assert "cancelled" in check.log_tail


async def test_task_cancellation_kills_the_child(tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    code = f"import os, time; open({str(pidfile)!r}, 'w').write(str(os.getpid())); time.sleep(30)"
    task = asyncio.create_task(LocalCheckRunner(kill_grace_s=1).run(spec(code), tmp_path))
    for _ in range(50):
        if pidfile.exists() and pidfile.read_text():
            break
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)


async def test_child_does_not_see_fabric_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAB_API_KEYS", "admin:secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("KEEP_ME", "1")
    names = {"FAB_API_KEYS", "GITHUB_TOKEN", "KEEP_ME"}
    code = f"import os; print(sorted(k for k in os.environ if k in {names!r}))"
    check = await LocalCheckRunner().run(spec(code), tmp_path)
    assert check.log_tail == "['KEEP_ME']"


async def test_run_all_runs_in_order_and_stops_after_failed_build(tmp_path: Path) -> None:
    runner = LocalCheckRunner()
    specs = [
        spec("pass", kind=CheckKind.BUILD, name="build ok"),
        spec("raise SystemExit(1)", kind=CheckKind.UNIT, name="unit fails"),
        spec("pass", kind=CheckKind.STATIC, name="lint"),
    ]
    results = await runner.run_all(specs, tmp_path)
    assert [(c.name, c.passed) for c in results] == [
        ("build ok", True),
        ("unit fails", False),
        ("lint", True),
    ]

    broken = [spec("raise SystemExit(2)", kind=CheckKind.BUILD, name="build"), *specs[1:]]
    assert [c.name for c in await runner.run_all(broken, tmp_path)] == ["build"]


async def test_run_all_stops_when_cancelled(tmp_path: Path) -> None:
    cancel = asyncio.Event()
    cancel.set()
    assert await LocalCheckRunner().run_all([spec("pass")], tmp_path, cancel=cancel) == []


def test_summarize() -> None:
    ok = Check(name="ruff", kind=CheckKind.STATIC, command=["ruff"], exit_code=0, duration_s=0)
    bad = Check(
        name="pytest unit",
        kind=CheckKind.UNIT,
        command=["uv", "run", "pytest"],
        exit_code=1,
        duration_s=1,
        log_tail="E assert 5 == 6",
    )
    assert summarize([ok]) == "All checks passed."
    report = summarize([ok, bad])
    assert report.startswith("### unit: pytest unit (exit 1)")
    assert "`uv run pytest`" in report
    assert "E assert 5 == 6" in report
    assert "ruff" not in report


def test_child_env_strips_secrets_and_the_fabric_venv() -> None:
    env = child_env(
        {
            "PATH": os.pathsep.join(["/fab/.venv/bin", "/usr/bin", "/bin"]),
            "VIRTUAL_ENV": "/fab/.venv",
            "PYTHONPATH": "/fab/src",
            "PYTHONHOME": "/x",
            "FAB_MONGO_URI": "mongodb://u:p@h",
            "GH_TOKEN": "t",
            "JIRA_API_TOKEN": "t",
            "HOME": "/home/u",
        }
    )
    assert env == {"PATH": os.pathsep.join(["/usr/bin", "/bin"]), "HOME": "/home/u"}


def test_child_env_without_path_or_venv() -> None:
    assert child_env({"VIRTUAL_ENV": "/v", "HOME": "/h"}) == {"HOME": "/h"}
    assert child_env({"PATH": "/a"}) == {"PATH": "/a"}
