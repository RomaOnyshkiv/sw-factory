# Task List: sw-factory (`fab`)

> Plan: [`plan.md`](plan.md) · Spec: [`../SPEC.md`](../SPEC.md)
> **Workflow:** one feature branch per phase (`feature/phase_<n>_<name>`). A PR opens at each checkpoint, and the human merges it.
> **Definition of Done (every task):** ruff + mypy clean, new code covered by tests written first (TDD for logic),
> `uv run pytest tests/unit tests/integration` green, no secrets in code/logs, SPEC updated if behaviour changed.

---

## Phase 1: Foundation

- [x] **T1: Project scaffold** (S)
  - Acceptance: `pyproject.toml` (hatchling, deps from SPEC §2, `fab` console script); ruff, mypy, pytest config; `fab --version` prints the version; GitHub Actions workflow running lint, type check and unit tests on 3.13 and 3.14.
  - Verify: `uv sync --all-extras && uv run fab --version && uv run ruff check . && uv run mypy src && uv run pytest -q`
  - Deps: none · Files: `pyproject.toml`, `src/fab/__init__.py`, `src/fab/cli/main.py`, `.github/workflows/ci.yml`, `.gitignore`

- [x] **T2: Config** (S)
  - Acceptance: `Settings` loads every key in SPEC §4 from `.env` or the environment, with secrets as `SecretStr`; `.env.example` is complete; `fab --config` prints the effective config with secrets masked; invalid values (e.g. `FAB_MAX_FIX_ATTEMPTS=0`) fail with a clear message.
  - Verify: `uv run pytest tests/unit/test_config.py`
  - Deps: T1 · Files: `src/fab/config.py`, `.env.example`, `src/fab/cli/main.py`, `tests/unit/test_config.py`

- [x] **T3: Domain model, state machine, naming** (M)
  - Acceptance: pydantic `Task/Run/Interaction/Event` and `Status`/`InteractionKind` enums match SPEC §3; a single `TRANSITIONS` table, with `assert_transition()` rejecting illegal moves; `branch_name()` and `short_name()` follow SPEC US-5 (Jira prefix, ≤10 words, ASCII snake_case, ≤100 chars).
  - Verify: `uv run pytest tests/unit/test_models.py tests/unit/test_naming.py tests/unit/test_transitions.py` (100 % branch coverage on transitions)
  - Deps: T1 · Files: `src/fab/domain/models.py`, `src/fab/domain/naming.py`, `src/fab/domain/transitions.py`, tests

- [x] **T4: Mongo repositories** (M)
  - Acceptance: `TaskRepo`, `RunRepo`, `InteractionRepo`, `EventRepo` on PyMongo async, with indexes (status, created_at); a status update is atomic (compare-and-set on the old status), and every transition writes an event.
  - Verify: `uv run pytest tests/integration/test_repos.py` (testcontainers Mongo)
  - Deps: T2, T3 · Files: `src/fab/db/mongo.py`, `src/fab/db/repos.py`, `tests/integration/conftest.py`, `tests/integration/test_repos.py`

- [x] **T1a: Jenkinsfile (multibranch, any branch)** (S)
  - Acceptance: a declarative `Jenkinsfile` for a Multibranch Pipeline (discovers every branch and PR) on the Pi's arm64 agent.
    Stages: checkout → `uv sync` → ruff → mypy → bandit → unit tests → integration tests (only when Docker is available, otherwise marked UNSTABLE) → JUnit and coverage reports.
    Includes `disableConcurrentBuilds`, a timeout, and cleanup of old builds. No secrets are hard-coded: Jenkins credentials are referenced by ID.
    `docs/ci.md` describes the Jenkins setup (plugins, credentials, multibranch job, webhook or polling).
  - Verify: `docker run --rm -v $PWD:/w -w /w jenkins/jenkinsfile-runner` (or the Jenkins "Replay"/linter: `curl -X POST -F jenkinsfile=<Jenkinsfile $JENKINS_URL/pipeline-model-converter/validate`), plus a manual check that the multibranch job on the Pi builds this phase branch
  - Deps: T1 · Files: `Jenkinsfile`, `docs/ci.md`

### ✅ Checkpoint 1: lint, type check, unit and integration green; `fab --version` and `fab --config` work

---

## Phase 2: Risk spikes

- [x] **T5: GooseExecutor (local) + file protocol + fake goose** (M)
  - Acceptance: `LocalGooseExecutor.run(stage, prompt, workspace, session, resume)` calls `goose run --name … -i …` and adds `--provider/--model` only when they are configured; it streams output to a log sink, kills the process group on cancel or timeout, and parses and validates `.fab/questions.json`, `fix_proposal.json` and `stage_done.json` against a schema; `tests/fixtures/fake_goose.py` follows a scenario YAML.
  - Verify: `uv run pytest tests/unit/test_goose_cmd.py tests/integration/test_goose_executor.py`
  - Deps: T2 · Files: `src/fab/goose/executor.py`, `src/fab/goose/protocol.py`, `tests/fixtures/fake_goose.py`, tests

