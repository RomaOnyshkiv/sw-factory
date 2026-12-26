# CI

Two CI systems run the same checks:

| System | Where | Triggers | What |
|---|---|---|---|
| GitHub Actions (`.github/workflows/ci.yml`) | GitHub-hosted runners | push to `main`, every PR | lint, mypy, bandit; unit tests on Python 3.13 and 3.14 |
| Jenkins (`Jenkinsfile`) | Raspberry Pi (arm64) | **every branch and PR** (multibranch) | setup, lint, unit (+ coverage), integration (needs Docker) |

The Jenkins stage logic lives in `scripts/ci.sh`, so you can reproduce any stage locally:

```bash
scripts/ci.sh setup         # installs uv into .ci-venv if missing, then uv sync --locked
scripts/ci.sh lint          # ruff, ruff format --check, mypy, bandit
scripts/ci.sh unit          # pytest tests/unit + coverage -> reports/
scripts/ci.sh integration   # pytest tests/integration; exit 3 if Docker is unavailable
```

Exit codes: `0` ok, `1` failure, `2` usage error, `3` skipped because a dependency is missing
(Jenkins marks the build **UNSTABLE**, not failed).

## Jenkins on the Raspberry Pi: setup

### Agent prerequisites
- 64-bit Raspberry Pi OS (Debian bookworm or newer), `git`, `python3` with `python3-venv`.
- `uv` (recommended: `curl -LsSf https://astral.sh/uv/install.sh | sh` for the `jenkins` user).
  If it's missing, `scripts/ci.sh setup` installs it into `.ci-venv` via pip. uv downloads Python 3.13 automatically.
- Docker, with the `jenkins` user in the `docker` group, for integration tests (testcontainers) and, later, image builds:
  `sudo usermod -aG docker jenkins && sudo systemctl restart jenkins`.

### Plugins
`workflow-aggregator` (Pipeline), `pipeline-model-definition`, `git`, `github-branch-source`,
`junit`, `coverage`, `timestamper`, `ws-cleanup`.

### Credentials
- `github-sw-factory`: *Username with password* (GitHub user + fine-grained PAT with `contents:read`,
  `metadata:read`, `pull_requests:read`, `commit_statuses:write`). It's used by the branch source.
  The pipeline itself references no secrets yet. Later stages (image push, T24) will use credentials **by ID**,
  never inline.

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
