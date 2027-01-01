#!/bin/sh
# Toolchain installer for the `zig` stack (example external stack, T32). Same contract as
# deploy/toolchains/<id>.sh: run as root in the goose image, idempotent, checksums pinned
# (from https://ziglang.org/download/index.json).
set -eu
ZIG_VERSION=0.17.1
case "$(uname -m)" in
  aarch64 | arm64) arch=aarch64; sha=a1546d5646eb184437918d6635ca6b762a0e889eac09cef720ee7a1ed3fe7795 ;;
  x86_64 | amd64) arch=x86_64; sha=3581863e3cbcfd0fce0efc682ce7e9e93da96668a977791d356a26d2a7e9b17a ;;
  *) echo "zig.sh: unsupported architecture $(uname -m)" >&2; exit 1 ;;
esac
dir="/opt/zig-${arch}-linux-${ZIG_VERSION}"
if [ ! -x "$dir/zig" ]; then
  tmp=$(mktemp -d)
  curl -fsSL -o "$tmp/zig.txz" \
    "https://ziglang.org/download/${ZIG_VERSION}/zig-${arch}-linux-${ZIG_VERSION}.tar.xz"
  echo "${sha}  $tmp/zig.txz" | sha256sum -c -
  tar -C /opt -xJf "$tmp/zig.txz"
  rm -rf "$tmp"
fi
ln -sf "$dir/zig" /usr/local/bin/zig
zig version