- [x] **T6: LangGraph skeleton + Mongo checkpointer + interrupts** (M) ⚠️ high risk
  - Acceptance: a graph with stub nodes `intake→plan→approval→build→verify→(fix)→deliver` uses `interrupt()` for the gates; it resumes via `Command(resume=…)`; the state persists in Mongo, so killing the process at `awaiting_approval` and resuming in a new process finishes the run; the node status is mirrored to `TaskRepo`.
  - Verify: `uv run pytest tests/integration/test_graph_resume.py` (runs the resume in a subprocess)
  - Deps: T4, T5 · Files: `src/fab/engine/graph.py`, `src/fab/engine/state.py`, `src/fab/engine/checkpointer.py`, tests

### ✅ Checkpoint 2: demo of a stub run that pauses, restarts and resumes. Review with the human; decide to go or revise the design

---

## Phase 3: Happy path (prompt → python → local)

- [x] **T7: Stack profile base, registry, python profile** (M)
  - Acceptance: `StackProfile` protocol plus `Check` model; a registry loads profiles from the `fab.stacks` entry points and filters them by `FAB_ENABLED_STACKS`; the `python` profile detects projects and builds its check list per SPEC §2a; `doctor()` reports which tools are missing; checks are run by `CheckRunner` (argument lists, timeout, log tail).
  - Verify: `uv run pytest tests/unit/test_stacks_registry.py tests/stacks/test_python.py` (sample `passing`/`failing` projects)
  - Deps: T3 · Files: `src/fab/stacks/base.py`, `registry.py`, `python.py`, `src/fab/engine/checks.py`, `tests/fixtures/sample_projects/python/*`

- [x] **T8: Requirement sources (prompt, file)** (S)
  - Acceptance: loaders for prompt and `.md/.txt/.pdf/.docx` return normalised markdown plus a `content_hash`; an unsupported file type gives a clear error; the Jira loader is a stub interface until T20.
  - Verify: `uv run pytest tests/unit/test_sources.py`
  - Deps: T1 · Files: `src/fab/integrations/sources.py`, `tests/fixtures/requirements/*`, tests

- [x] **T9: PLAN node (SDD)** (M)
  - Acceptance: the prompt template has goose write `SPEC.md`, `tasks/plan.md` and `tasks/todo.md` and pick or confirm the stack; `questions.json` leads to `awaiting_input` and the answer resumes the same session; a finished plan leads to `awaiting_approval` showing the stack; reject + comment loops back into PLAN with the feedback.
  - Verify: `uv run pytest tests/integration/test_plan_node.py` (fake goose scenarios: clarify, approve, reject→revise)
  - Deps: T6, T7, T8 · Files: `src/fab/engine/nodes/plan.py`, `src/fab/engine/prompts/plan.md.j2`, `src/fab/engine/nodes/intake.py`, tests

- [x] **T10: BUILD node + unit-test gate** (M)
  - Acceptance: goose implements `todo.md` in the workspace and can ask questions mid-build; afterwards the fabric runs the profile's `build` and `unit` checks; a failure re-prompts goose with the report and counts toward `fix_attempts`; it moves on to VERIFY only when they pass.
  - Verify: `uv run pytest tests/integration/test_build_node.py`
  - Deps: T9 · Files: `src/fab/engine/nodes/build.py`, `src/fab/engine/prompts/build.md.j2`, tests

- [x] **T11: VERIFY + FIX loop** (M)
  - Acceptance: every profile check runs (unit, integration, e2e, static) and is recorded on the run; on failure, FIX needs a `fix_proposal.json` first, and `in_scope=false` raises a `scope_expansion` interrupt (approve continues, deny fails the run); the loop stops at `FAB_MAX_FIX_ATTEMPTS` with `failed`; deleted or skipped tests are detected and count as a failure.
  - Verify: `uv run pytest tests/integration/test_verify_fix.py` (scenarios: pass first time, pass on the 2nd attempt, exhaust 3, exhaust at a custom 5, scope deny, test deletion)
  - Deps: T10 · Files: `src/fab/engine/nodes/verify.py`, `src/fab/engine/nodes/fix.py`, `src/fab/engine/prompts/fix.md.j2`, `src/fab/engine/test_guard.py`, tests

