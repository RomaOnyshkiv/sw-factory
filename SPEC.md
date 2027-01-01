# Spec: sw-factory (`fab`): Human-in-the-Loop Software Factory

> Status: **REVIEWED, open questions resolved (§10); awaiting final approval** · Last updated: 2026-12-25
> Target host: Raspberry Pi (arm64). Must also run on macOS/Linux amd64 for development.

---

## 1. Objective

### What
`fab` is a software factory. It takes requirements in any of several formats, turns them into a reviewed
plan, implements the plan, verifies the result, and delivers code to a local folder or a GitHub
pull request. A human stays in the loop the whole time. The AI work in every stage is done by
**goose**, and **LangGraph (LangChain)** orchestrates the run as a state machine.

### Who
A single developer or a small team running the factory on their own machine, a Raspberry Pi, Docker, or a
k3d cluster. They submit work and answer questions through the CLI, the TUI, or the REST API.

### Core flow

```
 INTAKE ──► PLAN (SDD) ──► [human approval] ──► BUILD ──► unit tests ──► VERIFY ──► DELIVER
              ▲   │                               ▲   │                    │
              │   ▼                               │   ▼                    │ fail
          clarification                       clarification        ┌───────┘
          questions                           questions            ▼
                                                                FIX (back to BUILD)
                                                    out-of-scope fix? ─► ask permission
                                                    attempts > MAX_FIX_ATTEMPTS ─► FAILED
```

### User stories / acceptance criteria

**US-1 Intake.** As a user, I submit requirements as one of:
a free-text prompt, a local file (`.md`, `.txt`, `.pdf`, `.docx`), or a Jira ticket (key `ABC-123` or URL).
I also give **one destination**: a GitHub repository URL, or a local path.
- AC: Leaving out both destinations, or giving both, is rejected with a clear error.
- AC: A Jira source is fetched through the Jira REST API (title, description, acceptance criteria, comments).
- AC: A task is created in MongoDB with status `queued` and a short name (Jira key, or a summary of 5 words or fewer).

**US-1a Target stack.** The factory builds software in the stacks listed in §2a: Python, Java, Node, Rust, Go,
and ESP32 firmware (MicroPython, CircuitPython, C, C++).
- AC: The stack is detected from an existing repo (manifest files). For new projects it is chosen in PLAN from the requirements.
  The user can force it with `--stack` / `"stack"` in the REST body.
- AC: The chosen stack (and ESP32 framework, e.g. `esp32-idf`) is written into the generated `SPEC.md` and stored on the task.
  It is shown to the user as part of plan approval.
- AC: If the stack is unsupported, or its toolchain is missing in the current mode, the task is rejected with a clear message before PLAN starts.
- AC: A new language can be added by writing one stack profile and its toolchain install script, without touching the engine (see §3a).

**US-2 Plan (SDD).** The factory produces `SPEC.md` + `tasks/plan.md` + `tasks/todo.md` in the workspace
using spec-driven development.
- AC: If requirements are ambiguous, the task moves to `awaiting_input` with one or more questions; the
  run resumes once answered.
- AC: When the plan is ready, the task moves to `awaiting_approval`. The user can **approve**, or
  **reject with feedback**. A rejection sends the feedback back into PLAN and produces a revised plan.
- AC: Nothing is implemented before approval.

**US-3 Build.** After approval, goose implements the plan in the workspace.
- AC: goose may ask questions mid-build (status `awaiting_input`), then resume.
- AC: At the end of BUILD, unit tests run. If they fail, BUILD keeps fixing them, and those attempts count toward the fix budget.
  BUILD moves to VERIFY only after unit tests pass, or when the budget runs out (then the task is `failed`).

**US-4 Verify.** The factory runs every available check: unit, integration, e2e tests, and static
analysis (linters, type checkers, security scanners). The checks come from the task's **stack profile** (§2a),
plus any extra commands the project declares itself (e.g. `package.json` scripts, `Makefile` targets).
- AC: Each check's command, exit code, duration, and log tail are stored on the run.
- AC: On failure, the task goes back to BUILD (status `fixing`) with the failure report.
- AC: If a fix needs changes **outside the approved plan's scope**, the factory notifies the user and
  asks permission (`awaiting_approval`, kind `scope_expansion`). It does not apply them before an answer.
- AC: The VERIFY→FIX loop is capped by `MAX_FIX_ATTEMPTS` (default `3`, set in `.env`). When the cap is
  reached, the task moves to `failed`, the reports are kept, and nothing is pushed.

**US-5 Deliver.** When verification passes:
- **Branch name:**
  - Jira source: `feature/<JIRA-KEY>-<description_in_snake_case>`, e.g. `feature/ABC-123-add_user_login`
  - Other sources: `feature/<short_summary_in_snake_case>` (10 words or fewer), e.g. `feature/add_csv_export_to_reports`
  - Lowercase snake_case for the description; ASCII only; max 100 chars total.
- **Repo destination:** clone, commit on the feature branch, push, open a GitHub PR whose body
  summarises the spec, the plan and the verify results. Store the PR URL on the task.
  How it works (T19):
  - Each run clones the default branch into `FAB_WORKSPACE_ROOT/<task>/<run>` and creates the feature branch there. A name already taken on the remote gets a `_2`, `_3`… suffix. A resumed run reuses its clone. The clone is removed when the run ends; undelivered work is kept as `<run>.patch`.
  - `GITHUB_TOKEN` reaches git only through a credential helper scoped to `https://github.com`, configured with `GIT_CONFIG_*` variables: it is never in an argument list, a remote URL, `.git/config` or an error message. The user's own credential helpers are off for these calls, so the token is never stored.
  - The push is never forced, and only `feature/...` branches are pushed, never the default branch. A push or PR that fails fails the run; a branch already pushed stays on the remote (fab never deletes remote branches).
  - The PR body: summary, a check table (latest result per check), then `SPEC.md` and `tasks/plan.md` in collapsible sections, cut to fit GitHub's limit, with secrets masked. If a PR for the branch is already open, its URL is reused.
  - Without `GITHUB_TOKEN`, a repo destination fails at PLAN with "repository destinations need GITHUB_TOKEN in .env".
- **Local destination:** work **in place, on a new feature branch**. Never push.
  - The path is a git repo: BUILD/VERIFY run in a `git worktree` of that repo on the feature branch, so the user's
    checkout is never touched. When delivered, the branch with its commits already exists in their repo.
    If their working tree has uncommitted changes, the branch is based on `HEAD` and the user is warned.
  - The path is not a git repo: `git init`, commit the existing files as a `baseline` commit on `main`, then branch.
  - The path is empty or doesn't exist: create it, then proceed as above.
  - The worktree lives in `FAB_WORKSPACE_ROOT/<task>/<run>` and is removed when the run ends. A delivered branch
    stays. An undelivered run (failed or cancelled) saves its work as `<run>.patch` (a run artifact) and deletes its
    branch, which only ever holds fab's delivery commit. A taken branch name gets a `_2`, `_3`, … suffix. A path
    inside a repository (not its root) and a repository without commits are refused.
  - The commit uses the repository's own author identity (fallback `fab <fab@localhost>`) and the user's hooks.
