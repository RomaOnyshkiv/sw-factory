# Architecture decision records

Short records of the decisions that shape fab: the context, the decision, and what it costs.
They were written down on 2026-12-28 (T33) for decisions made while the phases were built; the
phase is named in each. A decision that changes gets a new record that supersedes the old one.

| # | Decision | Phase |
|---|---|---|
| [0001](0001-langgraph-with-mongo-checkpoints.md) | LangGraph state machine with MongoDB checkpoints | 2 |
| [0002](0002-goose-everywhere-with-a-runner-shim.md) | goose does all AI work; a runner shim in containers | 2, 6 |
| [0003](0003-thin-clients-over-rest.md) | CLI and TUI are thin clients of the REST API | 4 |
| [0004](0004-in-place-delivery-with-worktrees.md) | Local delivery on a new branch through a git worktree | 3 |
| [0005](0005-two-step-fix-with-file-check.md) | FIX proposes before it edits, and the changes are checked | 3 |
| [0006](0006-stack-profiles-as-entry-points.md) | Stacks are profiles loaded from entry points | 3, 7 |
| [0007](0007-flash-approval-per-flash-plan.md) | A flash is approved per flash plan, not per run | 7 |
| [0008](0008-redact-at-every-sink.md) | Redact secrets where text leaves, including the store | 4, 8 |

Template: **Status** · **Context** · **Decision** · **Consequences**.