- [x] **T12: Local delivery (worktree)** (M)
  - Acceptance: an existing repo gets a `git worktree` on `feature/…` and the user's checkout stays untouched (SC-18), with a warning if it has uncommitted changes; a non-repo path gets `git init` plus a `baseline` commit on `main`, then the branch; an empty or missing path is created. A run only works in its own worktree, and the worktree is cleaned up afterwards (the branch stays).
  - Verify: `uv run pytest tests/integration/test_local_delivery.py`
  - Deps: T11 · Files: `src/fab/integrations/git.py`, `src/fab/engine/nodes/deliver.py`, `src/fab/engine/workspace.py`, tests

- [x] **T13: Worker, queue, cancel, retry** (S)
  - Acceptance: the worker claims `queued` tasks atomically and respects `FAB_MAX_CONCURRENT_RUNS` (default 1); a task waiting on a human frees its slot; cancel kills goose and marks the task `cancelled`; retry creates a new run id. The engine-level e2e test passes SC-1, 5, 6 and 8.
  - Verify: `uv run pytest tests/integration/test_worker.py tests/e2e/test_engine_happy_path.py`
  - Deps: T12 · Files: `src/fab/engine/worker.py`, `src/fab/services/tasks.py`, tests

### ✅ Checkpoint 3: engine e2e green with fake goose, plus one **real goose** smoke run on a tiny Python prompt. Review with the human
  - Done 2026-12-26: fake-goose e2e green (SC-1, 5, 6, 8); real goose smoke run completed in 3.2 min, delivered `feature/create_a_small_python_library_named_slugger_with_a_function`, all checks green.

---

## Phase 4: Channels

- [x] **T14: REST API** (M)
  - Acceptance: all endpoints in SPEC §4 under `/api/v1` with bearer auth (`FAB_API_KEYS`, constant-time comparison); `/healthz` and `/readyz` need no auth (`/readyz` checks Mongo); a multipart file upload works; errors use the RFC 7807 format; OpenAPI is at `/docs`.
  - Verify: `uv run pytest tests/integration/test_api.py`
  - Deps: T13 · Files: `src/fab/api/app.py`, `api/auth.py`, `api/routes/tasks.py`, `api/routes/stacks.py`, tests

- [x] **T15: Logs streaming + artifacts** (S)
  - Acceptance: `GET /tasks/{id}/logs` returns the text tail, and with `?follow=1` an SSE stream; `GET /tasks/{id}/artifacts/{name}` streams the file after checking the path stays inside the run directory; logs go through the secret-redaction filter.
  - Verify: `uv run pytest tests/integration/test_logs_artifacts.py`
  - Deps: T14 · Files: `src/fab/api/routes/logs.py`, `src/fab/logging.py`, tests

- [x] **T16: API client + `fab` CLI** (M)
  - Acceptance: every flag in SPEC §4 works; exactly one action per call (otherwise exit code 2); the OS user is sent as the owner; `--list` prints `id | task | status | run id`; in local mode the CLI starts the server if `/healthz` doesn't answer; the exit codes are documented.
  - Verify: `uv run pytest tests/unit/test_cli.py tests/e2e/test_cli_flow.py`
  - Deps: T14 · Files: `src/fab/client.py`, `src/fab/cli/main.py`, `src/fab/cli/render.py`, tests

- [x] **T17: TUI** (M)
  - Acceptance: `fab --tui` shows a live task table (`id | task | status | run id`), a detail pane (timeline, checks, pending question) and log follow; you can answer, approve, reject and cancel from dialogs.
  - Verify: `uv run pytest tests/unit/test_tui.py` (Textual `Pilot`), plus a manual check
  - Deps: T16 · Files: `src/fab/tui/app.py`, `tui/widgets.py`, `tui/app.tcss`, tests

- [x] **T18: Notifications** (S)
  - Acceptance: on `awaiting_input`, `awaiting_approval`, `completed` and `failed`, a webhook POST is sent (JSON, 3 retries with backoff, never blocks the run), and in local mode a desktop notification when `FAB_DESKTOP_NOTIFY=true`.
  - Verify: `uv run pytest tests/integration/test_notify.py` (respx)
  - Deps: T13 · Files: `src/fab/notify/notifier.py`, wired as an observer on `TaskRepo.transition` (the engine changes status there, not in `services/tasks.py`), tests

### ✅ Checkpoint 4: SC-4, 7 and 11 pass through CLI, TUI and REST

---

## Phase 5: Integrations

