"""Thin async wrapper around the ``git`` CLI (SPEC US-5 local delivery, §3 scope check).

Argument lists only (no shell), the secrets-free child environment, no terminal prompts, and a
timeout on every call. The user's repository is only touched in these ways: ``git init`` plus a
``baseline`` commit when the destination was not a repository yet, ``git worktree add/remove``
and the feature branch itself. Their checked-out branch, index and working tree are never changed.

Build noise (virtualenvs, caches, ``node_modules``) is never committed and never counts as a
change, even in projects without a ``.gitignore``.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from fab.proc import child_env

NOISE_GLOBS = (
    "**/__pycache__/**",
    "**/*.pyc",
    "**/.venv/**",
    "**/node_modules/**",
    "**/.pytest_cache/**",
    "**/.mypy_cache/**",
    "**/.ruff_cache/**",
    "**/.gradle/**",
    "**/.pio/**",
    "**/managed_components/**",  # ESP-IDF Component Manager downloads
    "**/build-linux/**",  # ESP-IDF host-test builds (fab-idf-host-test)
)
FALLBACK_IDENTITY = ("-c", "user.name=fab", "-c", "user.email=fab@localhost")
SNAPSHOT_INDEX = "fab-snapshot.index"


class GitError(Exception):
    """A git command failed; the message carries the command and git's stderr."""


@dataclass(frozen=True)
class GitResult:
    code: int
    out: str
    err: str


def _pathspec(noise: Sequence[str] = ()) -> list[str]:
    """Everything, minus fab-wide noise and the stack's own build outputs (``noise``)."""
    return ["--", ".", *(f":(exclude,glob){glob}" for glob in (*NOISE_GLOBS, *noise))]


def _literal_prefix(glob: str) -> str:
    """The path a glob starts with before its first wildcard: ``build/**`` -> ``build``."""
    head = re.split(r"[*?\[]", glob, maxsplit=1)[0]
    return head.rstrip("/")


