"""Subprocess helpers shared by the goose executor and the check runner.

Every child (goose, check commands) runs with an argument list, in its own process group, and with
an environment that carries none of the fabric's secrets or its own Python virtualenv.
"""

from __future__ import annotations

import contextlib
import os
import signal
from collections.abc import Mapping

_SECRET_PREFIXES = ("FAB_", "GITHUB_", "GH_", "JIRA_")
# The fabric's own interpreter settings must not leak into the project being built: a child
# running `uv sync` or `pytest` should see the project's environment, not the fabric's.
_INTERPRETER_VARS = frozenset({"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME"})


def child_env(environ: Mapping[str, str]) -> dict[str, str]:
    """Environment for children: no fabric secrets/config, no fabric virtualenv."""
    env = {
        k: v
        for k, v in environ.items()
        if not k.startswith(_SECRET_PREFIXES) and k not in _INTERPRETER_VARS
    }
    venv = environ.get("VIRTUAL_ENV")
    if venv and "PATH" in env:
        venv_bin = os.path.join(venv, "bin")
        env["PATH"] = os.pathsep.join(p for p in env["PATH"].split(os.pathsep) if p != venv_bin)
    return env


def kill_group(pgid: int, sig: signal.Signals) -> None:
    """Signal a whole process group; a group that is already gone is not an error."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)
