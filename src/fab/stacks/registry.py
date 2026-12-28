"""Stack profile registry: profiles come from the ``fab.stacks`` entry-point group (SPEC §3a).

New languages can therefore ship as separate packages that declare
``[project.entry-points."fab.stacks"] <id> = "pkg.module:Profile"``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from importlib.metadata import EntryPoint, entry_points
from pathlib import Path

from fab.stacks.base import StackProfile

ENTRY_POINT_GROUP = "fab.stacks"
STACK_FILE = Path(".fab") / "stack"
"""A committed file naming the workspace's stack: it wins over detection (SPEC §3a)."""


class StackError(Exception):
    """Unknown, duplicate or broken stack profile."""


class Registry:
    def __init__(self, profiles: Iterable[StackProfile]) -> None:
        self._profiles: dict[str, StackProfile] = {}
        for profile in profiles:
            if profile.id in self._profiles:
                raise StackError(f"duplicate stack profile id {profile.id!r}")
            self._profiles[profile.id] = profile

    @classmethod
    def from_entry_points(
        cls, eps: Iterable[EntryPoint] | None = None, *, enabled: Iterable[str] = ()
    ) -> Registry:
        """Load every installed profile, then keep only ``enabled`` (empty = all)."""
        loaded = [
            _load(ep) for ep in (entry_points(group=ENTRY_POINT_GROUP) if eps is None else eps)
        ]
        return cls(loaded).restrict(enabled)

    def restrict(self, enabled: Iterable[str]) -> Registry:
        """``FAB_ENABLED_STACKS``: keep only these ids; an id with no profile is a config error."""
        wanted = list(enabled)
        if not wanted:
            return self
        unknown = [stack for stack in wanted if stack not in self._profiles]
        if unknown:
            raise StackError(
                f"FAB_ENABLED_STACKS names unknown stack(s) {', '.join(unknown)}; "
                f"installed: {', '.join(self.ids) or 'none'}"
            )
        return Registry(self._profiles[stack] for stack in wanted)

    @property
    def ids(self) -> list[str]:
        return sorted(self._profiles)

    @property
    def profiles(self) -> Mapping[str, StackProfile]:
        return dict(self._profiles)

    def get(self, stack: str) -> StackProfile:
        try:
            return self._profiles[stack]
        except KeyError:
            raise StackError(
                f"stack {stack!r} is not enabled; enabled: {', '.join(self.ids) or 'none'}"
            ) from None

    def detect(self, workspace: Path) -> list[str]:
        """Ids of the enabled profiles that recognise the workspace, sorted.

        ``.fab/stack`` naming an enabled stack decides alone. Otherwise a match drops the stacks
        its profile ``supersedes`` (a MicroPython project is also a Python one).
        """
        pinned = pinned_stack(workspace)
        if pinned in self._profiles:
            return [pinned]
        found = [stack for stack in self.ids if self._profiles[stack].detect(workspace)]
        superseded = {
            other for stack in found for other in getattr(self._profiles[stack], "supersedes", ())
        }
        return [stack for stack in found if stack not in superseded]


def stack_noise(registry: Registry, stack: str | None) -> tuple[str, ...]:
    """The stack's build-output globs (its optional ``noise``): never committed, never counted
    as a change, even when the project has no ``.gitignore`` for them."""
    if stack is None or stack not in registry.profiles:
        return ()
    return tuple(getattr(registry.profiles[stack], "noise", ()))


def pinned_stack(workspace: Path) -> str | None:
    """The stack id in ``.fab/stack`` (its first line), if the file exists."""
    try:
        text = (workspace / STACK_FILE).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    first = text.strip().splitlines()[0].strip() if text.strip() else ""
    return first or None


def _load(ep: EntryPoint) -> StackProfile:
    try:
        obj = ep.load()
        profile = obj() if isinstance(obj, type) else obj
    except Exception as exc:  # a broken plugin must name itself, not crash with a bare traceback
        raise StackError(f"cannot load stack profile {ep.name!r} ({ep.value}): {exc}") from exc
    if not isinstance(profile, StackProfile):
        raise StackError(f"stack profile {ep.name!r} ({ep.value}) does not implement StackProfile")
    if profile.id != ep.name:
        raise StackError(
            f"stack profile {ep.value} has id {profile.id!r} but is registered as {ep.name!r}"
        )
    return profile
