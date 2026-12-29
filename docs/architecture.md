# Architecture

How a `fab` task runs, from submission to delivery. [SPEC.md](../SPEC.md) is the full
reference (§3 architecture, §4 interfaces). This document is the map, and the
[ADRs](adr/) record why it is built this way.

## Components

```
   fab CLI      fab TUI      REST clients
      └──────────┬──────────────┘
                 │ HTTP  /api/v1  (bearer API key)
      ┌──────────▼───────────────────────────────────┐
      │ fabric  (fab --serve)                         │
      │   FastAPI app ── TaskService ── MongoDB       │
      │   Worker ── Engine (LangGraph) ── Stages      │──► goose      (local subprocess, or the
      │   Notifier (webhook, desktop, Jira)           │──► checks      goose-runner HTTP shim in
      │   GitHub / Jira / git integrations            │                docker / k8s)
      └───────────────────────────────────────────────┘
                 │                         │
             MongoDB             FAB_WORKSPACE_ROOT/<task>/<run>  (worktree or clone, run log,
       tasks, runs, interactions,          artifacts, saved patches)
       events, LangGraph checkpoints
```

- **Channels** (`fab.cli`, `fab.tui`, `fab.api`) only talk HTTP to the fabric through
  `fab.client.FabClient`, so all three behave the same in every mode. In local mode the CLI starts
  the server itself when it is not running ([ADR 0003](adr/0003-thin-clients-over-rest.md)).
- **TaskService** (`fab.services.tasks`) handles every request: submit, list, answer, decide,
  cancel, retry. It only *records* in MongoDB; it never runs a stage.
- **Worker** (`fab.engine.worker`) claims queued tasks with an atomic lease in MongoDB and runs
  at most `FAB_MAX_CONCURRENT_RUNS` of them. A task waiting for a human gives its slot back. A
  heartbeat renews the lease and turns a cancel request into killing goose and the checks. On
  start, the worker recovers what a crash left behind.
- **Engine** (`fab.engine.graph`) is a LangGraph state graph with a MongoDB checkpointer, so a
  run continues after a restart ([ADR 0001](adr/0001-langgraph-with-mongo-checkpoints.md)).
- **Stages** (`fab.engine.nodes`): plan, build, verify, fix, deliver, plus intake (source,
  workspace, stack). Each stage is a plain async callable that returns a result: `Done`,
  `NeedInput`, `NeedScopeApproval`, `NeedFlashApproval`, `VerifyReport`, or a raised
  `StageFailed`.
- **Executors**: `GooseExecutor` runs goose turns and `CheckRunner` runs check commands. Each
  has a local implementation (subprocess, own process group) and a remote one (the
  `goose_runner` shim in the goose container), and one contract suite covers both
  ([ADR 0002](adr/0002-goose-everywhere-with-a-runner-shim.md)).
- **Stack profiles** (`fab.stacks`) tell the engine how to detect, build, test and analyse a
  kind of project. They are loaded from the `fab.stacks` entry point group
  ([ADR 0006](adr/0006-stack-profiles-as-entry-points.md)).

## A run, stage by stage