- [x] **T19: GitProvider + GitHubProvider** (M)
  - Acceptance: `GitProvider` protocol (`clone`, `push_branch`, `open_pr`); the GitHub version uses the token via a credential helper (never in a URL or log), pushes `feature/…` and opens a PR whose body has the spec, plan and verify results; the PR URL is stored; it refuses to push to the default branch.
  - Verify: `uv run pytest tests/integration/test_github.py` (respx + a temporary bare repo), plus a manual run on a sandbox repo
  - Deps: T12 · Files: `src/fab/integrations/git_provider.py`, `integrations/github.py`, `engine/nodes/deliver.py`, tests
  - Manual check (2026-12-26): a fake-goose run against the real GitHub repo RomaOnyshkiv/sw-factory pushed `feature/add_fab_smoke_test_file` (one commit on `main`, only `sandbox/fab_smoke/`) and opened PR #5 with the check table, spec and plan. The token was not in the tree, git config or the keychain afterwards.

- [x] **T20: Jira source + write-back** (M)
  - Acceptance: fetches the ticket by key or URL (summary, description in ADF→markdown, acceptance criteria, comments); comments with the plan summary at approval and the PR link at delivery; moves the ticket to `JIRA_STATUS_IN_PROGRESS` at BUILD start and `JIRA_STATUS_IN_REVIEW` at PR. A failed Jira write is logged but doesn't fail the run.
  - Verify: `uv run pytest tests/integration/test_jira.py` (respx), plus a manual run on a sandbox project
  - Deps: T8, T13 · Files: `src/fab/integrations/jira.py`, `integrations/sources.py`, write-back as a notification sink on status changes (not node hooks), tests
  - Manual check (2026-12-26): a fake-goose run from the real ticket AGAI-1 to a temporary local repo loaded the ticket as requirements, made branch `feature/AGAI-1-create_file`, commented the plan and the delivery, and moved AGAI-1 to In Progress. It found two bugs, both fixed with regression tests: one sink's notifications for a task could overtake each other (now sent in order), and the plan comment showed fab's local workspace path (now hidden).

### ✅ Checkpoint 5: SC-2 and SC-3 against mocks, plus manual sandbox runs on GitHub and Jira

---

## Phase 6: Deployment

- [x] **T21: goose_runner shim + RemoteGooseExecutor** (M)
  - Acceptance: a FastAPI shim in the goose container exposes `POST /run` (stream logs), `POST /exec` (check commands, argument lists only, cwd must be under the workspace root) and `POST /cancel`, protected by a shared token; `RemoteGooseExecutor` and the remote `CheckRunner` pass the same contract tests as the local ones.
  - Verify: `uv run pytest tests/integration/test_executor_contract.py` (parametrised local/remote)
  - Deps: T5, T7 · Files: `src/goose_runner/app.py` (in `src/` so lint, types, bandit and coverage cover it), `src/fab/goose/remote.py`, `src/fab/engine/checks.py`, tests
  - Done (2026-12-26): 36 contract tests (18 local + 18 through a real shim on uvicorn) plus the shim's own rules; the env entrypoint checked by hand. The toolchain check also goes through the shim (`POST /which`), so intake looks in the goose container. Still for T22: `GET /stacks` and `/readyz` should ask the runner in docker/k8s mode.

- [x] **T22: Images + compose + `fab --deploy docker`** (M)
  - Acceptance: `Dockerfile.fabric` (python 3.13-slim, non-root); `Dockerfile.goose` installs goose, the goose_runner and every `deploy/toolchains/*.sh` named in `FAB_STACKS` (empty = all); `compose.yaml` runs fabric, goose and mongo with the shared workspace and cache volumes; `fab --deploy docker [--down]`; `/readyz` OK (SC-9).
  - Verify: `docker compose -f deploy/docker/compose.yaml up -d --wait && curl -fsS localhost:8420/readyz`; `tests/e2e/test_docker_smoke.py`
  - Deps: T21 · Files: `deploy/docker/*`, `deploy/toolchains/python.sh`, `src/fab/deploy.py`
  - Done (2026-12-26): `tests/e2e/test_docker_smoke.py` (run with `FAB_DOCKER_TESTS=1`; CI job comes with T24) builds the images and runs a whole task through fabric, goose and mongo: fake goose, real python checks in the goose container, local delivery into `FAB_PROJECTS_DIR`. Checked by hand with the real `.env` (runner token from the environment): stack healthy, `/readyz` 200, 503 with goose stopped, `--doctor` from the goose container, no GitHub/Jira variables in the goose container, `--down` keeps volumes. Added `FAB_PROJECTS_DIR` (local destinations in docker/k8s must be inside it) and the runner check in `/readyz`; `GET /stacks` asks the goose container. On the Pi: Raspberry Pi 4 needs `FAB_MONGO_IMAGE=mongo:4.4.18`.