- **Jira source:** comment on the ticket with the plan summary at approval and the PR link at
  delivery, and move the ticket's status (configurable status names, e.g. `In Progress` at BUILD start and `In Review` at PR).
  How it works (T20):
  - **Fetch:** Jira Cloud REST API v3 with `JIRA_EMAIL` + `JIRA_API_TOKEN` (basic auth). The requirements are `# KEY: summary`, then `## Description`, `## Acceptance criteria` (the first field whose name contains "acceptance criteria") and `## Comments` (the latest 20), converted from Atlassian Document Format to markdown. A missing ticket or bad credentials fail the run at PLAN with Jira's message; the token is never shown.
  - **Write-back** is a notification sink (like the webhook, it runs in the background):
    - plan approved, BUILD starts: comment "plan approved by <who>; building now" with the plan summary, then move the ticket to `JIRA_STATUS_IN_PROGRESS`;
    - task completed: comment with the PR link (or the branch, for a local destination) and the checks that passed; for a PR, move the ticket to `JIRA_STATUS_IN_REVIEW`.
  - A status is matched by the transition's target or its name, case ignored; a ticket already in that status is left alone. Comments are masked for secrets.
  - A failed Jira write is logged as a warning and never fails or delays the run.
  - One sink's notifications about one task are sent in order, so a ticket never moves to In Review before In Progress. The plan comment never shows fab's local workspace path.

**US-6 Visibility.** In every channel (CLI, TUI, REST) the user can list tasks in the format
`id | task | status | run id`, including completed ones, and see a task's details (timeline, questions, check results, logs).

**US-7 Notifications.** When a task needs a human (`awaiting_input` / `awaiting_approval`), or ends
(`completed` / `failed`), the factory:
- always shows it in CLI/TUI/REST status;
- POSTs a JSON event to `FAB_WEBHOOK_URL` if set;
- sends a desktop notification in local mode if `FAB_DESKTOP_NOTIFY=true`.

How it works (T18): `notify/notifier.py` observes every committed status change in the task repository and sends each notification from its own background task, so a slow or broken receiver never blocks or fails a run.
- **Webhook:** a JSON body `{type: "task.status_changed", ts, task_id, task, status, previous_status, run_id, owner, destination, branch, pr_url, title, message}` with header `X-Fab-Event: task.status_changed`. Network errors, 429 and 5xx are retried 3 times (after 1, 2 and 4 s). Other answers are final. Redirects are not followed. The URL is never logged.
- **Desktop:** `osascript` on macOS (Notification Center refuses a plain Python process), D-Bus via `desktop-notifier` on Linux. Without a desktop session the failure is logged and ignored.
- On shutdown, notifications still in flight get 5 s, then they are dropped.

**US-8 Deployment modes.** The same code runs in three modes:
- `local`: fabric runs as a host process. It uses MongoDB at `FAB_MONGO_URI` (required; the user runs Mongo themselves) and the host's `goose` binary.
- `docker`: docker compose with images **fabric**, **goose**, plus **mongo**. They share a workspace volume.
  How it works (T22): `fab --deploy docker` runs `docker compose -f deploy/docker/compose.yaml up -d --build --wait` from this checkout, with the same `.env` files fab reads (for interpolation only), and `--down` stops the stack but keeps its volumes. Before anything starts, the settings are checked as the containers will see them (real `FAB_API_KEYS`, `FAB_RUNNER_TOKEN`). Each container gets an explicit list of variables: the goose container gets the runner token and goose's provider settings and key, never `GITHUB_TOKEN` or the Jira token. Both fab containers run as your user id (`FAB_UID`/`FAB_GID`), so files written in `FAB_PROJECTS_DIR` belong to you. Volumes: `workspaces` (at `/workspaces` in fabric and goose), `cache` (toolchain caches), `goose-home` (goose sessions), `mongo-data`. Local destinations must be inside `FAB_PROJECTS_DIR`, which is mounted at its own host path in both containers; any other path is refused before the run starts, so nothing is ever written into a container and lost. The API is published on `127.0.0.1:FAB_API_PORT` (`FAB_PUBLISH_ADDR` to change it); Mongo is not published. The fabric's health check is `/readyz`, which in docker/k8s also asks the goose runner; `GET /stacks` and intake's toolchain check ask the goose container. The goose image pins the goose release by SHA-256 and drops empty variables before starting, so an unset `GOOSE_PROVIDER` means goose's default. Raspberry Pi 4 (ARMv8.0) cannot run `mongo:7`: set `FAB_MONGO_IMAGE=mongo:4.4.18` there (Pi 5 is fine).
