#!/bin/sh
# esp32-circuitpython stack (SPEC §3a): Adafruit's static mpy-cross for CircuitPython 11
# (installed as mpy-cross-circuitpython; Adafruit publishes no checksums, so the sha256 was taken
# at pin time) and fab-mpy-compile. Host tests, ruff and mypy run through uv.
set -eu

CIRCUITPYTHON_VERSION=11.0.1
SHA256_ARM64=cc3326f73fb5fcea1106c34d0021fda71aabc84015cab68f8df75a26e174de48
SHA256_AMD64=445de97748034b57bd083ed19fe9584ee6053ed24c79285b7d7d3a24768263c7
base=https://adafruit-circuit-python.s3.amazonaws.com/bin/mpy-cross

case "$(dpkg --print-architecture)" in
  arm64) url="$base/linux-aarch64/mpy-cross-linux-aarch64-${CIRCUITPYTHON_VERSION}.static-aarch64"; sum=$SHA256_ARM64 ;;
  amd64) url="$base/linux-amd64/mpy-cross-linux-amd64-${CIRCUITPYTHON_VERSION}.static"; sum=$SHA256_AMD64 ;;
  *) echo "esp32-circuitpython: unsupported architecture $(dpkg --print-architecture)" >&2; exit 1 ;;
esac

tmp=$(mktemp -d)
curl -fsSL -o "$tmp/mpy-cross" "$url"
echo "${sum}  $tmp/mpy-cross" | sha256sum -c -
install -m 0755 "$tmp/mpy-cross" /usr/local/bin/mpy-cross-circuitpython
rm -rf "$tmp"
install -m 0755 "$(dirname "$0")/fab-mpy-compile" /usr/local/bin/fab-mpy-compile

mpy-cross-circuitpython --version

sh "$(dirname "$0")/fab-mpremote-setup"
