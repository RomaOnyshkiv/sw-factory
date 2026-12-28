"""Build artifacts of a verified run (SPEC §2a "Deliverables for firmware", T29).

A stack profile may define ``artifacts(workspace) -> list[Path]``: the files a passing build
leaves that are worth keeping (firmware ``.bin``/``.elf``, flasher arguments). After VERIFY passes,
they are copied out of the workspace to ``FAB_WORKSPACE_ROOT/<task>/<run>.artifacts/`` and
recorded on the run with their sha256 and size. They are never committed, survive the workspace's
release, and ``GET /tasks/{id}/artifacts/{name}`` serves them (it only serves files under
``FAB_WORKSPACE_ROOT/<task>``).
"""

from __future__ import annotations

import hashlib
import shutil
from collections.abc import Iterable
from pathlib import Path

from fab.domain.models import Artifact
from fab.stacks.base import StackProfile

CHUNK = 1 << 20


def wanted(profile: StackProfile, workspace: Path) -> list[Path]:
    """The profile's artifact files that exist inside the workspace (none if it has no hook)."""
    hook = getattr(profile, "artifacts", None)
    if not callable(hook):
        return []
    root = workspace.resolve()
    found: list[Path] = []
    for path in hook(workspace):
        resolved = Path(path).resolve()
        if resolved.is_file() and resolved.is_relative_to(root) and resolved not in found:
            found.append(resolved)  # a symlink out of the workspace is not an artifact
    return found


def artifacts_dir(workspace_root: Path, task_id: str, run_id: str) -> Path:
    return workspace_root.expanduser().resolve() / task_id / f"{run_id}.artifacts"


def collect(files: Iterable[Path], dest: Path, *, taken: Iterable[str] = ()) -> list[Artifact]:
    """Copy ``files`` into ``dest`` and describe them. Names stay unique: a clash gets a prefix
    from its parent folder (``bootloader-app.bin``); names already in ``taken`` are skipped."""
    dest.mkdir(parents=True, exist_ok=True)
    already = set(taken)  # recorded on the run before (a repeated verify): not again
    used: set[str] = set()
    recorded: list[Artifact] = []
    for path in files:
        name = path.name if path.name not in used else f"{path.parent.name}-{path.name}"
        if name in used or name in already:
            continue
        used.add(name)
        target = dest / name
        shutil.copyfile(path, target)
        recorded.append(
            Artifact(
                name=name, path=str(target), sha256=_sha256(target), size=target.stat().st_size
            )
        )
    return recorded


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()