- `k8s`: k3d cluster with pods **fabric** and **goose** (plus a mongo StatefulSet). They share a PVC.
  How it works (T23): `fab --deploy k8s` builds the images with compose, creates (or starts) a one-node k3d cluster from `deploy/k3d/cluster.yaml` (name `FAB_K3D_CLUSTER`, default `fab`; traefik off; the API published on `127.0.0.1:FAB_API_PORT` through k3s's load balancer; `FAB_PROJECTS_DIR` mounted into the node at its own path), imports the images, and applies `deploy/k8s/base` through an overlay it writes to `~/.fab/k8s/<cluster>/kustomization.yaml` (projects hostPath, your uid/gid, mongo image). The Secrets `fab-fabric` and `fab-goose` are made from your `.env` with the same variable lists as compose (a test keeps them in step) and sent to `kubectl apply -f -` on stdin, never on a command line. kubectl always gets `--context k3d-<cluster>`: no other cluster is ever touched. Each pod template carries the image id and a hash of its Secret, so a redeploy replaces a pod only when its image or settings changed (builds run without provenance attestations, which would change the image id every time). It waits for the rollouts and then for `/readyz` on the published port. `--down` runs `k3d cluster stop`: PVCs (tasks, workspaces, caches) survive, and the next deploy starts the cluster again. Changing `FAB_PROJECTS_DIR` or the port means deleting the cluster yourself (`k3d cluster delete fab`), which deletes its data.
  Images (T24): GitHub Actions builds both images for `linux/amd64` and `linux/arm64` and, on tags `v*`, pushes `ghcr.io/<owner>/fab-{fabric,goose}:<version>`, `:<major>.<minor>`, `:latest`; Jenkins on the Pi builds arm64 natively and, from `main` and tags, pushes `:<branch-or-tag>-arm64` (never a multi-arch tag). With `FAB_FABRIC_IMAGE` and `FAB_GOOSE_IMAGE` set (both or neither), `fab --deploy` pulls those with your docker login instead of building (k8s imports them into k3d: no pull secret); otherwise it builds `fab-*:local`.

---

## 2. Tech Stack

| Concern | Choice |
|---|---|
| Language | Python **≥ 3.13** (minimum). Containers use 3.13; CI tests 3.13 and 3.14 |
| Packaging | `uv` + `pyproject.toml` (hatchling) |
| Orchestration | `langgraph` (LangChain) state graph, `interrupt()` for human-in-the-loop, Mongo checkpointer (`langgraph-checkpoint-mongodb`) so runs survive restarts |
| AI agent | **goose** CLI (≥ 1.64). Model from `FAB_GOOSE_PROVIDER`/`FAB_GOOSE_MODEL`. If those are empty, goose's own configured default is used |
| API | FastAPI + uvicorn, pydantic v2, pydantic-settings (`.env`) |
| CLI | click |
| TUI | Textual |
| DB | MongoDB 7 (arm64 image), PyMongo async API (`AsyncMongoClient`) |
| Integrations | GitHub REST (httpx, token), Jira Cloud/Server REST (httpx, token), `git` CLI |
| Doc parsing | `pypdf`, `python-docx` |
| Notifications | httpx webhook, `desktop-notifier` (local only) |
| Containers | Docker (multi-arch buildx: `linux/arm64`, `linux/amd64`), docker compose |
| Kubernetes | k3d (k3s), plain manifests + kustomize |
| Quality | ruff (lint + format), mypy (strict on `src/`), pytest, pytest-asyncio, pytest-cov, bandit |
| CI (this repo) | **GitHub Actions** (lint/test matrix; multi-arch images via buildx + QEMU → GHCR) **and Jenkins** on the Raspberry Pi: a multibranch pipeline from `Jenkinsfile` that builds **every branch** natively on arm64 |

---

## 2a. Supported Target Stacks (software the factory builds)

These are the stacks of the *generated* software, not of the fabric itself. Each one is a **stack profile**
(§3a). More languages will be added later as new profiles.

| Stack id | Detection (existing repo) | Build | Unit | Integration / e2e | Static analysis |
|---|---|---|---|---|---|
| `python` | `pyproject.toml`, `requirements*.txt`, `setup.py` | `uv sync` (no `[project]` table: `uv venv` + `uv pip install` of requirements / `-e .`) | `pytest tests/unit` (or `pytest -m "not integration and not e2e"`) | `pytest -m integration`, `pytest -m e2e` | `ruff check`, `ruff format --check`, `mypy`, `bandit -r` |
| `java` | `pom.xml` (Maven wins), `build.gradle(.kts)`, `settings.gradle(.kts)` | `mvn test-compile` / `gradle assemble testClasses` (`./mvnw` / `./gradlew` when present and executable) | `mvn test` / `gradle test` (JUnit 5) | `mvn failsafe:integration-test failsafe:verify` (`*IT`) / `gradle integrationTest` if the build defines it | the project's own Checkstyle and SpotBugs: `mvn checkstyle:check`, `mvn compile spotbugs:check` / `gradle checkstyleMain`, `gradle spotbugsMain` (a build without them fails those checks; goose is told how to add them); JDK 21 (Temurin), Maven 3.9, Gradle 9 in the goose image |
| `node` | `package.json`; pm from the lockfile (`pnpm-lock.yaml` pnpm, `yarn.lock` yarn, else npm), or `packageManager` without one; pnpm/yarn via corepack | frozen install (`npm ci` / `pnpm install --frozen-lockfile` / `yarn install --immutable` (Berry) or `--frozen-lockfile`) + `run build` if present | `run test` (jest/vitest) | `run test:integration`, `run test:e2e` (Playwright) if present | `tsc --noEmit` (if `tsconfig.json`), `run lint` or `eslint .`, production audit at `high`; Node 24 LTS in the goose image |
| `rust` | `Cargo.toml` (package or workspace; every command `--workspace`) | `cargo build --all-targets` (`--locked` when `Cargo.lock` is committed, on every cargo step) | `cargo test --lib --bins` (`--lib` only with a `src/lib.rs`) | `cargo test --test '*'` when a `tests/` dir exists | `cargo fmt --all --check`, `cargo clippy --all-targets -- -D warnings`, `cargo audit`; Rust 1.101.0 (rustup, minimal + clippy/rustfmt) and cargo-audit 0.23.0 in the goose image |
| `go` | `go.mod` (one module) or `go.work` (packages: its `use` directories, since `./...` matches nothing in a workspace whose root is not a module) | `go build ./...` (Go refuses stale `go.mod`/`go.sum` itself; `GOTOOLCHAIN=local`, so no toolchain downloads) | `go test ./...` | `go test -tags=integration ./...` when some `*_test.go` has a `//go:build ... integration` constraint | `fab-gofmt-check` (`gofmt -l` lists nothing; vendor/ and testdata/ left out), `go vet`, `staticcheck`, `govulncheck` (one `-C <module>` run per workspace module); with integration tests, `-tags=integration` on the analysers too; Go 1.27.5, staticcheck 2026.2.2 and govulncheck 1.11.0 in the goose image (T34) |
| `esp32-micropython` | `.fab/stack`, or `boot.py`/`main.py` importing `machine`/`network`/`esp32`, or `micropython` in `requirements*.txt` (supersedes `python`) | `fab-mpy-compile mpy-cross .`: every module through MicroPython 1.29's `mpy-cross`, output discarded | pytest on host CPython (`tests/`, minus `tests/unix` and `tests/hil`; root and `lib/` importable; fakes for the hardware) + `fab-mpy-test`: `tests/unix/test_*.py` (`unittest`) on the MicroPython unix port when present (host tests then optional) | HIL (T31): `fab-mpy-hil`, `tests/hil/test_*.py` functions on the board via mpremote | `ruff check .`, `mypy --config-file /opt/micropython/mypy.ini .` (micropython-esp32-stubs 1.29.0.post1 baked into the image) |
| `esp32-circuitpython` | `.fab/stack`, or `code.py` with `lib/`, `boot.py`, `settings.toml` or `import board` (supersedes `python`) | `fab-mpy-compile mpy-cross-circuitpython .` (CircuitPython 11.0.1's `mpy-cross`) | pytest on host CPython (`tests/`, required; only `lib/` importable, as root `code.py` would shadow stdlib `code`) with fakes for `board`/`digitalio` objects | HIL (T31): `fab-mpy-hil --circuitpython` (experimental) | `ruff check .`, `mypy` with `circuitpython-stubs==11.0.1` (generic: per-board pin names are marked `# type: ignore[attr-defined]`) |
| `esp32-idf` (C/C++) | top-level `CMakeLists.txt` including ESP-IDF's `project.cmake` | `idf.py build` (ESP-IDF v5.5.7; `-D IDF_TARGET=<chip>` unless an `sdkconfig` exists: `CONFIG_IDF_TARGET` from `sdkconfig.defaults`, else `FAB_ESP32_TARGET`; ESP-IDF's own `-Werror=all`) | `fab-idf-host-test host_test`: the required `host_test/` app built for the `linux` target and run; exit 0 and a Unity `N Tests 0 Failures` line | HIL optional (T31): `fab-idf-hil` (`pytest-embedded`, `tests/hil/`) or `idf.py -p PORT flash` | `cppcheck` (warning, performance, portability; errors fail) on `main/`, `components/`, `host_test/main/`. Then `fab-idf-clang-tidy`: Espressif's clang-tidy (esp-clang, only the binary and its headers kept, about 110 MB) over the firmware build's own sources from `build/compile_commands.json`, with gcc-only flags dropped. Checks are `clang-analyzer-*`, `bugprone-*` and `performance-*`, or the project's `.clang-tidy`; every finding fails (T33) |
| `esp32-platformio` (C/C++, Arduino or IDF framework) | `platformio.ini` (supersedes `esp32-idf`) | `pio run -e <env> ...` for every `espressif32` environment (all non-native ones if none) | `pio test -e native` (Unity on the host; required) | HIL optional (T31): `pio test -e <esp32 env>` uploaded to the board | `pio check -e <first esp32 env> --fail-on-defect high --fail-on-defect medium --skip-packages` over `src/`, `lib/`, `include/` (unless the project sets `check_src_filters`); PlatformIO Core 6.2.0 in the image, platforms/toolchains/libraries downloaded per project into `/cache/platformio`; artifacts `<env>` `firmware.bin`/`.elf`, `bootloader.bin`, `partitions.bin` |

**ESP32 rules**
- Default board target: `esp32` (configurable: `esp32s3`, `esp32c3`, ...) via `FAB_ESP32_TARGET` or the requirements.
- For C/C++, PLAN picks ESP-IDF or PlatformIO (Arduino) and records the choice in the spec. The default is ESP-IDF.
- **Hardware-in-the-loop is off by default.** Without hardware, verify = compile + host/QEMU unit tests + static analysis.
  When `FAB_HIL_ENABLED=true` and `FAB_HIL_PORT` (e.g. `/dev/ttyUSB0`) is set, verify also flashes and runs the HIL tests.
  **Flashing a device always needs explicit user permission for each run** (interaction kind `hil_flash`).
  How (T31): a profile may define `hil(workspace, port) -> HilSteps` (checks of kind `hil` plus the files they put on the board). Once every other check passes, VERIFY builds a *flash plan*: the port, each file with size and sha256, and each command. Its id is a hash over all of those, and the plan is sent as the `hil_flash` request's context; the board is untouched until then. Approval runs exactly that plan and records its `hil` checks. A HIL failure goes to FIX like any other. Rejection finishes VERIFY without the board, and the report says so. A fix that changes the firmware changes the plan id, so VERIFY asks again. Before anything runs, every argument is checked: anything naming eFuses, `espsecure`, secure boot or flash encryption fails the stage (`fab.engine.hil.guard`).
  Per stack:
  - `esp32-idf`: `fab-idf-hil PORT CHIP` (pytest-embedded flashes and runs `tests/hil/`), or `idf.py -p PORT flash` when there is no `tests/hil/`.
  - `esp32-platformio`: `pio test -e <first esp32 env> --upload-port/--test-port PORT`.
  - `esp32-micropython` / `esp32-circuitpython`: `fab-mpy-hil PORT [--circuitpython]` (mpremote 1.29.0). It copies the app, `lib/` and `tests/hil/` to the board, then runs each `test_*` function there.
  `FAB_HIL_PORT` may be a device path or an `rfc2217://host:port` URL; the latter is for a serial bridge on a host whose Docker cannot pass USB through (macOS).
  `fab --deploy docker` adds `deploy/docker/compose.hil.yaml` (device plus group `FAB_HIL_GID`, default 20 = dialout) for a `/dev/...` port. `deploy/k8s/overlays/hil` is an experimental, manual kustomize component (privileged goose pod with a hostPath device).
- Deliverables for firmware also include build artifacts (`.bin`/`.elf` or the `.mpy` bundle), attached to the run. Artifacts are **not** committed to git.
  How (T29): a profile may define `artifacts(workspace) -> list[Path]`. After VERIFY passes, those files (inside the workspace, no symlinks out) are copied to `FAB_WORKSPACE_ROOT/<task>/<run>.artifacts/` and recorded with sha256 and size; a clash within one run gets its folder as prefix. `esp32-idf` keeps the app `.bin`/`.elf`, `bootloader.bin`, `partition-table.bin` and `flasher_args.json`.

---

## 3. Architecture

```
          ┌─────────┐  ┌─────────┐  ┌──────────┐
          │ fab CLI │  │ fab TUI │  │ REST API │◄── external clients
          └────┬────┘  └────┬────┘  └────┬─────┘
               └──── HTTP (api client) ──┘
                              │
                   ┌──────────▼───────────┐
                   │  fabric service      │  FastAPI + worker loop
                   │  ┌────────────────┐  │
                   │  │ LangGraph run  │──┼──► GooseExecutor ──► goose (local subprocess
                   │  │ state machine  │  │                      | goose-runner HTTP in docker/k8s)
                   │  └────────────────┘  │
                   │  integrations: GitProvider(GitHub), Jira, git, notifier
                   └──────────┬───────────┘
                              │
                         ┌────▼────┐       shared workspace volume
                         │ MongoDB │       /workspaces/<task_id>/<run_id>
                         └─────────┘
```

- **The CLI and TUI are thin clients of the REST API.** That gives one source of truth and the same behaviour in all modes.
  `fab --serve` starts the API and the worker. In `local` mode, CLI commands start the server automatically if it isn't running.
- **Worker:** one in-process async worker takes `queued` tasks from Mongo. `FAB_MAX_CONCURRENT_RUNS`
  defaults to `1`. Tasks waiting on a human do not hold a worker slot.
- **GooseExecutor** is an interface with two implementations:
  - `LocalGooseExecutor`: `goose run --name <session> --instructions <file>` (and `--resume` to continue),
    with cwd set to the workspace and env `GOOSE_PROVIDER`/`GOOSE_MODEL` passed only when they are configured.
  - `RemoteGooseExecutor`: calls the **goose-runner**, a small FastAPI shim built into the goose image that
    wraps the same `goose run` calls and streams logs back. The shim is part of this repo.
    How it works (T21):
    - The workspace volume is mounted at the same path in the fabric and goose containers, so the fabric still writes prompt files and reads `.fab/*.json` itself; only starting processes moves to the shim. `LocalGooseExecutor`/`RemoteGooseExecutor` share one turn loop, `LocalCheckRunner`/`RemoteCheckRunner` one check loop, and one contract suite runs against both.
    - Endpoints, all behind `Authorization: Bearer $FAB_RUNNER_TOKEN` (16+ chars, compared in constant time; required by config in docker/k8s): `POST /run` (the shim builds the `goose run` command itself, so it can only start goose), `POST /exec` (a check command as an argument list), `POST /cancel` (SIGTERM, then SIGKILL), `POST /which` (missing toolchain binaries, for intake and `--doctor`), and an open `GET /healthz`.
    - `/run` and `/exec` stream NDJSON: `line` events, a `ping` every 10 s while the child is quiet, and one `end` event with the outcome (`exited`, `timeout`, `cancelled`, `not_found`) and exit code. If the fabric disconnects, the job's whole process group is killed.
    - The working directory and the prompt file must resolve inside `FAB_WORKSPACE_ROOT`. Children get the shim's environment without any `FAB_*`/`GITHUB_*`/`GH_*`/`JIRA_*` variable, so the token never reaches goose or a check.
    - A runner that is unreachable or breaks its stream fails the stage with that message; it is never recorded as a goose or check failure.
- **Questions from goose:** stage prompts tell goose to write questions to
  `<workspace>/.fab/questions.json` and stop. The fabric detects the file, saves the questions, and interrupts
  (`awaiting_input`). Answers are fed back by resuming the same goose session.
- **Scope check:** in FIX, goose must write `.fab/fix_proposal.json` (`{in_scope: bool, files, reason}`)
  before it edits anything. If `in_scope=false`, the fabric interrupts for permission.
  Each fix attempt is two steps: a *propose* turn (no edits), then an *apply* turn once the proposal is accepted.
  Proposals are stored on the run in MongoDB, so goose cannot approve its own proposal. A `stage_done` without
  an accepted proposal gets one corrective turn; a second one fails the run.
- **File check:** when a fix attempt starts, the fabric stores the workspace's git tree id on the run (a private
  index, so neither the index nor any ref changes). When goose reports the fix done, every file changed since then
  must be covered by an accepted proposal of that attempt (a listed file or directory). Otherwise goose must revert
  the undeclared files or propose them, so out-of-scope edits still need the human. Build noise (`__pycache__`,
  `.venv`, `node_modules`, tool caches) never counts as a change and is never committed.
