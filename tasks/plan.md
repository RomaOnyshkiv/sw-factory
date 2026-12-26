# Implementation Plan: sw-factory (`fab`)

> Source of truth: [`SPEC.md`](../SPEC.md) (approved 2026-12-25). Task checklist: [`todo.md`](todo.md).

## Overview
We build the fabric (a Python service plus the `fab` CLI, a TUI and a REST API) in vertical slices.
The riskiest parts come first: goose control, and pause/resume through LangGraph with a Mongo checkpointer.
Then comes one full happy path: **prompt → Python project → local folder**, driven by a fake goose.
After that, the other channels, GitHub/Jira, Docker/k3d, and finally the remaining stacks (Java, Node, Rust, ESP32 ×4) as plug-in profiles.

## Architecture Decisions (from SPEC + this plan)
- **The LangGraph state graph is the only orchestrator.** Every human gate uses `interrupt()`, and resuming goes through
  `Command(resume=...)`. `langgraph-checkpoint-mongodb` persists the state, so a restart never loses a run.
- **goose is non-interactive.** We use `goose run --name <session> -i <file>` and continue with `--resume --name <session>`.
  `--provider`/`--model` are passed **only** when `FAB_GOOSE_PROVIDER` / `FAB_GOOSE_MODEL` are set (verified on goose 1.64).
- **File protocol between goose and the fabric** (in `<workspace>/.fab/`): `questions.json`, `fix_proposal.json`, `stage_done.json`.
  The fabric checks it against a JSON schema. If it is invalid, goose gets one repair turn; after that the run fails.
