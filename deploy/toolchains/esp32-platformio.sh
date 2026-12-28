#!/bin/sh
# esp32-platformio stack (SPEC §3a): PlatformIO Core (the wheel's sha256 pinned) in its own venv,
# with `pio` on PATH. Platforms, toolchains and libraries are per project (platformio.ini pins
# them) and download on first use into PLATFORMIO_CORE_DIR=/cache/platformio (ENV in
# Dockerfile.goose), so they persist across runs.
set -eu

PIO_VERSION=6.2.0
PIO_WHEEL_SHA256=c3de675539f90cbd51466dd326f2fb64c7b83a54c7229b6c30c55865a85eddc2

apt-get update
# native tests compile with the host gcc
apt-get install -y --no-install-recommends gcc g++ libc6-dev
rm -rf /var/lib/apt/lists/*

tmp=$(mktemp -d)
wheel="$tmp/platformio-${PIO_VERSION}-py3-none-any.whl"
curl -fsSL -o "$wheel" \
  "https://files.pythonhosted.org/packages/py3/p/platformio/platformio-${PIO_VERSION}-py3-none-any.whl"
echo "${PIO_WHEEL_SHA256}  $wheel" | sha256sum -c -
uv venv --quiet --python "$(command -v python3)" /opt/platformio
uv pip install --quiet --python /opt/platformio/bin/python "$wheel"
rm -rf "$tmp"
ln -sf /opt/platformio/bin/pio /usr/local/bin/pio
ln -sf /opt/platformio/bin/platformio /usr/local/bin/platformio
chmod -R a+rX /opt/platformio

PLATFORMIO_CORE_DIR="$tmp-core" pio --version
rm -rf "$tmp-core"
