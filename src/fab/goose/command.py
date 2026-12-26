"""The ``goose run`` command line (standard library only: the goose_runner shim uses it too)."""

from __future__ import annotations

from pathlib import Path


def goose_command(
    goose_bin: str,
    session: str,
    prompt_file: Path,
    *,
    resume: bool = False,
    provider: str | None = None,
    model: str | None = None,
    max_turns: int | None = None,
) -> list[str]:
    """One turn (SPEC §3). SC-8: nothing is passed for an unset provider or model."""
    cmd = [goose_bin, "run", "--name", session, "-i", str(prompt_file)]
    if resume:
        cmd.append("--resume")
    if provider:
        cmd += ["--provider", provider]
    if model:
        cmd += ["--model", model]
    if max_turns is not None:
        cmd += ["--max-turns", str(max_turns)]
    return cmd