- **Test guard:** at the start of BUILD the fabric records which files hold tests, with their test and skip-marker
  counts (regexes per language, `.fab/test_baseline.json`). At every BUILD gate and every VERIFY, a deleted
  test file, fewer tests in a file, or new `skip`/`ignore`/`only` markers fail the gate like a failing check.
  A clean check updates the baseline, so tests added later are protected too.

### 3a. Stack profiles (extensibility)
Each target stack is one module in `src/fab/stacks/` implementing a `StackProfile` protocol:

```python
class StackProfile(Protocol):
    id: str                                   # "rust", "esp32-idf", ...
    toolchain: tuple[str, ...]                # binaries that must exist, e.g. ("cargo", "rustc")
    def detect(self, workspace: Path) -> bool: ...
    def checks(self, workspace: Path) -> list[CheckSpec]: ...  # build/unit/integration/e2e/static, in order
    def prompt_context(self) -> str: ...      # stack-specific guidance injected into goose prompts
```
- Profiles are registered via the `fab.stacks` Python entry-point group, so new languages can also come from separate packages.
  How-to: `docs/adding-a-stack.md`. Proof (T32, SC-16): `tests/fixtures/fab_stack_zig_dummy`, a separate package with a `zig` profile and its own `zig.sh` installer, is built, installed outside the project and then listed by `fab --stacks` and `GET /stacks` (`tests/integration/test_stack_plugin.py`).
