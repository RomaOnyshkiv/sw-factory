#!/bin/sh
# node stack (SPEC §3a): Node.js 24 LTS from nodejs.org (checksum pinned), with npm and corepack.
# pnpm and yarn run through corepack, which reads the version from the project's
# packageManager field. Caches live on /cache (ENV in Dockerfile.goose).
set -eu

NODE_VERSION=24.24.0
NODE_SHA256_ARM64=1d72b6c0f94bed300f455af7a57c373b1b899cf6768c51176b336a200db5de31
NODE_SHA256_AMD64=e18f625c59096773a08eabc889e41a9b44a265478ca3ad36441b66f8216dde17

case "$(dpkg --print-architecture)" in
  arm64) arch=arm64; sum=$NODE_SHA256_ARM64 ;;
  amd64) arch=x64; sum=$NODE_SHA256_AMD64 ;;
  *) echo "node: unsupported architecture $(dpkg --print-architecture)" >&2; exit 1 ;;
esac

apt-get update
apt-get install -y --no-install-recommends xz-utils
rm -rf /var/lib/apt/lists/*

tmp=$(mktemp -d)
curl -fsSL -o "$tmp/node.tar.xz" \
  "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-${arch}.tar.xz"
echo "${sum}  $tmp/node.tar.xz" | sha256sum -c -
mkdir -p /opt/node
tar -xJf "$tmp/node.tar.xz" -C /opt/node --strip-components=1
for tool in node npm npx corepack; do ln -sf "/opt/node/bin/$tool" "/usr/local/bin/$tool"; done
rm -rf "$tmp"

node --version
npm --version
corepack --version
