#!/bin/sh
# Run every toolchain installer named in FAB_STACKS (comma list of stack ids; empty = all).
# Each stack has deploy/toolchains/<stack id>.sh (SPEC §3a); an unknown id fails the build.
# `install.sh --only <id>` runs just that installer (if selected); `--except <id>` all the others.
# The goose Dockerfile uses them to give a heavy toolchain (esp32-idf) its own cached layer.
set -eu
here=$(dirname "$0")
mode=all
pick=
case "${1:-}" in
  --only | --except) mode=${1#--}; pick=${2:?"$1 needs a stack id"} ;;
  "") ;;
  *) echo "usage: install.sh [--only <id> | --except <id>]" >&2; exit 2 ;;
esac
stacks=$(printf '%s' "${FAB_STACKS:-}" | tr ',' ' ')
if [ -z "$(printf '%s' "$stacks" | tr -d ' ')" ]; then
  stacks=$(for f in "$here"/*.sh; do b=$(basename "$f" .sh); [ "$b" = install ] || echo "$b"; done)
  [ "$mode" = only ] && stacks=$pick  # all stacks, one layer at a time
fi
for stack in $stacks; do
  if [ "$mode" = only ] && [ "$stack" != "$pick" ]; then continue; fi
  if [ "$mode" = except ] && [ "$stack" = "$pick" ]; then continue; fi
  script="$here/$stack.sh"
  if [ ! -f "$script" ]; then
    echo "no toolchain installer for stack '$stack' ($script)" >&2
    exit 1
  fi
  echo "--- toolchain: $stack"
  sh "$script"
done