- Detection (T28): a committed `.fab/stack` naming an enabled stack decides alone (`.fab/.gitignore` lets that one file through). Otherwise every matching profile counts, minus the ids a match lists in its optional `supersedes` attribute (the ESP32 Python profiles supersede `python`). Exactly one match picks the stack; none or several leave the choice to planning.
- `CheckSpec` is a *planned* check (name, kind, argv, accepted exit codes, timeout). The engine's `CheckRunner` runs it and records a `Check` on the run. Optional suites (integration/e2e) may accept "no tests collected" as a pass; the unit suite never does. A failed build check stops the remaining checks.
- Each profile has a matching toolchain installer `deploy/toolchains/<id>.sh` used by the goose image build.
- `fab --doctor` lists every profile and whether its toolchain is available in the current mode.
- `FAB_ENABLED_STACKS` (default: all) limits which stacks are accepted.

**Toolchains per mode**
- `local`: uses toolchains installed on the host. `fab --doctor` reports any that are missing.
- `docker` / `k8s`: there is still **one goose image / one goose pod**. The toolchains are chosen at build time:
  `docker buildx build --build-arg FAB_STACKS=python,java,node,rust,go,esp32-micropython,esp32-circuitpython,esp32-idf,esp32-platformio`
  (default: all). Toolchain caches (cargo, go modules and build cache, maven, npm, pip, ESP-IDF tools, PlatformIO) live on a persistent volume.
  Note: an image with every toolchain is large (~6–8 GB, mostly ESP-IDF + JDK). On a Raspberry Pi, build only the stacks you need.
- HIL in docker/k8s requires USB device passthrough (`devices: ["/dev/ttyUSB0"]` / a privileged hostPath). It is documented and off by default.
- The goose image includes **all stacks by default** (`FAB_STACKS` empty = all). Narrow it to reduce the image size.
- **Git hosting** goes through a `GitProvider` protocol (`clone`, `push_branch`, `open_pr`, `pr_url`). v1 ships `GitHubProvider` only.
  GitLab/Bitbucket can be added later as new providers with no engine changes.

### Task statuses
`queued → planning → awaiting_input ⇄ planning → awaiting_approval → building → (awaiting_input ⇄ building)
→ verifying → fixing → verifying … → delivering → completed`
plus the terminal states `failed` and `cancelled`.

Allowed transitions (enforced by the single table in `fab/domain/transitions.py`):

| From | To |
|---|---|
| `queued` | `planning` |
| `planning` | `awaiting_input`, `awaiting_approval` (plan ready) |
| `awaiting_input` | the stage that asked: `planning`, `building`, `fixing` |
| `awaiting_approval` | `planning` (plan rejected), `building` (plan approved), `fixing` (scope expansion approved), `verifying` (`hil_flash` answered) |
| `building` | `awaiting_input`, `verifying` (unit tests green) |
| `verifying` | `fixing`, `delivering`, `awaiting_approval` (`hil_flash`) |
| `fixing` | `awaiting_input`, `awaiting_approval` (scope expansion), `verifying` |
| `delivering` | `completed` |
| any non-terminal | `failed`, `cancelled` |
| `failed`, `cancelled` | `queued` (retry, creates a new run) |
| `completed` | none (final) |

`awaiting_input` is used for clarifications. Every other interaction kind waits in `awaiting_approval`.

### Data model (MongoDB)

```text
tasks:  { _id: "t_7k2m9q4a", short_name: "ABC-123" | "add csv export reports",
          source: {type: prompt|file|jira, ref, content_hash}, destination: {type: repo|local, value},
          stack: "rust" | "esp32-idf" | ... (null until detected/chosen), stack_forced: bool,
          owner: "<os user or api key name>", status, current_run_id, branch, pr_url,
          claimed_by, claimed_until,          # worker lease (atomic claim, renewed by heartbeat)
          pending_resume, cancel_requested_by, # set by any channel, acted on by the worker
          created_at, updated_at }
runs:   { _id: "r_x3p0k7ad", task_id, attempt_no (>=1), fix_attempts,
          stage_history: [{stage: intake|plan|build|verify|fix|deliver, outcome: running|succeeded|failed|cancelled,
                           started_at, ended_at}],
          checks: [{name, kind: build|unit|integration|e2e|static|hil, command: [argv...], exit_code, duration_s, log_tail}],
          artifacts: [{name, path, sha256, size}],          # firmware binaries etc.
          fix_proposals: [{attempt, in_scope, files, reason, approved, created_at}],  # FIX scope check
          fix_trees: {<attempt>: <git tree id>},  base_commit,       # FIX file check, branch base
          workspace_path, goose_sessions: [..], error }
interactions: { _id: "i_...", task_id, run_id, kind: clarification|plan_approval|scope_expansion|hil_flash,
                stage,            # the stage that asked; the answer resumes it
                questions: [..],  # at least one for clarification
                context,          # what is being approved: plan summary, fix proposal, flash target
                answer, answered_by, created_at, answered_at }   # answered once, never empty
events: { _id: "e_...", task_id, run_id, type, payload, ts }       # audit log + notification source
```
- **IDs** are random: prefix `t_`/`r_`/`i_`/`e_` + 8 chars `[a-z0-9]`. No counters, so creating an id needs no DB round trip.
- Domain models are immutable. Every change returns a copy, and every timestamp is timezone-aware UTC.
- `destination.value` is normalised to `https://github.com/<owner>/<repo>` (the `git@github.com:` form is accepted) or an absolute path.
  `source.ref` for Jira is the normalised key.
`run id` = one execution of a task. `fab --retry <id>` starts a new run on the same task.

---

## 4. Commands

### Development
```bash
uv sync --all-extras                          # install
uv run ruff check src tests && uv run ruff format --check src tests
uv run mypy src
uv run bandit -r src -q
uv run pytest tests/unit -q                   # unit
uv run pytest tests/integration -q            # integration (needs Docker for Mongo via testcontainers)
uv run pytest tests/e2e -q -m e2e             # e2e (fake goose by default; FAB_E2E_REAL_GOOSE=1 for real)
uv run pytest --cov=fab --cov-report=term-missing
```

### `fab` CLI (flag style, as requested)
```bash
fab --serve                                   # start API + worker (foreground)
fab --prompt "Add CSV export to reports" --repo https://github.com/org/app
fab --file ./req.md --dest ~/projects/app
fab --jira ABC-123 --repo https://github.com/org/app
fab --prompt "ESP32 BLE thermometer" --dest ~/fw/thermo --stack esp32-idf   # force stack (optional)
fab --stacks                                  # list supported stacks
fab --doctor                                  # toolchain availability per stack in current mode
fab --list                                    # id | task | status | run id  (all tasks, incl. completed)
fab --list --status awaiting_input            # filter
fab --show <task_id>                          # details, timeline, checks
fab --logs <task_id> [--follow]
fab --answer <task_id> "answer text"          # or --answer <task_id> --answer-file a.md
fab --approve <task_id>
fab --reject <task_id> --comment "split the API into v1/v2"
fab --cancel <task_id>
fab --retry <task_id>                         # new run
fab --tui                                     # open TUI
fab --deploy docker|k8s [--down]              # bring up / tear down the stack
fab --config                                  # print effective config (secrets masked)
fab --version
```
Exactly one action flag is allowed per call. Combining actions is a usage error (exit code 2).