- [x] **T23: k3d manifests + `fab --deploy k8s`** (M)
  - Acceptance: kustomize base with fabric and goose Deployments (1 pod each), a mongo StatefulSet, a workspace PVC, a Secret from `.env`, and Services; a k3d cluster config imports the local images; `fab --deploy k8s [--down]`; `/readyz` OK (SC-10).
  - Verify: `uv run fab --deploy k8s && kubectl -n fab get pods && curl -fsS localhost:8420/readyz`
  - Deps: T22 · Files: `deploy/k8s/base/*`, `deploy/k3d/cluster.yaml`, `src/fab/deploy.py`
  - Done (2026-12-26): `tests/e2e/test_k8s_smoke.py` (run with `FAB_K8S_TESTS=1`) creates its own k3d cluster, runs the same whole task as the docker smoke test, checks the goose Secret has no GitHub token, then `--down` + deploy again and the task is still there; the cluster is deleted after. Checked by hand on a throwaway cluster with the real `.env`: healthy in ~50 s, `/readyz` 200, goose pod has only `FAB_RUNNER_TOKEN`, an unchanged redeploy keeps the pods and a settings change replaces them. Found and fixed: image ids changed on every build (provenance attestation), and the published port answers a few seconds after the rollout (deploy now waits for `/readyz` on it).

- [x] **T24: Multi-arch build in CI (GitHub Actions + Jenkins)** (S)
  - Acceptance: GitHub Actions builds `linux/arm64` and `linux/amd64` images with buildx and QEMU, and pushes them to GHCR on tags; the Jenkinsfile gets an image stage that builds the arm64 images natively on the Pi for every branch (pushed only from `main` and tags); compose and k8s refer to the GHCR images, with local images as a fallback.
  - Verify: CI run green; `docker manifest inspect ghcr.io/.../fab-goose:<tag>` shows both architectures
  - Deps: T22, T1a · Files: `.github/workflows/images.yml`, `Jenkinsfile`, `deploy/docker/compose.yaml`
  - Done (2026-12-26): `images.yml` builds both images for amd64 + arm64 on PRs that touch them, `main` and tags, pushes to GHCR on `v*` only, and runs the docker and k8s smoke tests (k3d pinned by SHA-256). Jenkins: `Images` (native arm64), `Docker smoke`, `Push images` (`main`/tags, `<ref>-arm64`, credential `ghcr-push`), all through `scripts/ci.sh`. `FAB_FABRIC_IMAGE` + `FAB_GOOSE_IMAGE` make `fab --deploy` pull published images instead of building. Checked here: the same multi-arch buildx build (amd64 under QEMU, goose checksum OK, amd64 images run) and `scripts/ci.sh images`. Seen since (2026-12-29): the workflow green on GitHub, and `Images` and `Docker smoke` green in Jenkins on the Pi. Not yet seen: `Push images`.

### ✅ Checkpoint 6: SC-9 and SC-10 on the Mac **and on the Raspberry Pi**. Review with the human

---

## Phase 7: Stacks (T25–T30 can run in parallel)

Each stack task contains its profile, toolchain installer, `passing`/`failing` sample projects, and stack tests (marker `stack_<id>`, run in the goose image).

- [x] **T25: java** (M). Maven and Gradle wrappers, JUnit 5, failsafe, spotbugs/checkstyle; JDK 21.
  - Acceptance: detects `pom.xml` and `build.gradle(.kts)`; the passing samples are green; the failing samples are caught by the right check.
  - Verify: `docker compose run --rm goose pytest tests/stacks -m stack_java`
  - Deps: T22 · Files: `src/fab/stacks/java.py`, `deploy/toolchains/java.sh`, `tests/fixtures/sample_projects/java/*`, `tests/stacks/test_java.py`
  - Done (2026-12-26): Maven (wins if both) or Gradle, wrapper when executable; checks: build, unit, integration (failsafe `*IT` / `integrationTest` if defined), then the project's own Checkstyle and SpotBugs (a bundled Checkstyle 9.3 cannot parse Java 21, so the project pins versions; goose is told how). Goose image: Temurin 21.0.13.1, Maven 3.9.16, Gradle 9.9.4, all checksum-pinned; caches on `/cache`. `scripts/stack-tests.sh [marker]` runs `tests/stacks` inside the goose image (new `stack-tests` job in images.yml): 12 passed (python + java); each failing sample fails exactly its check (unit, checkstyle, spotbugs, gradle test).
- [x] **T26: node** (M). Package manager from the lockfile, jest/vitest, eslint, tsc, audit, optional Playwright.
  - Acceptance: npm, pnpm and yarn are each detected from their lockfile; the passing samples are green; the failing samples are caught by the right check.
  - Verify: `... -m stack_node` · Deps: T22 · Files: `stacks/node.py`, `toolchains/node.sh`, samples, test
  - Done (2026-12-26): Node 24.24.0 (checksum-pinned) with npm and corepack; pnpm/yarn run as `corepack <pm>` at the project's `packageManager` version, so nothing else is installed. Caches (npm, corepack, pnpm store) on `/cache`. Samples: npm TypeScript (passing, failing unit, failing tsc, failing lint), pnpm with an integration suite, Yarn 4; stack tests 18 passed in the goose image (python + java + node). A failing build stops later checks (existing runner rule), so tsc as the build script fails at `build`.
