#!/usr/bin/env bash
# Run stack-profile tests (tests/stacks) inside the goose image, where the real toolchains are.
# Usage: scripts/stack-tests.sh [pytest -m expression]   e.g. scripts/stack-tests.sh stack_java
# Builds fab-goose:local first unless SKIP_BUILD=1. Maven/Gradle/uv caches persist in the
# docker volume fab-stack-tests-cache-<your uid>; the container runs as you.
set -euo pipefail
cd "$(dirname "$0")/.."
marker="${1:-}"
if [[ "${SKIP_BUILD:-0}" != 1 ]]; then
  BUILDX_NO_DEFAULT_ATTESTATIONS=1 docker build -q -f deploy/docker/Dockerfile.goose \
    --build-arg "FAB_STACKS=${FAB_STACKS:-}" -t fab-goose:local . >/dev/null
fi
args=(tests/stacks -q -p no:cacheprovider)
[[ -n "$marker" ]] && args+=(-m "$marker")
exec docker run --rm --user "$(id -u):$(id -g)" \
  -v "$PWD:/src" -w /src \
  -v "fab-stack-tests-cache-$(id -u)":/cache \
  -e UV_PROJECT_ENVIRONMENT=/cache/fab-test-venv \
  -e UV_PYTHON=/usr/local/bin/python3 \
  --entrypoint uv fab-goose:local run --frozen pytest "${args[@]}"