- **Flags:** a flag that doesn't fit the action (`--follow` without `--logs`, `--dest` without a submit, answer text without `--answer`) is also a usage error. A submit needs exactly one of `--repo` / `--dest`; a relative `--dest` is resolved on the client. `--file` is uploaded, so the server never reads client paths. `--answer ID` takes the answer as the remaining words or from `--answer-file`. `--list` also takes `--status` and `--limit`. `--logs` takes `--tail N` (default 200).
- **Identity:** the CLI sends `FAB_API_KEY` (default: the first key in `FAB_API_KEYS`) to `FAB_API_URL` (default `http://FAB_API_HOST:FAB_API_PORT`, with a bind-all host replaced by 127.0.0.1). It records the OS user (`getpass.getuser()`, reduced to safe characters) in `X-Fab-User`.
- **Auto-start:** in local mode, with no `FAB_API_URL` set, a command that needs the server and finds `/healthz` silent starts `python -m fab --serve` in the background (its own session, log `~/.fab/serve.log`). It waits up to 30 s for `/healthz`. If the server exits early, the error shows the tail of that log.
- **`--stacks` / `--doctor`** need no server in local mode: they look at this machine. In docker/k8s modes they ask `GET /stacks`, because the checks run on the server. `--doctor` exits 1 if any stack is missing tools.
- **`--serve`:** the API and the worker in one process. It refuses a non-loopback `FAB_API_HOST` while a key is still the placeholder. fab handles SIGINT/SIGTERM itself rather than letting uvicorn re-raise them: it stops serving and claiming work, gives running runs 10 s, then aborts them. A second signal aborts at once. An aborted run is killed (goose and checks included) and ends `failed` with "fab was stopped while the task was <status>; retry the task". Tasks waiting for a human are untouched. Startup failures (Mongo unreachable, port in use, a mode without its executor) are reported and exit 3.
- **`--tui`** opens the Textual UI, a thin client over the same `FabClient`:
  - **Layout:** a live task table (`id | task | status | run id`, refreshed every 2 s in place, so the selection and scroll stay put); a scrollable detail pane with the same text as `--show`, but with an open question or decision first and key hints; the selected task's run log, followed over SSE.
  - **Keys:** `a` answer (a dialog with the questions and a text area, `ctrl+s` sends), `y` approve (confirm dialog showing the plan or proposal), `n` reject (optional comment), `c` cancel (confirm), `t` retry, `r` refresh, `q` quit.
  - **Errors:** API errors show as notifications, and an unreachable server shows in the status line; the UI never crashes on them.
  - **Threads:** every call runs in a thread worker. The log follow checks for cancellation on each event, including SSE keep-alives.
- **Exit codes:**

  | Code | Meaning |
  |---|---|
  | 0 | Success; for `--logs --follow`, the run completed |
  | 1 | The fabric refused the request (unknown task, wrong state, invalid input), a followed run ended failed or cancelled, or `--doctor` found missing tools |
  | 2 | Usage error |
  | 3 | No server answers, or none could be started |
  | 4 | Server error (HTTP 5xx) |
  | 78 | Invalid configuration |
  | 130 | Interrupted |

### REST API (`/api/v1`, header `Authorization: Bearer <FAB_API_KEY>`)
```
POST   /tasks                      {source:{type,value}, destination:{type,value}, stack?}  → 201 task
GET    /stacks                      → [{id, available, missing_tools}]
GET    /tasks/{id}/artifacts/{name} → download build artifact
GET    /tasks?status=&limit=        → [{id, task, status, run_id}]
GET    /tasks/{id}                  → full task + current run + pending interaction
GET    /tasks/{id}/logs?follow=     → text / SSE stream
POST   /tasks/{id}/answer           {answer}
POST   /tasks/{id}/approve          {}
POST   /tasks/{id}/reject           {comment}
POST   /tasks/{id}/cancel
POST   /tasks/{id}/retry
GET    /healthz  /readyz            (no auth)
```
OpenAPI is served at `/docs`.

- **Errors** use RFC 7807 (`application/problem+json`: `type`, `title`, `status`, `detail`, `instance`; validation errors add `errors[]`). Statuses: 401 no or invalid key, 404 unknown task, 409 the task's state does not allow the request, 413 too large, 415 unsupported file or content type, 422 invalid request, 503 `/readyz` when Mongo does not answer within 2 s. Unexpected errors are a bare 500 ("see the fabric log") that shows no internals.
- **Submitting** `POST /tasks` takes JSON (`source.type` = `prompt` | `jira`) or `multipart/form-data` with a `file` part plus `destination_type`, `destination`, optional `stack` and `summary`. A JSON `file` source is refused, because the server never reads a path a client names. An upload keeps only a sanitised base name, must have a supported suffix (`.md .markdown .txt .pdf .docx`) and is at most 20 MiB. It is stored at `FAB_WORKSPACE_ROOT/.uploads/<random>/<name>` (mode 0700) and read by intake like any file source. If the task is not created, the upload is deleted. The response is 201 with `Location`.
- **Responses:** `GET /tasks` gives rows `{id, task, status, run_id}`. `GET /tasks/{id}` and every action give `{task, run, interaction}`, where `interaction` is the open question or approval. `reject` takes an optional `{comment}`; `approve`, `cancel` and `retry` take no body.
- **Caller:** the matching key's *name* is the caller (`owner`, `answered_by`). A trusted client such as the `fab` CLI may send `X-Fab-User: <os user>` to record the human it acts for. That header is attribution only, not authentication: any key holder can set it. It must match `[A-Za-z0-9][A-Za-z0-9._@-]{0,63}`.
- **Run logs:** `FAB_WORKSPACE_ROOT/<task>/<run>.log` sits beside the run's worktree, never inside it, so goose can't edit it and it is never committed. While the engine drives a run, every `fab` log record goes there: goose output (`[goose]`), check commands and results (`[check]`), and stage and run progress (`[fab]`). Lines are timestamped in UTC. Records reach the file through a context variable that the engine sets per run (`fab.logging.run_context`) and `RunLogHandler`, which `fab --serve` installs.
- **Logs endpoint:** `GET /tasks/{id}/logs?tail=200&run=` returns the last `tail` lines (0–10000) as `text/plain`. It shows the current run unless `run=` names another run of the same task. `follow=1` gives Server-Sent Events: the tail first, then each new line as `data:`, a `: keep-alive` comment every 15 s, and finally `event: end` with the task's status once the task is terminal or a newer run took over. Before a task's first run starts, `follow` waits for it.
- **Redaction:** before a line is written to the run log or the console, the values of every configured secret (API keys, the Mongo password, `GITHUB_TOKEN`, `JIRA_API_TOKEN`, the webhook URL, `FAB_RUNNER_TOKEN`) and common token shapes (GitHub, `sk-…`, Slack, AWS, Google keys, `Authorization:` and bearer values, URL passwords, `password=`/`token:`-style pairs) are replaced with `[REDACTED]`. The logs endpoint redacts again when it serves a log. The same redactor (T33) runs before anything is stored in MongoDB: check output (`log_tail`), run errors, questions and plan/flash context, and event payloads. That is everything the API, CLI and TUI read back. It also runs on the commit message, the PR title and body, Jira comments, and webhook/desktop payloads. `tests/integration/test_redaction.py` pushes every configured secret through each of these.
- **Artifacts:** `GET /tasks/{id}/artifacts/{name}?run=` downloads an artifact recorded on the run, as `application/octet-stream` with `Content-Disposition: attachment` and `nosniff`. The resolved path, symlinks included, must lie inside `FAB_WORKSPACE_ROOT/<task>`; anything else is a 404 and is logged. A recorded artifact that is missing from disk is a 410.
- The app (`fab.api.app.create_app(runtime, settings)`) serves the API only. `fab --serve` (T16) runs the worker beside it.

