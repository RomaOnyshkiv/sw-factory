# sw-factory (`fab`)

A human-in-the-loop software factory. Give `fab` a requirement and a destination: a prompt, a
file or a Jira ticket, and a local folder or a GitHub repository. It writes a spec and a plan,
waits for your approval, builds the code with its tests, verifies it, and delivers it on a
feature branch, as a pull request for repositories. The AI work in every stage is done by
[goose](https://github.com/block/goose); a LangGraph state machine drives the run and stops
whenever a human has to decide.

```
 INTAKE ──► PLAN ──► [you approve] ──► BUILD ──► VERIFY ──► DELIVER
             ▲ │                         ▲ │        │ fail
       questions                   questions        ▼
                                                   FIX ──► out of scope? ──► [you approve]
                                                    │
                                                    └── more than FAB_MAX_FIX_ATTEMPTS ──► failed
```

It runs on a laptop, on a Raspberry Pi (arm64), in Docker or in k3d. You drive it from the CLI,
a terminal UI, or the REST API. The full specification is in [SPEC.md](SPEC.md).

## What you can rely on

- **No code is built before you approve the plan.** No fix outside the approved plan is
  applied without your permission.
- **Nothing is delivered unless verification passed:** build, all tests, and static analysis.
  Deleting or skipping existing tests counts as a failure.
- **Delivery never touches your current checkout.** A local destination gets a new
  `feature/...` branch (through a git worktree). A repository gets a pushed `feature/...`
  branch and a pull request. fab never force-pushes or merges.
- **Secrets stay out of goose and out of everything fab writes.** That covers logs, MongoDB,
  commits, pull requests, Jira comments and notifications.
- **ESP32 boards are flashed only after you approve that exact flash plan.** eFuses, secure boot
  and flash encryption are never touched.

## Quick start (local mode)

You need Python 3.13+, [uv](https://docs.astral.sh/uv/), goose 1.64+ configured with a model
provider, git, and a MongoDB that fab can reach:

```bash
docker run -d --name fab-mongo -p 27017:27017 mongo:7    # or any MongoDB 7
git clone https://github.com/RomaOnyshkiv/sw-factory && cd sw-factory
uv sync
cp .env.example .env                                     # then edit it
uv run fab --doctor                                      # which stacks have their toolchain here
uv run fab --prompt "CLI that converts CSV to JSON, with tests" --dest ~/projects/csv2json
```

The first command starts the server in the background (log: `~/.fab/serve.log`). Then:

```bash
fab --list                         # id | task | status | run id
fab --show <task>                  # plan, questions, checks, timeline
fab --approve <task>               # or: fab --reject <task> --comment "split the parser out"
fab --answer <task> "use argparse, not click"
fab --logs <task> --follow
fab --tui                          # the same, interactively
```

## Docker and Kubernetes

```bash
fab --deploy docker                # fabric + goose + mongo with docker compose
fab --deploy k8s                   # the same in a local k3d cluster
fab --deploy docker --down
```

In these modes the toolchains live in the goose image, so the host only needs Docker. Set
`FAB_MODE=docker` in `.env`, so the CLI talks to the containers. `FAB_API_KEYS` must be a real
key and `FAB_RUNNER_TOKEN` must be set (16+ characters). Local destinations go under
`FAB_PROJECTS_DIR` (default `~/.fab/projects`). Prebuilt images for amd64 and arm64 are
published to GHCR; see [docs/ci.md](docs/ci.md).

## Sources and destinations

| | |
|---|---|
| `--prompt "text"` | a requirement in plain words |
| `--file req.md` | `.md .txt .pdf .docx`, uploaded to the server |
| `--jira ABC-123` | the ticket's summary, description, acceptance criteria and comments. fab comments on the ticket and moves it to "In Progress" and "In Review" |
| `--dest PATH` | a local folder: an existing repository, a plain folder, or a new path |
| `--repo URL` | a GitHub repository (`GITHUB_TOKEN` in `.env`) |
| `--stack ID` | force a stack instead of detecting it |
| `--summary TEXT` | the text the branch name is made from |

## Stacks

| Stack | Build, tests, static analysis |
|---|---|
| `python` | pytest (unit, integration, e2e), ruff, mypy, bandit |
| `java` | Maven or Gradle: JUnit 5, Failsafe, Checkstyle, SpotBugs (JDK 21) |
| `node` | npm, pnpm or yarn: build, test, tsc, eslint, audit (Node 24) |
| `rust` | cargo build and test, rustfmt, clippy `-D warnings`, cargo-audit |
| `go` | go build and test (integration-tagged tests too), gofmt, go vet, staticcheck, govulncheck |
| `esp32-micropython` | mpy-cross, host pytest, MicroPython unix-port tests, ruff, mypy with board stubs |
| `esp32-circuitpython` | mpy-cross, host pytest, ruff, mypy with CircuitPython stubs |
| `esp32-idf` | ESP-IDF v5.5 `idf.py build`, Unity tests on the linux target, cppcheck, clang-tidy; firmware `.bin` kept as an artifact |
| `esp32-platformio` | `pio run`, `pio test -e native`, `pio check` |

Hardware-in-the-loop for ESP32 is described in [docs/hil.md](docs/hil.md). A new language can be
added as a separate package; see [docs/adding-a-stack.md](docs/adding-a-stack.md).

## Configuration

Everything comes from `.env`, documented in [.env.example](.env.example). fab reads
`~/.fab/.env`, then `./.env`, then the environment, and later ones win. `fab --config` prints the
effective settings with secrets masked. The most used settings:

| Variable | |
|---|---|
| `FAB_MODE` | `local`, `docker` or `k8s` |
| `FAB_MONGO_URI` | MongoDB (required in local mode) |
| `FAB_GOOSE_PROVIDER`, `FAB_GOOSE_MODEL` | empty means goose's own default |
| `FAB_MAX_FIX_ATTEMPTS` | default 3 |
| `GITHUB_TOKEN` | for `--repo` |
| `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN` | for `--jira` |
| `FAB_WEBHOOK_URL`, `FAB_DESKTOP_NOTIFY` | notifications when a task needs you or ends |
| `FAB_HIL_ENABLED`, `FAB_HIL_PORT` | ESP32 hardware-in-the-loop |

## REST API

`/api/v1`, with `Authorization: Bearer <key>` (keys from `FAB_API_KEYS`). OpenAPI is served at
`/docs`.

```
POST /tasks                     GET /tasks?status=&limit=        GET /tasks/{id}
POST /tasks/{id}/answer         POST /tasks/{id}/approve         POST /tasks/{id}/reject
POST /tasks/{id}/cancel         POST /tasks/{id}/retry           GET /tasks/{id}/logs?follow=1
GET  /tasks/{id}/artifacts/{name}                                GET /stacks
GET  /healthz  /readyz
```

## Developing fab

```bash
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run bandit -c pyproject.toml -r src -q
uv run pytest tests/unit -q                    # fast
uv run pytest tests/integration tests/e2e -q   # needs Docker (MongoDB via testcontainers)
scripts/stack-tests.sh                         # every stack's real toolchain, inside the goose image
```

CI runs on GitHub Actions and on Jenkins on the Raspberry Pi. Coverage must stay at 85% or
above, and at 100% branch coverage for the engine ([docs/ci.md](docs/ci.md)).

## Documentation

- [SPEC.md](SPEC.md): the specification, the source of truth
- [docs/architecture.md](docs/architecture.md): how a run works, inside
- [docs/adr/](docs/adr/): the key decisions and why
- [docs/adding-a-stack.md](docs/adding-a-stack.md), [docs/hil.md](docs/hil.md), [docs/ci.md](docs/ci.md)
- [tasks/plan.md](tasks/plan.md), [tasks/todo.md](tasks/todo.md): how it was built, task by task
