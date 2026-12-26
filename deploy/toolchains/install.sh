#!/bin/sh
# Run every toolchain installer named in FAB_STACKS (comma list of stack ids; empty = all).
# Each stack has deploy/toolchains/<stack id>.sh (SPEC §3a); an unknown id fails the build.
set -eu
here=$(dirname "$0")
stacks=$(printf '%s' "${FAB_STACKS:-}" | tr ',' ' ')
if [ -z "$(printf '%s' "$stacks" | tr -d ' ')" ]; then
  stacks=$(for f in "$here"/*.sh; do b=$(basename "$f" .sh); [ "$b" = install ] || echo "$b"; done)
fi
for stack in $stacks; do
  script="$here/$stack.sh"
  if [ ! -f "$script" ]; then
    echo "no toolchain installer for stack '$stack' ($script)" >&2
    exit 1
  fi
  echo "--- toolchain: $stack"
  sh "$script"
done