- [x] **T27: rust** (S). build, test, fmt, clippy `-D warnings`, cargo-audit.
  - Acceptance: detects `Cargo.toml`; the passing sample is green; the failing samples are caught by the right check (tests, clippy, fmt).
  - Verify: `... -m stack_rust` · Deps: T22 · Files: `stacks/rust.py`, `toolchains/rust.sh`, samples, test
  - Done (2026-12-26): rustup 1.29.4 + Rust 1.101.0 (minimal, clippy, rustfmt) read-only in /opt/rustup, gcc as the linker, cargo-audit 0.23.0 prebuilt (no upstream checksums; sha256 pinned at download). CARGO_HOME=/cache/cargo (registry, advisory DB). Samples: passing (lib + bin + tests/), unlocked binary-only workspace, failing unit/clippy/fmt; stack tests 23 passed (python + java + node + rust). The goose image is now 2.86 GB.
- [x] **T28: esp32-micropython + esp32-circuitpython** (M). mpy-cross, host pytest with stubs, the micropython unix port, ruff and mypy with stubs.
  - Acceptance: both profiles are detected; a syntax error is caught by the mpy-cross check; a failing host test is caught.
  - Verify: `... -m "stack_esp32_micropython or stack_esp32_circuitpython"` · Deps: T22 · Files: `stacks/esp32_micropython.py`, `stacks/esp32_circuitpython.py`, `toolchains/esp32-micropython.sh`, `toolchains/esp32-circuitpython.sh`, samples, test
  - Done (2026-12-26): MicroPython 1.29.0 built from the checksum-pinned release tarball (mpy-cross + unix port without FFI/TLS/btree), unittest from its bundled micropython-lib, ESP32 stubs at /opt/micropython/stubs with a mypy.ini (stub errors silenced); CircuitPython 11.0.1 static mpy-cross (no upstream checksums; sha256 pinned at download). Helpers `fab-mpy-compile`, `fab-mpy-test` + `fab_unix_runner.py` (exit 1 on any failure or no tests). Registry: `.fab/stack` pins the stack, `supersedes` drops `python`. Repo ruff now skips `tests/fixtures/sample_projects`. Stack tests: 7 passed (syntax error -> mpy-cross, host test, unix-port test).
- [x] **T29: esp32-idf (default C/C++)** (M). ESP-IDF v5.x, `idf.py build` for `FAB_ESP32_TARGET`, Unity host/linux-target or QEMU tests, cppcheck and clang-tidy, `.bin`/`.elf` artifacts recorded with sha256.
  - Acceptance: the build produces an artifact that can be downloaded via the API (part of SC-15); a failing Unity test is caught; it works on the Pi (arm64).
  - Verify: `... -m stack_esp32_idf` (on the Mac and the Pi) · Deps: T22, T15 · Files: `stacks/esp32_idf.py`, `toolchains/esp32-idf.sh`, `engine/artifacts.py`, samples, test
  - Done (2026-12-27): ESP-IDF v5.5.7 cloned by tag with submodules (commit pinned and checked, retried on network errors), compilers for `FAB_IDF_TARGETS` (build arg, default esp32) via ESP-IDF's install.sh (sha256-checked), cmake/ninja/cppcheck from Debian, in its own image layer (`install.sh --only/--except`). Wrappers `idf.py` (environment loaded) and `fab-idf-host-test`. `engine/artifacts.py` + VERIFY keep profile artifacts. Stack tests 4 passed on arm64 (firmware + artifacts, broken build, failing Unity test, cppcheck memleak). Not done: clang-tidy (`idf.py clang-check` needs esp-clang, ~+0.5 GB) -> T33; per-stack noise globs for delivery (`build/`, `target/`) -> T33. Goose image now 4.8 GB with every stack. Still to do on the Pi itself (Checkpoint 7).
- [x] **T30: esp32-platformio** (S). `pio run`, `pio test -e native`, `pio check`.
  - Acceptance: detects `platformio.ini`; native tests run; a failing check is caught.
  - Verify: `... -m stack_esp32_platformio` · Deps: T22 · Files: `stacks/esp32_platformio.py`, `toolchains/esp32-platformio.sh`, samples, test
  - Done (2026-12-27): PlatformIO Core 6.2.0 (wheel sha256 pinned) in /opt/platformio; PLATFORMIO_CORE_DIR=/cache/platformio. Envs read from platformio.ini (configparser, `[env]` inheritance for platform). Findings: `pio check` covers only `src/` by default (fab adds `lib/`, `include/`), and `--fail-on-defect` matches one severity exactly (fab names high and medium). espressif32@9.0.0 + Arduino builds on arm64. Stack tests 3 passed (firmware + artifacts, failing native test, new[] leak). Supersedes esp32-idf.

