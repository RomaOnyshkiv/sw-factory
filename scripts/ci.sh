#!/usr/bin/env bash
# CI stage runner shared by the Jenkinsfile (and runnable locally).
# Usage: scripts/ci.sh <setup|lint|unit|integration>
# Exit codes: 0 ok, 1 failure, 2 usage error, 3 skipped-unavailable (integration without Docker).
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
  # Stack-profile tests (tests/stacks) call `uv` themselves, so it must be on PATH.
  PATH="$(cd "$(dirname "$uv")" && pwd):$PATH"
  export PATH
  "$uv" run pytest tests/unit tests/stacks -q \
    --junitxml="$REPORTS_DIR/junit-unit.xml" \
    --cov=fab --cov-report=xml:"$REPORTS_DIR/coverage.xml" --cov-report=term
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
  "$uv" run pytest tests/integration tests/e2e -q --junitxml="$REPORTS_DIR/junit-integration.xml"
}

case "${1:-}" in
  setup) stage_setup ;;
  lint) stage_lint ;;
  unit) stage_unit ;;
  integration) stage_integration ;;
  *) echo "usage: $0 <setup|lint|unit|integration>" >&2; exit 2 ;;
esac
