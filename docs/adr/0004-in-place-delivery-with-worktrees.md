# 0004: Local delivery on a new branch through a git worktree

**Status:** accepted (Phase 3)

**Context.** A local destination may be an existing repository the developer is working in,
with a checked-out branch and uncommitted changes. fab must deliver there without disturbing
any of it, and goose must never run outside fab's own workspace directory.

**Decision.** For a local destination, intake creates a `git worktree` of the destination
repository under `FAB_WORKSPACE_ROOT/<task>/<run>`, on a new `feature/...` branch from `HEAD`.
- A plain folder or a new path is initialised with a baseline commit first.
- Delivery commits on that branch and removes the worktree.
- A failed run saves its work as `<run>.patch`, then removes the worktree and the branch.
- Repository destinations get a clone instead; delivery pushes the branch and opens a PR.

**Consequences.**
- The developer's checkout, index and current branch are untouched; the result appears as a
  branch.
- goose only sees the worktree. In docker and k8s, local destinations must be under
  `FAB_PROJECTS_DIR`, mounted at the same path.
- A destination inside another repository, or one without commits, is refused.
- Branch names come from `--summary`, the requirements title or the Jira key, with numeric
  suffixes when a name is taken.