| Stage | What happens | Stops for a human when |
|---|---|---|
| intake | Loads the source (prompt, file, Jira) and hashes it. Prepares the workspace: a worktree on a new `feature/...` branch for local destinations, a clone for repositories. Settles the stack (`--stack`, `.fab/stack`, detection, or the plan's choice) and checks its toolchain. | (fails instead: unknown stack, missing tools) |
| plan | goose writes `SPEC.md`, `tasks/plan.md` and `tasks/todo.md`. A missing file gets one corrective turn. | goose writes `.fab/questions.json` (clarification); the plan is ready (`plan_approval`) |
| build | goose implements the plan. Records the test baseline, then runs the build and unit checks as a gate. | goose has questions |
| verify | Runs every check in `CHECK_ORDER` plus the test guard. With HIL on, it ends with the flash plan. | `hil_flash` (approve this exact flash plan) |
| fix | Two goose turns: a *proposal* (no edits), then *apply*. Then the file check: every changed file must be covered by the accepted proposal. | the proposal is out of scope (`scope_expansion`) |
| deliver | Only after a passing verify: commit on the feature branch; for a repository, push it and open a PR. | |

A failed verify goes to FIX, up to `FAB_MAX_FIX_ATTEMPTS` times, then the run fails. The full
status machine, with every allowed transition, is the single table in
`fab/domain/transitions.py` (SPEC §3, "Task statuses").

### Waiting for a human

A stage that needs a human returns a request. The engine stores an `Interaction`, moves the task
to `awaiting_input` (clarifications) or `awaiting_approval` (everything else), and calls
LangGraph's `interrupt()`. The checkpoint holds the run's state. Any channel can answer, through
`POST /tasks/{id}/answer|approve|reject`. The service stores the answer and flags the task, and
the worker resumes the graph. The resume goes to the stage that asked (`after_answer` in
`graph.py`), and that stage reads the answer from MongoDB. Stages are written so that being run
again is safe: a stage that is waiting stays open, and a resumed goose turn continues its own
session.

### Workspaces and delivery

```
FAB_WORKSPACE_ROOT/<task>/<run>/          git worktree (local) or clone (repository), where goose works
FAB_WORKSPACE_ROOT/<task>/<run>.log       run log (beside it, never inside: goose cannot edit it)
FAB_WORKSPACE_ROOT/<task>/<run>.artifacts/  kept build outputs (firmware), served by the API
FAB_WORKSPACE_ROOT/<task>/<run>.patch     undelivered work from a failed run
```

goose runs only with its working directory inside the run's directory. For a local
destination, the worktree shares the user's repository, so delivery is just a commit on the new
branch. The user's checkout, index and current branch are never touched
([ADR 0004](adr/0004-in-place-delivery-with-worktrees.md)).

Build output is never committed and never counted as a change. That covers fab-wide noise
(caches, `node_modules`, `.venv`) and each stack's own output globs (`StackProfile.noise`, such
as `target/` and `build/`).

## Guardrails, and where they live

| Guarantee | Mechanism |
|---|---|
| No build before plan approval | the graph routes PLAN → `request_human(plan_approval)`; BUILD runs only after `approve` |
| Fixes stay in scope | `.fab/fix_proposal.json` is stored on the run (goose cannot approve itself); the file check runs against the tree recorded at the attempt's start ([ADR 0005](adr/0005-two-step-fix-with-file-check.md)) |
| Tests are not deleted or skipped | `engine/test_guard.py`: per-file test and skip counts against a baseline, at every gate |
| Nothing unverified is delivered | DELIVER refuses unless the last VERIFY succeeded |
| No secret leaves | goose and checks get an environment without `FAB_*`, `GITHUB_*`, `GH_*`, `JIRA_*`; the `Redactor` masks configured values and token shapes before text is logged, stored, committed, posted or sent ([ADR 0008](adr/0008-redact-at-every-sink.md)) |
| Boards are flashed only with consent | `hil_flash` for a plan whose id hashes port, files and commands; argument guard against eFuses and secure boot ([ADR 0007](adr/0007-flash-approval-per-flash-plan.md)) |
| One run per task at a time | the worker's lease in MongoDB (atomic claim, heartbeat) |

## Modes

| | local | docker | k8s (k3d) |
|---|---|---|---|
| fabric | `fab --serve` on the host | container | Deployment |
| goose and checks | host subprocesses | goose container, through `goose_runner` (`FAB_RUNNER_TOKEN`) | goose pod, same shim |
| MongoDB | yours (`FAB_MONGO_URI`) | container (volume) | StatefulSet |
| toolchains | whatever the host has (`fab --doctor`) | the goose image (`FAB_STACKS` build arg) | same image |
| local destinations | any path | under `FAB_PROJECTS_DIR`, mounted at the same path | same |

## Data

MongoDB holds `tasks`, `runs`, `interactions`, `events` (the audit trail and the notification
source) and the LangGraph checkpoints. The documents are described in SPEC §3, "Data model".
Domain models are immutable pydantic models. Repositories (`fab.db.repos`) validate updates
against the models and mask secrets in what they store.