- **Checks run in the fabric process, not through goose.** The fabric runs the stack profile's check commands itself, so the
  pass/fail result can be trusted (goose cannot claim success it didn't earn). In docker/k8s mode they run through the goose_runner `/exec` endpoint.
- **The CLI and TUI only talk to the REST API.** The CLI starts `fab --serve` in the background in local mode if `/healthz` doesn't answer.
- **Fake goose** (`tests/fixtures/fake_goose.py`) is a script that follows a scenario file and behaves like the goose CLI. It is the backbone of the
  integration and e2e tests. It can be swapped in with `FAB_GOOSE_BIN`.
- **Python:** `requires-python >=3.13` (minimum 3.13). CI tests 3.13 and 3.14, and the containers use 3.13.

## Dependency Graph

```
T1 scaffold ─► T1a Jenkinsfile
   └────────► T2 config ─► T3 domain ─► T4 mongo repos
                                 │              │
                                 ▼              ▼
                        T5 goose executor   T6 LangGraph skeleton + checkpointer   ◄── high risk, early
                                 └──────┬───────┘
                                        ▼
            T7 stack base+python ─► T8 sources ─► T9 PLAN ─► T10 BUILD ─► T11 VERIFY/FIX ─► T12 local delivery ─► T13 worker
                                                                                                                  │
                     ┌─────────────────────────────────┬─────────────────────────┬─────────────────────────────┤
                     ▼                                 ▼                         ▼                             ▼
              T14 REST API ─► T15 logs/artifacts   T18 notifications     T19 GitHub provider           T20 Jira
                     │
                     ▼
              T16 client + CLI ─► T17 TUI
                     │
                     ▼
              T21 goose_runner + RemoteExecutor ─► T22 images + compose ─► T23 k3d ─► T24 multi-arch CI
                                                          │
                                ┌───────────┬─────────────┼──────────────┬──────────────┬──────────────┐
                                ▼           ▼             ▼              ▼              ▼              ▼
                             T25 java    T26 node     T27 rust     T28 esp32-mpy/cpy  T29 esp32-idf  T30 esp32-pio
                                                                                          │
                                                                                          ▼
                                                                            T31 HIL flash ─► T32 plugin entry-point
                                                                                                   │
                                                                                                   ▼
                                                                                     T33 hardening + docs + Pi run
```

## Phases and Checkpoints

### Phase 1: Foundation (T1–T4)
Scaffold, config, domain model + state transitions, Mongo repositories.
**Checkpoint 1:** `uv run ruff check`, `mypy`, unit and integration tests are green. `fab --version` and `fab --config` work.

### Phase 2: Risk spikes (T5–T6)
goose executor with the file protocol, and a LangGraph skeleton with stub nodes that pauses and resumes across a process restart.
**Checkpoint 2 (review with human):** a demo of a stub run that pauses at `awaiting_approval`, gets killed, restarts, gets approved and finishes.
If the LangGraph Mongo checkpointer or goose `--resume` turns out unusable, we revisit the design here, before building on top of it.

### Phase 3: Happy path, local + Python (T7–T13)
A real PLAN/BUILD/VERIFY/FIX/DELIVER for the `python` stack to a local folder, driven by the fake goose and run through the engine API.
**Checkpoint 3 (review with human):** the engine-level e2e test covers SC-1, 5, 6, 8 and 18, plus one **real goose** smoke run on a tiny Python requirement.

### Phase 4: Channels (T14–T18)
REST, logs/artifacts, CLI, TUI, notifications.
**Checkpoint 4:** SC-4, 7 and 11 pass through all three channels. The CLI e2e test runs `fab --prompt … --dest …` end to end.

### Phase 5: Integrations (T19–T20)
GitHub provider (push + PR), Jira (fetch, comment, transition).
**Checkpoint 5:** SC-2 and SC-3 against mocks, plus a manual run on a sandbox GitHub repo and Jira project (needs your tokens).

### Phase 6: Deployment (T21–T24)
goose_runner shim, images, compose, k3d, multi-arch.
**Checkpoint 6 (review with human):** SC-9 and SC-10 on the Mac (amd64/arm64 emulation) **and on the Raspberry Pi**.

### Phase 7: Stacks (T25–T32)
One profile per task, each with sample `passing`/`failing` projects and a toolchain installer. Then ESP32 HIL and the plug-in test.
**Checkpoint 7 (review with human):** SC-13 to SC-17. HIL runs on the attached ESP32.

### Phase 8: Hardening (T33)
Coverage gate, docs, threat-model pass, full run on the Pi.
**Checkpoint 8:** all success criteria SC-1 to SC-18 met. Ready to tag `v0.1.0`.

## Parallelization
- After T13: **T14, T18, T19 and T20** are independent.
- After T22: **T25–T30** (stack profiles) are independent of each other. Each touches only its own profile, installer and sample projects.
  The only shared file is `Dockerfile.goose`, which loops over `deploy/toolchains/*.sh`, so adding a stack doesn't edit it.
- T17 (TUI) can run alongside T15 and T18 once T16's client exists.
- Must stay in order: T3→T4→T6 (state contract) and T9→T10→T11 (graph nodes share the state schema).

## Risks and Mitigations
| Risk | Impact | Mitigation |
|---|---|---|
| goose doesn't follow the `.fab/*.json` file protocol reliably | High | The fabric validates against a schema, gives one repair turn, and keeps the protocol instructions short and at the end of the prompt. The Checkpoint 3 real-goose smoke run proves it early. **Checked 2026-12-26 (T5):** goose 1.64 with `chatgpt_codex`/`gpt-6-astra` wrote a valid `questions.json`, then after `--resume --name` a valid `stage_done.json`, with no repair turn needed. **Checkpoint 3 (2026-12-26):** a full run (`slugger` prompt, python stack, goose default model) went plan → build → verify → deliver in 3.2 min with no repair turns and no fix attempts; all 8 python checks green (46 unit tests), re-verified on a clean clone of the delivered branch. Re-check when the model changes |
| `langgraph-checkpoint-mongodb` gaps (versions, Python 3.14) | High | Spiked in T6. Fallback: our own `BaseCheckpointSaver` on PyMongo (~150 LOC) |
| A goose "success" is not really a success | High | Pass/fail comes only from checks the fabric runs (decision above). Deleting or skipping tests is detected by diffing the test files and counting test cases |
| Goose image with all stacks is ~6–8 GB, and the build is slow on the Pi | Med | Toolchain caches on a volume, buildx cache, `FAB_STACKS` to narrow. Multi-arch images are built in CI and pulled on the Pi rather than built there |
| ESP-IDF linux-target and QEMU support on arm64 | Med | T29 checks it on the Pi. Fallback: host-only Unity tests plus build check, with HIL as the real runtime test |
| USB passthrough of the ESP32 in k3d | Med | HIL is supported in local and docker first. k3d HIL uses a hostPath `/dev/ttyUSB0` plus a privileged goose pod behind a flag, and is documented as experimental |
| Long-running LLM stages time out or hang | Med | `FAB_STAGE_TIMEOUT_MIN`, goose `--max-turns`, and heartbeat events. Cancel kills the goose process group |
| Jenkins agent on the Pi lacks Docker or testcontainers access, or is slow | Med | The pipeline checks for Docker and skips integration tests with a visible UNSTABLE mark if it isn't there. Caches the uv and buildx layers. Heavy stack tests only run on `main` and on PR branches |
| Secrets leak into prompts or logs | High | A `SecretStr` config plus one shared redaction filter on every log/event sink. Git tokens go through a credential helper and never into URLs or prompts |

## Decisions
1. **CI:** GitHub Actions on `RomaOnyshkiv/sw-factory` (QEMU for arm64 image builds) **plus Jenkins on the Raspberry Pi**.
   A `Jenkinsfile` multibranch pipeline builds **any branch** natively on arm64 (T1a, extended in T24).
2. **Workflow for this repo:** **one feature branch + PR per phase**, e.g. `feature/phase_1_foundation`.
   The PR opens at the phase checkpoint, and the human reviews and merges it.

## Open Questions
None.
