#!/usr/bin/env bash
# Combine coverage data from the test jobs and enforce the gates (SPEC §7, T33):
#   - the whole code base (fab + goose_runner): at least 85 % (lines and branches),
#   - the engine (src/fab/engine): 100 % branch coverage.
# usage: scripts/coverage-gate.sh DATA_FILE... [--xml PATH]
set -euo pipefail
xml=""
files=()
while (($#)); do
  case "$1" in
    --xml) xml=${2:?--xml needs a path}; shift 2 ;;
    *) files+=("$1"); shift ;;
  esac
done
((${#files[@]})) || { echo "usage: coverage-gate.sh DATA_FILE... [--xml PATH]" >&2; exit 2; }
uv=${UV:-uv}
export COVERAGE_FILE=.coverage.combined
rm -f "$COVERAGE_FILE"
"$uv" run coverage combine --keep "${files[@]}"
[ -z "$xml" ] || "$uv" run coverage xml -q -o "$xml"
echo "--- whole code base (gate: 85 %)"
"$uv" run coverage report --skip-covered --fail-under=85
echo "--- engine (gate: 100 %)"
"$uv" run coverage report --include='src/fab/engine/*' --show-missing --fail-under=100
