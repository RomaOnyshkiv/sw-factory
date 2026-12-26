"""Where a run's files live (SPEC §8: goose never runs outside ``FAB_WORKSPACE_ROOT/<task>/<run>``).

``ScratchWorkspaces`` gives every run a fresh, empty directory. Delivery-aware providers come
later behind the same protocol: a git worktree of the local destination (T12) or a clone of the
destination repository (T19).
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from fab.domain.models import Run, Task
from fab.goose.protocol import FAB_DIR


class WorkspaceError(Exception):
    pass


class WorkspaceProvider(Protocol):
    async def prepare(self, task: Task, run: Run) -> Path:
        """Create (or reuse, on resume) the run's workspace and return its absolute path."""
        ...


def run_dir(root: Path, task_id: str, run_id: str) -> Path:
    root = root.expanduser().resolve()
    path = (root / task_id / run_id).resolve()
    if not path.is_relative_to(root) or path == root:
        raise WorkspaceError(f"workspace {path} escapes FAB_WORKSPACE_ROOT {root}")
    return path


def init_fab_dir(workspace: Path) -> Path:
    """Create ``.fab/`` with a ``.gitignore`` so the fabric's files are never committed."""
    fab = workspace / FAB_DIR
    fab.mkdir(parents=True, exist_ok=True)
    ignore = fab / ".gitignore"
    if not ignore.exists():
        ignore.write_text("# fab working files: never committed\n*\n")
    return fab


class ScratchWorkspaces:
    def __init__(self, root: Path) -> None:
        self.root = root

    async def prepare(self, task: Task, run: Run) -> Path:
        path = run_dir(self.root, task.id, run.id)
        path.mkdir(parents=True, exist_ok=True)
        init_fab_dir(path)
        return path
