#!/bin/sh
# esp32-idf stack (SPEC §3a): ESP-IDF v5.5 from the release tag (the commit is pinned and
# checked), its compilers for FAB_IDF_TARGETS via ESP-IDF's own install.sh (which verifies every
# download's sha256), cppcheck, and the wrappers idf.py (ESP-IDF environment loaded),
# fab-idf-host-test (Unity tests on the linux target) and fab-idf-hil (on-board tests).
set -eu

IDF_VERSION=v5.5.7
IDF_COMMIT=90072eb93770b5edeea9fe97456a240fc71645fd
IDF_PATH=/opt/esp-idf
IDF_TOOLS_PATH=/opt/espressif
export IDF_PATH IDF_TOOLS_PATH

apt-get update
# cmake and ninja from Debian (ESP-IDF leaves them to the system on Linux); gcc and libbsd for
# the linux (host) target
apt-get install -y --no-install-recommends git wget flex bison gperf cmake ninja-build ccache libffi-dev \
  libssl-dev libusb-1.0-0 gcc g++ libc6-dev libbsd-dev cppcheck
rm -rf /var/lib/apt/lists/*

# the clone (dozens of submodules) and the tool downloads are large: retry network failures
retry() {
  n=1
  until "$@"; do
    [ "$n" -ge 3 ] && return 1
    echo "esp32-idf: attempt $n failed, retrying: $*" >&2
    n=$((n + 1))
    sleep 10
  done
}
clone() {
  rm -rf "$IDF_PATH"
  git -c advice.detachedHead=false clone --quiet --depth 1 --branch "$IDF_VERSION" \
    --recurse-submodules --shallow-submodules https://github.com/espressif/esp-idf.git "$IDF_PATH"
}
retry clone
actual=$(git -C "$IDF_PATH" rev-parse HEAD)
if [ "$actual" != "$IDF_COMMIT" ]; then
  echo "esp32-idf: $IDF_VERSION is $actual, expected $IDF_COMMIT" >&2
  exit 1
fi
# --enable-pytest: pytest-embedded for the hardware-in-the-loop tests (fab-idf-hil)
retry "$IDF_PATH/install.sh" --enable-pytest "${FAB_IDF_TARGETS:-esp32}"
# keep the tools and the python env; drop download archives and git history
rm -rf "$IDF_TOOLS_PATH/dist" "$IDF_PATH/.git"
find "$IDF_PATH" -name .git -prune -exec rm -rf {} + 2>/dev/null || true
chmod -R a+rX "$IDF_PATH" "$IDF_TOOLS_PATH"
# the Component Manager writes its root lock file here on every build (as the run user)
install -d -m 1777 "$IDF_TOOLS_PATH/root_managed_components"

here=$(dirname "$0")
install -m 0755 "$here/fab-idf-py" /usr/local/bin/idf.py
install -m 0755 "$here/fab-idf-host-test" /usr/local/bin/fab-idf-host-test
install -m 0755 "$here/fab-idf-hil" /usr/local/bin/fab-idf-hil

idf.py --version
cppcheck --version
