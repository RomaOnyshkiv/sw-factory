#!/usr/bin/env bash
# CI stage runner shared by the Jenkinsfile (and runnable locally).
# Usage: scripts/ci.sh <setup|lint|unit|integration|images|smoke|push>
# Exit codes: 0 ok, 1 failure, 2 usage error, 3 skipped-unavailable (no Docker or compose on the agent).
set -euo pipefail

cd "$(dirname "$0")/.."
REPORTS_DIR="${REPORTS_DIR:-reports}"
mkdir -p "$REPORTS_DIR"

uv_bin() {
  if command -v uv >/dev/null 2>&1; then
    command -v uv
  elif [[ -x .ci-venv/bin/uv ]]; then
    echo .ci-venv/bin/uv
  else
    return 1
  fi
}

# Some tests call `uv` themselves; put the one we use (maybe .ci-venv's) on PATH.
uv_on_path() {
  PATH="$(cd "$(dirname "$1")" && pwd):$PATH"
  export PATH
}

stage_setup() {
  if ! uv_bin >/dev/null; then
    echo "uv not found; bootstrapping into .ci-venv"
    python3 -m venv .ci-venv
    .ci-venv/bin/pip install --quiet --disable-pip-version-check uv
  fi
  local uv
  uv="$(uv_bin)"
  "$uv" --version
  "$uv" sync --locked
  "$uv" run python --version
}

stage_lint() {
  local uv
  uv="$(uv_bin)"
  "$uv" run ruff check --output-format=junit -o "$REPORTS_DIR/junit-ruff.xml" . \
    || { "$uv" run ruff check .; return 1; }
  "$uv" run ruff format --check .
  "$uv" run mypy src --junit-xml "$REPORTS_DIR/junit-mypy.xml"
  "$uv" run bandit -c pyproject.toml -r src -q
}

stage_unit() {
  local uv
  uv="$(uv_bin)"
  uv_on_path "$uv"
  COVERAGE_FILE="$REPORTS_DIR/cov-unit.data" "$uv" run pytest tests/unit tests/stacks -q \
    --junitxml="$REPORTS_DIR/junit-unit.xml" --cov --cov-report=
}

stage_integration() {
  if [[ ! -d tests/integration ]]; then
    echo "No tests/integration directory yet; nothing to run."
    return 0
  fi
  if ! docker info >/dev/null 2>&1; then
    echo "Docker is not available on this agent; integration tests skipped." >&2
    return 3
  fi
  local uv
  uv="$(uv_bin)"
  uv_on_path "$uv"
  COVERAGE_FILE="$REPORTS_DIR/cov-integration.data" "$uv" run pytest tests/integration tests/e2e -q \
    --junitxml="$REPORTS_DIR/junit-integration.xml" --cov --cov-report=
  # both suites ran in this workspace: combine them and enforce the coverage gates (T33)
  UV="$uv" scripts/coverage-gate.sh "$REPORTS_DIR/cov-unit.data" "$REPORTS_DIR/cov-integration.data" \
    --xml "$REPORTS_DIR/coverage.xml"
}

# --- images (T24): native build on this agent (arm64 on the Pi) ----------------------------------

IMAGE_TAG="${IMAGE_TAG:-ci-$(git rev-parse --short HEAD 2>/dev/null || echo local)}"

need_docker() {
  if ! docker info >/dev/null 2>&1; then
    echo "Docker is not available on this agent; skipped." >&2
    return 3
  fi
}

stage_images() {
  need_docker || return $?
  local name
  for name in fabric goose; do
    # no provenance attestation: same code, same image id (see src/fab/deploy.py)
    BUILDX_NO_DEFAULT_ATTESTATIONS=1 docker build \
      -f "deploy/docker/Dockerfile.$name" \
      -t "fab-$name:local" -t "fab-$name:$IMAGE_TAG" \
      --build-arg "FAB_STACKS=${FAB_STACKS:-}" .
  done
  docker image ls --filter "reference=fab-*:$IMAGE_TAG"
}

stage_smoke() {
  need_docker || return $?
  if ! docker compose version >/dev/null 2>&1; then
    echo "The docker compose plugin is not installed on this agent; skipped." >&2
    return 3
  fi
  local uv
  uv="$(uv_bin)"
  # fab --deploy docker with the images built above (compose reuses fab-*:local), then a whole
  # task through fabric, goose and mongo. On a Raspberry Pi 4 set FAB_MONGO_IMAGE=mongo:4.4.18.
  FAB_DOCKER_TESTS=1 "$uv" run pytest tests/e2e/test_docker_smoke.py -q -p no:randomly \
    --junitxml="$REPORTS_DIR/junit-smoke.xml"
}

stage_push() {
  # Pushes <PUSH_TAG>-<arch> to GHCR. Needs GHCR_USER and GHCR_TOKEN (a PAT with
  # write:packages) from Jenkins credentials; the token goes to docker on stdin only.
  need_docker || return $?
  : "${PUSH_TAG:?PUSH_TAG is required}" "${GHCR_USER:?GHCR_USER is required}"
  : "${GHCR_TOKEN:?GHCR_TOKEN is required}" "${GHCR_OWNER:?GHCR_OWNER is required}"
  local arch owner name ref
  arch="$(docker version --format '{{.Server.Arch}}')"
  owner="$(printf '%s' "$GHCR_OWNER" | tr '[:upper:]' '[:lower:]')"
  printf '%s' "$GHCR_TOKEN" | docker login ghcr.io -u "$GHCR_USER" --password-stdin
  for name in fabric goose; do
    ref="ghcr.io/$owner/fab-$name:$PUSH_TAG-$arch"
    docker tag "fab-$name:$IMAGE_TAG" "$ref"
    docker push "$ref"
  done
  docker logout ghcr.io
}

case "${1:-}" in
  setup) stage_setup ;;
  lint) stage_lint ;;
  unit) stage_unit ;;
  integration) stage_integration ;;
  images) stage_images ;;
  smoke) stage_smoke ;;
  push) stage_push ;;
  *) echo "usage: $0 <setup|lint|unit|integration|images|smoke|push>" >&2; exit 2 ;;
esac
