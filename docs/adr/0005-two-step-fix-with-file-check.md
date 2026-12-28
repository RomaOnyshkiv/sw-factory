# 0005: FIX proposes before it edits, and the changes are checked

**Status:** accepted (Phase 3)

**Context.** After a failed verify, an agent may "fix" things by widening scope: new
dependencies, rewriting unrelated code, deleting tests. The human approved a plan, and changes
beyond it need their consent. goose cannot be trusted to judge or report its own scope.

**Decision.** Each fix attempt has two goose turns:
1. **Propose** (no edits): `.fab/fix_proposal.json` with `in_scope`, `files` and `reason`.
   The proposal is stored on the run in MongoDB, so goose cannot approve it itself. An
   out-of-scope proposal waits for `scope_expansion` approval.
2. **Apply.** Then the **file check**: every file changed since the tree recorded at the
   attempt's start (a private-index snapshot, which moves no ref) must be covered by the
   accepted proposal. Otherwise goose must revert or propose the rest.

The **test guard** separately fails any gate where tests were deleted, reduced or skipped.

**Consequences.**
- Out-of-scope edits cannot slip through, even when goose misreports.
- One extra goose turn per attempt.
- Build output must not count as a change: fab-wide noise and each stack's `noise` globs are
  excluded from snapshots and commits.
