"""Plain-text rendering of API responses for the ``fab`` CLI (no colours: pipes stay clean)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

LIST_HEADER = ("id", "task", "status", "run id")
MAX_CONTEXT_LINES = 40


def table(rows: list[dict[str, Any]]) -> str:
    """``id | task | status | run id``, columns aligned, header first (SPEC US-6)."""
    cells = [LIST_HEADER] + [
        (r["id"], r["task"], r["status"], r.get("run_id") or "-") for r in rows
    ]
    widths = [max(len(str(row[i])) for row in cells) for i in range(len(LIST_HEADER))]
    lines = [
        " | ".join(str(value).ljust(widths[i]) for i, value in enumerate(row)).rstrip()
        for row in cells
    ]
    return "\n".join(lines)


def submitted(detail: dict[str, Any]) -> str:
    task = detail["task"]
    return (
        f"{task['id']} queued: {task['short_name']}\n"
        f"follow it with: fab --logs {task['id']} --follow   (or fab --show {task['id']})"
    )


def _time(value: str | None) -> str:
    if not value:
        return ""
    return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _duration(start: str, end: str | None) -> str:
    if not end:
        return "running"
    seconds = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
    return f"{seconds:.0f}s" if seconds < 120 else f"{seconds / 60:.1f}m"


def _source(source: dict[str, Any]) -> str:
    ref = str(source["ref"])
    if source["type"] == "prompt":
        first = ref.splitlines()[0] if ref else ""
        return f"prompt: {first[:100]}{'…' if len(first) > 100 or '\n' in ref else ''}"
    return f"{source['type']}: {ref}"


def detail(data: dict[str, Any], *, waiting_first: bool = False) -> str:
    """``fab --show`` text; ``waiting_first`` puts an open question/decision on top (TUI)."""
    task, run, it = data["task"], data.get("run"), data.get("interaction")
    out = [f"{task['id']}  {task['short_name']}", ""]
    if it and waiting_first:
        out += [*_interaction(task["id"], it, keys=True), ""]
    fields = [
        ("status", task["status"]),
        ("source", _source(task["source"])),
        ("destination", f"{task['destination']['type']}: {task['destination']['value']}"),
        (
            "stack",
            f"{task['stack']}{' (forced)' if task.get('stack_forced') else ''}"
            if task.get("stack")
            else "not chosen yet",
        ),
        ("branch", task.get("branch") or ""),
        ("pr", task.get("pr_url") or ""),
        ("owner", task["owner"]),
        ("created", _time(task["created_at"])),
        ("updated", _time(task["updated_at"])),
    ]
    if run:
        fields.append(
            (
                "run",
                f"{run['id']} (attempt {run['attempt_no']}, fix attempts {run['fix_attempts']})",
            )
        )
        if run.get("error"):
            fields.append(("error", run["error"]))
    width = max(len(name) for name, _ in fields)
    out += [f"{name.ljust(width)}  {value}" for name, value in fields if value]

    if run and run.get("stage_history"):
        out += ["", "timeline"]
        for st in run["stage_history"]:
            out.append(
                f"  {st['stage']:<8} {st['outcome']:<10} {_time(st['started_at'])}  "
                f"{_duration(st['started_at'], st.get('ended_at'))}"
            )
    if run and run.get("checks"):
        out += ["", "checks"]
        for c in run["checks"]:
            mark = "pass" if c["exit_code"] in c.get("ok_exit_codes", [0]) else "FAIL"
            out.append(
                f"  {mark}  {c['kind']:<11} {c['name']:<22} exit {c['exit_code']:<4} "
                f"{c['duration_s']:.1f}s"
            )
    if run and run.get("artifacts"):
        out += ["", "artifacts"]
        for a in run["artifacts"]:
            out.append(
                f"  {a['name']}  {a['size']} bytes  "
                f"(GET /api/v1/tasks/{task['id']}/artifacts/{a['name']})"
            )
    if it and not waiting_first:
        out += ["", *_interaction(task["id"], it)]
    return "\n".join(out)


def _interaction(task_id: str, it: dict[str, Any], *, keys: bool = False) -> list[str]:
    kind = it["kind"]
    lines: list[str] = []
    if kind == "clarification":
        lines.append(f"waiting for your answer ({it['stage']} asks):")
        lines += [f"  {i}. {q}" for i, q in enumerate(it.get("questions") or [], 1)]
        lines.append(
            "press a to answer"
            if keys
            else f'answer with: fab --answer {task_id} "..."  (or --answer-file a.md)'
        )
        return lines
    lines.append(f"waiting for your decision: {kind.replace('_', ' ')}")
    context = (it.get("context") or "").splitlines()
    shown = context[:MAX_CONTEXT_LINES]
    lines += [f"  {line}" if line else "" for line in shown]
    if len(context) > len(shown):
        lines.append(f"  … {len(context) - len(shown)} more lines")
    lines.append(
        "press y to approve, n to reject"
        if keys
        else f'decide with: fab --approve {task_id}  |  fab --reject {task_id} --comment "..."'
    )
    return lines


def action(verb: str, data: dict[str, Any]) -> str:
    task = data["task"]
    return f"{task['id']} {verb}: now {task['status']}"


def stacks(rows: list[dict[str, Any]], *, doctor: bool) -> str:
    if not doctor:
        return "\n".join(r["id"] for r in rows)
    width = max((len(r["id"]) for r in rows), default=0)
    out = []
    for r in rows:
        state = "ok" if r["available"] else "missing: " + ", ".join(r["missing_tools"])
        out.append(f"{r['id'].ljust(width)}  {state}")
    return "\n".join(out)