- [x] **T31: ESP32 HIL (`hil_flash`)** (M): done. SC-17 passed on the real ESP32 on 2026-12-28 (docker mode on macOS via an `esp_rfc2217_server` bridge; task t_d8zeecfh: plan approval, then flash plan approval, then `hil pytest-embedded` passed in 52 s)
  - Acceptance: with `FAB_HIL_ENABLED` and `FAB_HIL_PORT`, VERIFY raises a `hil_flash` interrupt before any flash; after approval it flashes and runs the HIL tests for idf (`pytest-embedded`), micropython (`mpremote`) and circuitpython, and records a `hil` check; nothing ever touches eFuses or secure boot (refused at the argument level); compose has device passthrough and k3d has an experimental privileged pod.
  - Verify: `uv run pytest tests/integration/test_hil_gate.py` (mocked), plus a **manual SC-17 run on the attached ESP32**
  - Deps: T28, T29 · Files: `src/fab/engine/hil.py`, `engine/nodes/verify.py`, `deploy/docker/compose.hil.yaml`, `deploy/k8s/overlays/hil/*`, tests

- [x] **T32: External stack plug-in proof** (S): done. The wheel is built with uv/hatchling and installed with `--target` into a temp dir, never into the project env. `fab --stacks` (subprocess with PYTHONPATH) and `GET /stacks` list `go`; detection and check planning work; the installer ships in the wheel. docs/adding-a-stack.md is written
  - Acceptance: a test package `fab-stack-go-dummy` with its own entry point and installer shows up in `fab --stacks` and `GET /stacks` with no engine changes (SC-16); `docs/adding-a-stack.md` is written.
  - Verify: `uv run pytest tests/integration/test_stack_plugin.py`
  - Deps: T7 · Files: `tests/fixtures/fab_stack_go_dummy/*`, `docs/adding-a-stack.md`, test

### ✅ Checkpoint 7: SC-13 to SC-17 (HIL on the real ESP32). Review with the human

---

## Phase 8: Hardening

