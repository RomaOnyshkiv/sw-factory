#!/bin/sh
# esp32-micropython stack (SPEC §3a): mpy-cross and the unix port, built from the MicroPython
# release tarball (checksum pinned), plus unittest from the bundled micropython-lib for the
# unix-port tests (fab-mpy-test + fab_unix_runner.py), and fab-mpy-compile. Host tests, ruff and mypy run through uv.
set -eu

MICROPYTHON_VERSION=1.29.0
MICROPYTHON_SHA256=d925a7c664e79a2bdf3dfcb285ba5e2237041cc35a0bd4ee573b6c5711efeca0
STUBS_VERSION=1.29.0.post1

build_deps="make gcc libc6-dev pkg-config xz-utils"
apt-get update
apt-get install -y --no-install-recommends $build_deps
tmp=$(mktemp -d)
curl -fsSL -o "$tmp/mp.tar.xz" \
  "https://github.com/micropython/micropython/releases/download/v${MICROPYTHON_VERSION}/micropython-${MICROPYTHON_VERSION}.tar.xz"
echo "${MICROPYTHON_SHA256}  $tmp/mp.tar.xz" | sha256sum -c -
tar -xJf "$tmp/mp.tar.xz" -C "$tmp"
src="$tmp/micropython-${MICROPYTHON_VERSION}"
jobs=$(nproc)
make -C "$src/mpy-cross" -j"$jobs" >/dev/null
# no FFI, TLS or btree: tests need the language and the pure modules, not host bindings
make -C "$src/ports/unix" -j"$jobs" MICROPY_PY_FFI=0 MICROPY_PY_SSL=0 MICROPY_PY_BTREE=0 \
  MICROPY_USE_READLINE=0 >/dev/null
install -m 0755 "$src/mpy-cross/build/mpy-cross" /usr/local/bin/mpy-cross
install -m 0755 "$src/ports/unix/build-standard/micropython" /usr/local/bin/micropython
# /usr/lib/micropython is on the unix port's default sys.path
stdlib="$src/lib/micropython-lib/python-stdlib"
mkdir -p /usr/lib/micropython
cp -r "$stdlib/unittest/unittest" /usr/lib/micropython/
install -m 0644 "$(dirname "$0")/fab_unix_runner.py" /usr/lib/micropython/fab_unix_runner.py
chmod -R a+rX /usr/lib/micropython
rm -rf "$tmp"
rm -rf /var/lib/apt/lists/*

install -m 0755 "$(dirname "$0")/fab-mpy-compile" /usr/local/bin/fab-mpy-compile
install -m 0755 "$(dirname "$0")/fab-mpy-test" /usr/local/bin/fab-mpy-test

# ESP32 + MicroPython stdlib stubs: plain top-level .pyi files, which mypy only reads from
# mypy_path, so they live at a fixed place with a config that points there (`mypy --config-file`).
uv pip install --quiet --python "$(command -v python3)" --target /opt/micropython/stubs \
  "micropython-esp32-stubs==${STUBS_VERSION}"
rm -rf /opt/micropython/stubs/*.dist-info /opt/micropython/stubs/bin
cat > /opt/micropython/mypy.ini <<'INI'
[mypy]
mypy_path = /opt/micropython/stubs
exclude = ^tests/(unix|hil)/
warn_unused_ignores = True
INI
# the stubs are third-party: report errors in the project, not in them
modules=$(cd /opt/micropython/stubs && for f in *; do
  case "$f" in *.pyi) echo "${f%.pyi}" ;; *) [ -d "$f" ] && echo "$f" "$f.*" ;; esac
done | tr ' ' '\n' | grep -v '^$' | paste -sd, -)
printf '\n[mypy-%s]\nignore_errors = True\n' "$modules" >> /opt/micropython/mypy.ini
chmod -R a+rX /opt/micropython

mpy-cross --version
micropython -c "import sys, unittest; print('micropython', sys.version)"

sh "$(dirname "$0")/fab-mpremote-setup"