class Git:
    def __init__(self, *, binary: str = "git", timeout_s: float = 300) -> None:
        self.binary = binary
        self.timeout_s = timeout_s

    async def run(
        self, cwd: Path, *args: str, env: dict[str, str] | None = None, check: bool = True
    ) -> GitResult:
        environ = child_env(os.environ) | {"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
        environ |= env or {}
        proc = await asyncio.create_subprocess_exec(
            self.binary,
            *args,
            cwd=cwd,
            env=environ,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=self.timeout_s)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            raise GitError(f"git {' '.join(args)} timed out after {self.timeout_s:g}s") from None
        result = GitResult(
            proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")
        )
        if check and result.code != 0:
            raise GitError(f"git {' '.join(args)} failed ({result.code}): {result.err.strip()}")
        return result

    async def _out(self, cwd: Path, *args: str) -> str:
        return (await self.run(cwd, *args)).out.strip()

    # --- repository facts ---------------------------------------------------------------------

    async def toplevel(self, path: Path) -> Path | None:
        """The work tree root containing ``path``, or ``None`` outside any repository."""
        result = await self.run(path, "rev-parse", "--show-toplevel", check=False)
        if result.code != 0:
            return None
        return await asyncio.to_thread(Path(result.out.strip()).resolve)

    async def head(self, repo: Path) -> str | None:
        result = await self.run(
            repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", check=False
        )
        return result.out.strip() or None

    async def rev(self, repo: Path, ref: str) -> str | None:
        result = await self.run(
            repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False
        )
        return result.out.strip() or None

    async def dirty(self, repo: Path) -> list[str]:
        """``git status --porcelain`` lines: modified, staged and untracked files."""
        out = await self._out(repo, "status", "--porcelain", "--untracked-files=normal")
        return [line for line in out.splitlines() if line.strip()]

    async def branch_exists(self, repo: Path, branch: str) -> bool:
        result = await self.run(
            repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False
        )
        return result.code == 0

    # --- changes --------------------------------------------------------------------------------

    async def init(self, path: Path, *, branch: str = "main") -> None:
        await self.run(path, "init", "--quiet", f"--initial-branch={branch}")

    async def _noise(self, cwd: Path, noise: Sequence[str]) -> list[str]:
        """``noise`` minus globs whose path the project already ignores.

        git refuses an exclude pathspec that names an ignored path (``build/**`` with ``build/``
        in .gitignore), and such a path is never added anyway. Globs starting with a wildcard
        (all of ``NOISE_GLOBS``) never trip this. Asked against the real index, so a tracked
        file under an ignored directory keeps its exclusion.
        """
        prefixes = {glob: _literal_prefix(glob) for glob in noise}
        named = sorted({p for p in prefixes.values() if p})
        if not named:
            return list(noise)
        result = await self.run(cwd, "check-ignore", "--", *named, check=False)
        if result.code not in (0, 1):
            raise GitError(f"git check-ignore failed ({result.code}): {result.err.strip()}")
        ignored = set(result.out.splitlines())
        return [glob for glob, prefix in prefixes.items() if prefix not in ignored]

    async def commit_all(
        self, cwd: Path, message: str, *, allow_empty: bool = False, noise: Sequence[str] = ()
    ) -> str | None:
        """Stage everything except build noise and commit it; ``None`` when there was nothing."""
        await self.run(cwd, "add", "--all", *_pathspec(await self._noise(cwd, noise)))
        staged = await self.run(cwd, "diff", "--cached", "--quiet", check=False)
        if staged.code == 0 and not allow_empty:
            return None
        await self.run(
            cwd, *await self._identity(cwd), "commit", "--quiet", "--allow-empty", "-m", message
        )
        return await self._out(cwd, "rev-parse", "HEAD")

    async def snapshot(self, cwd: Path, *, noise: Sequence[str] = ()) -> str:
        """Tree id of the working tree as it is now (noise excluded), via a private index.

        Neither the real index nor any ref changes; the tree object only lands in the object db.
        """
        index = Path(cwd, await self._out(cwd, "rev-parse", "--git-path", SNAPSHOT_INDEX))
        env = {"GIT_INDEX_FILE": str(index)}
        spec = _pathspec(await self._noise(cwd, noise))
        try:
            await asyncio.to_thread(index.unlink, missing_ok=True)
            await self.run(cwd, "add", "--all", *spec, env=env)
            return (await self.run(cwd, "write-tree", env=env)).out.strip()
        finally:
            await asyncio.to_thread(index.unlink, missing_ok=True)

    async def changed_files(self, cwd: Path, since: str, *, noise: Sequence[str] = ()) -> list[str]:
        """Paths that differ between tree/commit ``since`` and the working tree now."""
        now = await self.snapshot(cwd, noise=noise)
        out = await self._out(cwd, "diff-tree", "-r", "--name-only", "--no-renames", since, now)
        return sorted(line for line in out.splitlines() if line)

    async def patch(self, cwd: Path, base: str) -> str:
        """Binary-safe diff from ``base`` to the working tree (noise excluded)."""
        now = await self.snapshot(cwd)
        return (await self.run(cwd, "diff", "--binary", base, now)).out

    # --- worktrees and branches -----------------------------------------------------------------

    async def worktree_add(self, repo: Path, path: Path, branch: str, base: str) -> None:
        await self.run(repo, "worktree", "add", "--quiet", "-b", branch, str(path), base)

    async def worktree_remove(self, repo: Path, path: Path) -> None:
        await self.run(repo, "worktree", "remove", "--force", str(path))
        await self.run(repo, "worktree", "prune")

    async def switch_create(self, repo: Path, branch: str) -> None:
        await self.run(repo, "switch", "--quiet", "--create", branch)

    async def delete_branch(self, repo: Path, branch: str) -> None:
        await self.run(repo, "branch", "--quiet", "-D", branch)

    # --- helpers --------------------------------------------------------------------------------

    async def _identity(self, cwd: Path) -> tuple[str, ...]:
        """Use the repository's own author; fall back to ``fab`` only when none is configured."""
        result = await self.run(cwd, "config", "user.email", check=False)
        return () if result.out.strip() else FALLBACK_IDENTITY