- [ ] **T33: Hardening, docs, Pi acceptance** (M)
  - Acceptance: coverage ≥ 85 % gate in CI (engine at 100 % branch coverage); bandit clean; a redaction test over all sinks; README, `docs/architecture.md` and ADRs for the key decisions; a full run of SC-1 to SC-18 on the Raspberry Pi in docker mode, with the results noted in `docs/acceptance.md`.
  - Verify: `uv run pytest --cov=fab --cov-fail-under=85`; manual acceptance checklist
  - Deps: all · Files: `README.md`, `docs/*`, `.github/workflows/ci.yml`
  - Progress (2026-12-28):
    - [x] coverage gate (scripts/coverage-gate.sh, GitHub `coverage` job, Jenkins integration stage): 98 % total, engine 100 % branch
    - [x] redaction over all sinks (repo layer, commit/PR title, notifier) + tests/integration/test_redaction.py
    - [x] per-stack noise globs (`StackProfile.noise`; FIX scope check and DELIVER commit). Release patches still use only the fab-wide noise
    - [x] flash plan wording; VERIFY reuses the passed checks on an unchanged tree after a flash answer (`Run.verified_tree`); docs/hil.md (rfc2217 bridge exposure)
    - [x] clang-tidy for esp32-idf: `fab-idf-clang-tidy` (esp-clang's clang-tidy only, ~110 MB of 1.9 GB; gcc compile commands with gcc-only flags dropped); sample `failing_clang_tidy` (int64 widening, which cppcheck misses)
    - [x] README, docs/architecture.md, docs/adr/0001-0008
    - [x] real esp32-idf HIL run with clang-tidy (2026-12-28, Mac, docker mode, rfc2217 bridge): t_3vc31i4r. Run 1 found two bugs (clang-tidy parsed for the host, not Xtensa; stack noise `build/**` vs a project .gitignore broke FIX's snapshot), fixed in 9120a25. Run 2: plan, build, verify (build, unity host, cppcheck, clang-tidy), flash plan 511b027ed8d88762 approved, pytest-embedded on the board passed in 54 s, VERIFY did not re-record its checks after the answer, delivered on feature/esp32_uptime_counter_with_hil_test (15 files) with `main` untouched
    - [x] Jenkins on the Pi (2026-12-29, Raspberry Pi 5, arm64): build 8 of a plain pipeline job on `main` (cbc7408) is SUCCESS: lint, unit, integration + e2e, coverage gate, native arm64 images, docker smoke (SC-9 with the fake goose). Fixes from this check are in PR #11
    - [ ] Jenkins on the Pi, not checked yet: the multibranch job (branch and PR discovery) and `Push images` (needs the `ghcr-push` credential)
    - [ ] Pi acceptance run SC-1 to SC-18 -> docs/acceptance.md, including SC-10 (k8s) on the Pi for Checkpoint 6: deferred by the user to a later check on the real device (2026-12-28); not part of the Phase 8 PR
  - Carried over from Phase 7: clang-tidy for `esp32-idf` (`idf.py clang-check`, esp-clang); per-stack noise globs so delivery never stages `build/` / `target/` even without a `.gitignore`; image size (4.8 GB with every stack; `FAB_STACKS` trims it). From the SC-17 run: the flash plan lists `.elf`/`flasher_args.json` as "written to the board" (only hashed; say "used by the flash"); after a `hil_flash` answer VERIFY re-runs and re-records the non-HIL checks (dedupe, or reuse results for an unchanged snapshot); `esp_rfc2217_server` binds every interface (document, or bind/firewall to the Docker host only).

### ✅ Checkpoint 8: every success criterion met. Tag `v0.1.0`
- Released as `v0.1.0` (2026-12-28, version bumped from 0.1.0.dev0 in the release PR) at the user's request, with the Raspberry Pi acceptance run (SC-1 to SC-18 in docker mode on the Pi, docs/acceptance.md) and Checkpoint 6 on the Pi (Jenkins) still to be checked on the real device. Jenkins was checked on 2026-12-29, except the multibranch job and `Push images` (see T33); the acceptance run is still open.
- `v0.1.1` (2026-12-29): fixes from the Jenkins check on the Raspberry Pi (PR #11): a file on `PATH` no longer makes a missing command look like a missing workspace; more reliable CI on the Pi. The open items in T33 are unchanged.
- `v0.1.2` (2027-01-02): Go stack (T34, PR #14): `go.mod`/`go.work` projects are built, tested and checked with go vet, gofmt, staticcheck and govulncheck; the goose image installs Go 1.27.5. Real Go task run recorded (PR #15). The open items in T33 are unchanged.

---

## Phase 9: More stacks

- [x] **T34: go** (S). go build/test, gofmt, go vet, staticcheck, govulncheck.
  - Acceptance: detects `go.mod` or `go.work`; unit and `//go:build integration` tests run; a failing test, unformatted file, vet finding, staticcheck finding and vulnerable dependency are each caught by their own check; the test guard counts Go tests and `t.Skip`; the dummy plug-in of SC-16 no longer takes the `go` id.
  - Verify: `uv run pytest tests/unit/test_go_profile.py tests/unit/test_test_guard.py`, `scripts/stack-tests.sh stack_go`, `uv run pytest tests/integration/test_stack_plugin.py`
  - Deps: T22 · Files: `stacks/go.py`, `toolchains/go.sh`, `toolchains/fab-gofmt-check`, `engine/test_guard.py`, `Dockerfile.goose`, samples, tests
  - Done (2026-12-31): Go 1.27.5 (sha256 from go.dev), staticcheck 2026.2.2 (v0.8.2) and govulncheck v1.11.0 built from pinned module versions; GOPATH/GOMODCACHE/GOCACHE on /cache, `GOTOOLCHAIN=local`. Findings: `./...` matches nothing in a `go.work` workspace whose root is not a module (fab uses the `use` dirs), and govulncheck needs a `go.mod` where it starts (one `-C <module>` run per module); `go test` already runs part of vet (printf etc.), so the vet sample uses copylocks. Stack tests 8 passed on arm64 (module with integration tests, two-module workspace, failing integration test, failing unit, gofmt, vet copylocks, staticcheck U1000, govulncheck GO-2020-0015 via golang.org/x/text v0.3.0). The SC-16 dummy plug-in is now `zig` (`fab_stack_zig_dummy`, Zig 0.17.1 installer). Goose image 5.52 GB with every stack (was 5.12).
  - Real run (2027-01-01, Mac, docker mode from this branch, HIL off): t_xpbqcedy, a `wordfreq` CLI into a new local project. PLAN chose `go` from the prompt; after plan approval BUILD and VERIFY passed (go build, go test, go test integration for the `//go:build integration` test goose wrote, gofmt, go vet, staticcheck, govulncheck); delivered on feature/go_wordfreq_cli (8 files, no binary committed) with `main` untouched. Tests and the command also checked on the host. Note: goose wrote `go 1.17` in go.mod (valid, but older than the 1.27 the prompt context names).