### Authentication
- **CLI/TUI:** the user identity is the local OS user (`getpass.getuser()`), recorded as `owner` / `answered_by`.
  The CLI authenticates to the API with `FAB_API_KEY` read from the same `.env`.
- **REST:** bearer API key(s) from `.env` (`FAB_API_KEYS=name1:key1,name2:key2`), compared in constant time.
- **Third parties:** tokens come from `.env` only.

### Config (`.env`, documented in `.env.example`)
```dotenv
FAB_MODE=local                     # local | docker | k8s
FAB_API_HOST=127.0.0.1
FAB_API_PORT=8420
FAB_API_KEYS=default:change-me
FAB_API_KEY=                       # key the CLI/TUI sends; empty → first of FAB_API_KEYS
FAB_API_URL=                       # server the CLI/TUI uses; empty → http://FAB_API_HOST:FAB_API_PORT
FAB_MONGO_URI=mongodb://localhost:27017/fab
FAB_WORKSPACE_ROOT=~/.fab/workspaces
FAB_MAX_FIX_ATTEMPTS=3
FAB_MAX_CONCURRENT_RUNS=1
FAB_GOOSE_PROVIDER=                # empty → goose default
FAB_GOOSE_MODEL=                   # empty → goose default
FAB_GOOSE_RUNNER_URL=http://goose:8421   # docker/k8s only
FAB_RUNNER_TOKEN=                  # docker/k8s only, 16+ chars, shared with goose_runner
FAB_PROJECTS_DIR=                  # docker/k8s: host dir for local destinations (default ~/.fab/projects)
FAB_STAGE_TIMEOUT_MIN=60
FAB_WEBHOOK_URL=
FAB_DESKTOP_NOTIFY=false
FAB_ENABLED_STACKS=                # empty → all registered profiles
FAB_ESP32_TARGET=esp32             # esp32 | esp32s3 | esp32c3 | ...
FAB_HIL_ENABLED=false              # hardware-in-the-loop for ESP32
FAB_HIL_PORT=                      # e.g. /dev/ttyUSB0
GITHUB_TOKEN=
JIRA_BASE_URL=
JIRA_EMAIL=
JIRA_API_TOKEN=
JIRA_STATUS_IN_PROGRESS=In Progress
JIRA_STATUS_IN_REVIEW=In Review
```

**Config rules**
- **Where it's read from** (later wins): `~/.fab/.env` → `./.env` → process environment.
  `FAB_ENV_FILE=<path>` uses only that file. Empty values mean "use the default". `FAB_GOOSE_BIN` (default `goose`)
  picks the goose binary in local mode (tests point it at the fake goose).
- **Validation** names the offending variable. Invalid config makes the CLI exit with **78** (`EX_CONFIG`); usage errors exit with 2.
  - Ranges: `FAB_MAX_FIX_ATTEMPTS` 1–20, `FAB_MAX_CONCURRENT_RUNS` 1–16, `FAB_STAGE_TIMEOUT_MIN` 1–1440, `FAB_API_PORT` 1–65535.
  - `FAB_ESP32_TARGET` must match `esp32*`. Stack ids are `[a-z0-9-]`. URLs must be http(s), and the Mongo URI must be `mongodb://` or `mongodb+srv://`.
  - `FAB_HIL_ENABLED=true` needs `FAB_HIL_PORT`. The Jira URL, email and token are set together or not at all.
  - The placeholder API key `change-me` is allowed only in `local` mode. It is rejected in `docker`/`k8s`.
- **Secrets** (API keys, the Mongo password, `FAB_WEBHOOK_URL`, which can carry a token in its path, the GitHub and Jira tokens)
  are `SecretStr` and masked in `fab --config`, reprs and logs.

---

## 5. Project Structure

```
src/fab/
  __init__.py
  config.py              → pydantic-settings Settings (single source of config)
  cli/main.py            → click entrypoint `fab`
  tui/app.py             → Textual app (task table, detail pane, answer/approve dialogs)
  api/app.py             → FastAPI app factory
  api/routes/tasks.py
  api/auth.py
  client.py              → typed HTTP client used by CLI + TUI
  domain/models.py       → pydantic models: Task, Run, Interaction, Status enums
  domain/naming.py       → short-name + branch-name generation
  db/mongo.py            → connection + repositories (TaskRepo, RunRepo, ...)
  engine/graph.py        → LangGraph state graph (nodes + edges)
  engine/nodes/          → intake.py plan.py build.py verify.py fix.py deliver.py
  engine/prompts/        → goose instruction templates (*.md, Jinja2)
  engine/worker.py       → queue polling, concurrency control: atomic lease claims in Mongo, ≤ FAB_MAX_CONCURRENT_RUNS
                           runs (a run waiting on a human frees its slot), heartbeat → cancel (kills goose), crash recovery
  services/tasks.py      → submit / list / answer / decide / cancel / retry for every channel; it records, the worker drives
  goose/executor.py      → GooseExecutor protocol, Local + Remote implementations
  stacks/                → base.py (StackProfile, Check), registry.py, python.py java.py node.py rust.py go.py
                           esp32_micropython.py esp32_circuitpython.py esp32_idf.py esp32_platformio.py
  integrations/github.py  jira.py  git.py  sources.py (prompt/file/jira loaders)
  notify/notifier.py     → webhook + desktop
src/goose_runner/        → FastAPI shim that runs inside the goose image (stdlib-only parts of fab: proc, goose.command)
deploy/
  docker/Dockerfile.fabric  Dockerfile.goose (build-arg FAB_STACKS)  compose.yaml  goose-entrypoint.sh
  toolchains/<stack_id>.sh  install.sh         → per-stack toolchain installers used by Dockerfile.goose
  k8s/base/*.yaml  kustomization.yaml          → namespace, fabric + goose Deployments, mongo StatefulSet, PVCs, Services (Secrets come from `fab --deploy k8s`)
  k3d/cluster.yaml
tests/
  unit/  integration/  e2e/  fixtures/ (fake_goose.py, sample requirements,
                                      sample_projects/<stack_id>/ — minimal passing + failing project per stack)
docs/                    → architecture.md, adr/
tasks/                   → plan.md, todo.md (SDD output for this repo)
.github/workflows/      → ci.yml (lint/type/tests), images.yml (multi-arch build + push)
Jenkinsfile             → multibranch pipeline for Jenkins on the Raspberry Pi (any branch)
.env.example  pyproject.toml  SPEC.md  README.md
```

---

## 6. Code Style

- ruff (line length 100, rules `E,F,I,B,UP,SIM,ASYNC,S`), ruff format, full type hints, mypy strict on `src/`.
- Async I/O everywhere in the service. Every subprocess is called with an argument list, never `shell=True`.
- Domain logic is pure and has no I/O. I/O goes through repositories and integration clients that are injected, so they can be faked.
- Names: `snake_case` functions, `PascalCase` classes, enums for statuses, no magic strings.

```python
from enum import StrEnum

from fab.domain.naming import to_snake


class Status(StrEnum):
    QUEUED = "queued"
    PLANNING = "planning"
    AWAITING_INPUT = "awaiting_input"
    AWAITING_APPROVAL = "awaiting_approval"
    BUILDING = "building"
    VERIFYING = "verifying"
    FIXING = "fixing"
    DELIVERING = "delivering"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


def branch_name(summary: str, jira_key: str | None = None) -> str:
    """Build the delivery branch name per SPEC §1 US-5."""
    if jira_key:
        return f"feature/{jira_key.upper()}-{to_snake(summary, max_words=10)}"[:100]
    return f"feature/{to_snake(summary, max_words=10)}"[:100]
```

