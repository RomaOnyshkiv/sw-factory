"""Git hosting behind one interface (SPEC §5): clone, push a feature branch, open a PR.

v1 ships :class:`~fab.integrations.github.GitHubProvider`; GitLab or Bitbucket would implement
the same protocol. Every provider refuses to push anything but a ``feature/...`` branch, and never
the repository's default branch (SPEC §8).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

FEATURE_PREFIX = "feature/"
_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")


class ProviderError(Exception):
    """A hosting call failed. The message is safe to show and never carries a credential."""


@dataclass(frozen=True)
class RepoRef:
    owner: str
    name: str

    @classmethod
    def from_url(cls, url: str) -> RepoRef:
        """From a normalised destination, ``https://github.com/<owner>/<repo>``."""
        owner, _, name = url.removeprefix("https://github.com/").partition("/")
        if not (_NAME.match(owner) and _NAME.match(name)) or name in {".", ".."}:
            raise ProviderError(f"not a GitHub repository URL: {url}")
        return cls(owner, name)

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.name}"


def check_pushable(branch: str, default_branch: str) -> None:
    """SPEC §8: only ``feature/...`` branches, never the default branch."""
    if branch == default_branch or branch in {"main", "master"}:
        raise ProviderError(f"refusing to push to the default branch {branch}")
    if not branch.startswith(FEATURE_PREFIX) or ".." in branch or branch.endswith("/"):
        raise ProviderError(f"refusing to push {branch}: only feature/... branches are pushed")


class GitProvider(Protocol):
    async def clone(self, repo: RepoRef, dest: Path) -> None:
        """Clone the repository's default branch into ``dest`` (which must not exist yet)."""
        ...

    async def default_branch(self, repo: RepoRef) -> str: ...

    async def branch_exists(self, repo: RepoRef, branch: str) -> bool:
        """Whether the remote already has ``branch``."""
        ...

    async def push_branch(self, repo: RepoRef, workdir: Path, branch: str) -> None:
        """Push ``branch`` from ``workdir`` to the same name on the remote; never forced."""
        ...

    async def open_pr(self, repo: RepoRef, *, branch: str, base: str, title: str, body: str) -> str:
        """Open (or find the already open) pull request for ``branch``; returns its URL."""
        ...

    async def pr_url(self, repo: RepoRef, branch: str) -> str | None:
        """The URL of the open pull request for ``branch``, if there is one."""
        ...
