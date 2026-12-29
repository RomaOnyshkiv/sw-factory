# CI

Two CI systems run the same checks:

| System | Where | Triggers | What |
|---|---|---|---|
| GitHub Actions (`.github/workflows/ci.yml`) | GitHub-hosted runners | push to `main`, every PR | lint, mypy, bandit; unit tests on Python 3.13 and 3.14; integration tests; the coverage gate |
| GitHub Actions (`.github/workflows/images.yml`) | GitHub-hosted runners | PRs touching the images, push to `main`, tags `v*` | fabric + goose images for `linux/amd64` and `linux/arm64` (QEMU); docker and k8s (k3d) smoke tests; **tags push** to GHCR |
| Jenkins (`Jenkinsfile`) | Raspberry Pi (arm64) | **every branch and PR** (multibranch) | setup, lint, unit, integration (needs Docker) + the coverage gate, images (native arm64), docker smoke; **`main` and tags push** `-arm64` tags |

The Jenkins stage logic lives in `scripts/ci.sh`, so you can reproduce any stage locally:

```bash
scripts/ci.sh setup         # installs uv into .ci-venv if missing, then uv sync --locked
scripts/ci.sh lint          # ruff, ruff format --check, mypy, bandit
scripts/ci.sh unit          # pytest tests/unit tests/stacks; coverage data -> reports/cov-unit.data
scripts/ci.sh integration   # pytest tests/integration tests/e2e (exit 3 without Docker), then the coverage gate
scripts/ci.sh images        # docker build both images for this machine's arch (fab-*:local, fab-*:$IMAGE_TAG)
scripts/ci.sh smoke         # fab --deploy docker + a whole task through the stack (FAB_DOCKER_TESTS=1)
scripts/stack-tests.sh [marker]  # tests/stacks inside the goose image, e.g. stack_java (also a job in images.yml)
scripts/ci.sh push          # tag + push ghcr.io/<owner>/fab-*:$PUSH_TAG-<arch> (GHCR_USER/GHCR_TOKEN/GHCR_OWNER)
```

**Coverage gate** (`scripts/coverage-gate.sh DATA_FILE... [--xml PATH]`): it combines the unit
and integration coverage data and fails below **85 %** for the whole code base, or below
**100 % branch coverage** for the engine (`src/fab/engine`). On GitHub it is the `coverage` job;
on Jenkins it ends the integration stage and writes `reports/coverage.xml` for the coverage
plug-in. Code that cannot run on purpose is marked `# pragma: no cover - <why>`; anything else in
the engine needs a test.

## Images

| Where | Tags | Architectures |
|---|---|---|
| GitHub Actions, tag `v1.2.3` | `ghcr.io/<owner>/fab-fabric:1.2.3`, `:1.2`, `:latest` (same for `fab-goose`) | `linux/amd64` + `linux/arm64` (one manifest) |
| Jenkins on the Pi, `main` / tag `v1.2.3` | `ghcr.io/<owner>/fab-fabric:main-arm64`, `:v1.2.3-arm64` | `linux/arm64` (native) |

The two never write the same tag. To deploy published images instead of building, set both in `.env`:
`FAB_FABRIC_IMAGE=ghcr.io/<owner>/fab-fabric:1.2.3` and `FAB_GOOSE_IMAGE=ghcr.io/<owner>/fab-goose:1.2.3`.
`fab --deploy docker|k8s` then pulls them with your own `docker login` (k8s imports them into the
k3d cluster, so the cluster needs no pull secret). GHCR packages are private until you make them public;
then `docker login ghcr.io` is needed on the machine that deploys.

Check a release has both architectures: `docker manifest inspect ghcr.io/<owner>/fab-goose:1.2.3`.

Exit codes: `0` ok, `1` failure, `2` usage error, `3` skipped because a dependency is missing
(Jenkins marks the build **UNSTABLE**, not failed).

## Jenkins on the Raspberry Pi: setup

### Agent prerequisites
- 64-bit Raspberry Pi OS (Debian bookworm or newer), `git`, `python3` with `python3-venv`.
- `uv` (recommended: `curl -LsSf https://astral.sh/uv/install.sh | sh` for the `jenkins` user).
  If it's missing, `scripts/ci.sh setup` installs it into `.ci-venv` via pip. uv downloads Python 3.13 automatically.
- Docker with buildx and the compose plugin (Debian: `sudo apt install docker.io docker-buildx docker-compose`;
  without compose the docker smoke stage is skipped), with the `jenkins` user in the `docker` group, for integration tests (testcontainers),
  the image build and the docker smoke test:
  `sudo usermod -aG docker jenkins && sudo systemctl restart jenkins`.

- Alternatively, run the builds on an agent whose user is already in the `docker` group, and set the
  built-in node's executors to 0 so that no build lands on a node without Docker.
- Raspberry Pi 4 (ARMv8.0) cannot run `mongo:7`: give the agent `FAB_MONGO_IMAGE=mongo:4.4.18`
  (*Manage Jenkins → Nodes → the Pi → Environment variables*). A Pi 5 runs `mongo:7`.
- Disk: the goose image with every toolchain is large (Phase 7 adds ESP-IDF and a JDK). Prune now and
  then: `docker image prune -f --filter "until=168h"`.

### Plugins
`workflow-aggregator` (Pipeline), `pipeline-model-definition`, `git`, `github-branch-source`,
`junit`, `coverage`, `timestamper`, `ws-cleanup`.

### Credentials
- `github-sw-factory`: *Username with password* (GitHub user + fine-grained PAT with `contents:read`,
  `metadata:read`, `pull_requests:read`, `commit_statuses:write`). It's used by the branch source.
- `ghcr-push`: *Username with password*: your GitHub user + a classic PAT with `write:packages`
  (fine-grained PATs cannot push to GHCR yet). Only the *Push images* stage (`main` and tags) uses it, by ID;
  `scripts/ci.sh push` hands the token to `docker login --password-stdin`, never on a command line.

### Multibranch job
1. *New Item → Multibranch Pipeline* → name `sw-factory`.
2. *Branch Sources → GitHub*: credentials `github-sw-factory`, repository `https://github.com/RomaOnyshkiv/sw-factory`.
3. Behaviours: *Discover branches: All branches*; *Discover PRs from origin: merging the PR with the target*.
4. *Build Configuration*: by Jenkinsfile, script path `Jenkinsfile`.
5. *Scan triggers*: if the Pi isn't reachable from GitHub, *Periodically if not otherwise run*, every 5 minutes.
   If it is reachable, add a GitHub webhook `https://<jenkins>/github-webhook/` instead.
6. *Orphaned item strategy*: discard old items, keep 7 days.

With several agents, label the Pi `raspberry-pi` and change `agent any` to `agent { label 'raspberry-pi' }`.

### Validating the Jenkinsfile
```bash
curl -s -X POST --user "$JENKINS_USER:$JENKINS_TOKEN" \
  -F "jenkinsfile=<Jenkinsfile" "$JENKINS_URL/pipeline-model-converter/validate"
```