---

## 7. Testing Strategy

| Level | Location | Scope | Tools |
|---|---|---|---|
| Unit | `tests/unit` | naming, state transitions, config parsing, prompt rendering, check-result parsing, auth, CLI arg validation | pytest, no network or DB |
| Integration | `tests/integration` | Mongo repos, LangGraph run with Mongo checkpointer + interrupts/resume, API routes, GitHub/Jira clients against `respx` mocks, git delivery to a temp bare repo | pytest, testcontainers-mongo, respx |
| E2E | `tests/e2e` | Full run `fab --prompt … --dest tmp`. A **fake goose** script makes deterministic edits and asks a question. Covers clarification → approve → build → failing verify → fix → pass → local delivery. A separate test covers fix-attempt exhaustion → `failed` | pytest, subprocess, docker compose (marked `e2e`) |
| Stack profiles | `tests/stacks` (marker `stack_<id>`) | For each profile: `detect()` on sample projects. `checks()` runs against `sample_projects/<id>/passing` (all green) and `.../failing` (correct check fails). Runs inside the goose image so the real toolchains are used. Skipped when a toolchain is missing | pytest, docker |
| Smoke (manual / nightly) | `tests/e2e` with `FAB_E2E_REAL_GOOSE=1` | Real goose + model on a tiny sample repo | — |
| Deploy | CI job | `docker compose up` health check, k3d cluster up + `/readyz` | — |

- Coverage: **≥ 85 % line coverage** on `src/fab` (excluding `tui/` rendering). The engine state machine must be at 100 % branch coverage.
- TDD for domain logic and graph transitions (write the failing test first).
- Tests never call real GitHub, Jira, or LLM endpoints unless explicitly opted in.
- Tests never flash real hardware. HIL tests run only with `FAB_HIL_ENABLED=true` and a manual opt-in.

---

## 8. Boundaries

**Always**
- Gate BUILD on explicit plan approval. Gate out-of-scope fixes on explicit permission.
- Run lint, typecheck and unit tests before each commit to this repo.
- Keep a separate workspace for each run. Never let goose run outside `FAB_WORKSPACE_ROOT/<task>/<run>`.
- Mask secrets in logs, events, `fab --config`, and PR bodies.
- Record every state transition in `events`.
- Push only to the `feature/...` branch. Open a PR. Never push to the default branch.

**Ask first (the developer of this repo)**
- Adding dependencies beyond the stack listed in §2.
- Changing the Mongo document schema after v1, or the REST contract.
- Changing the status machine or the branch-naming rules.
- Giving goose extensions beyond the developer/shell defaults.

**Never**
- Commit `.env` or any token. Never pass secrets to goose prompts.
- Force-push, delete remote branches, or merge PRs.
- Skip or delete failing tests in a target project to make verify pass. If goose does this, treat it as a verify failure.
- Deliver code whose verify stage did not pass.
- Run `shell=True` or interpolate user input into shell strings.
- Flash or write to a connected device without a `hil_flash` permission for that run.
- Change ESP32 eFuses or flash-encryption / secure-boot settings, ever.

---

## 9. Success Criteria

1. `fab --prompt "<req>" --dest /tmp/x` with fake goose reaches `completed`. `/tmp/x` holds a git repo on
   `feature/<snake_summary>` with the generated code and `SPEC.md`.
2. The same flow with `--repo` (against a mocked GitHub in tests) pushes the branch and records a PR URL.
   A real-GitHub manual check on a sandbox repo succeeds.
3. A Jira source produces branch `feature/ABC-123-<desc>`, a comment, and the configured transitions (mocked Jira).
4. A clarification question raised in PLAN or BUILD shows up in `fab --list` (`awaiting_input`), in the TUI, and in `GET /tasks`.
   It can be answered from any of the three, and the run resumes after a `fab --serve` restart (checkpoint survives).
5. A verify failure triggers FIX. With the default `FAB_MAX_FIX_ATTEMPTS=3`, up to 3 fix attempts are made. If verification
   still fails after the 3rd fix (the 4th failed verify), the run ends `failed` and nothing is delivered.
   `FAB_MAX_FIX_ATTEMPTS=5` allows 5 fix attempts.
6. An out-of-scope fix proposal blocks until permission is granted or denied. A denial ends the run as `failed`.
7. `fab --list` prints `id | task | status | run id` for all tasks, including completed ones.
8. An empty `FAB_GOOSE_MODEL` means no model flag or env var is passed to goose. A set value is passed through.
9. `fab --deploy docker` brings up fabric, goose and mongo on arm64 (Raspberry Pi) and amd64, and `/readyz` is OK.
10. `fab --deploy k8s` creates a k3d cluster with a fabric pod and a goose pod (plus mongo), and `/readyz` is OK.
11. Webhook and desktop notifications fire on `awaiting_input`, `awaiting_approval`, `completed`, and `failed`.
12. CI: ruff, mypy, bandit, unit and integration tests pass. Coverage is ≥ 85 %.
13. Every stack in §2a has a profile whose stack tests pass in the goose image: `passing` sample green, `failing` sample caught.
14. Stack detection: each sample project is detected as the right stack. `--stack` overrides detection. An unsupported or missing toolchain is rejected before PLAN.
15. An ESP32 (`esp32-idf`) task delivers source plus a `.bin` artifact downloadable via `GET /tasks/{id}/artifacts/...`. No device is flashed without `hil_flash` permission.
16. Adding a dummy `zig` profile in a test package (entry point plus installer) makes `fab --stacks` list it, with no engine changes.
17. HIL (manual, with the attached ESP32): with `FAB_HIL_ENABLED=true` and `FAB_HIL_PORT` set, an `esp32-idf` task asks for `hil_flash`.
    After approval it flashes the board, runs the HIL tests, and records a `hil` check.
18. Local destination that is an existing git repo with code: the user's checked-out branch and working tree are unchanged after a run,
    and `git branch` shows the new `feature/...` branch with the factory's commits.
19. CI: GitHub Actions is green on every PR. The Jenkins multibranch pipeline on the Pi discovers and builds any pushed branch
    (lint, type check, unit and integration tests, arm64 images), and PR/branch status is reported back.

---

## 10. Decisions (resolved open questions)

| # | Question | Decision |
|---|---|---|
| 1 | goose in docker/k8s | Our own **`goose_runner` shim** (FastAPI wrapper around `goose run`) in the goose image |
| 2 | Mongo in local mode | **`FAB_MONGO_URI` is required.** The factory never starts Mongo in local mode |
| 3 | Git hosts | **GitHub only for v1**, behind a `GitProvider` interface. GitLab/Bitbucket later |
| 4 | goose image toolchains | **All stacks by default** (`FAB_STACKS` empty = all) |
| 4a | ESP32 C/C++ default | **ESP-IDF** (PlatformIO stays available via `--stack esp32-platformio` or detection) |
| 4b | ESP32 HIL | **An ESP32 board will be attached** (USB, to the Pi). HIL support is in v1 scope, `FAB_ESP32_TARGET=esp32`. It stays opt-in per environment (`FAB_HIL_ENABLED`), and each flash still needs a `hil_flash` approval |
| 5 | Jira transitions | Defaults **`In Progress`** (BUILD start) and **`In Review`** (PR opened), configurable |
| 6 | Local destination with existing code | **Work in place on a new feature branch** (worktree-based, see US-5) |

## 11. Open Questions

None at this time.
