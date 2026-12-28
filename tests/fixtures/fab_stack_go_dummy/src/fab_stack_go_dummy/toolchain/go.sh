#!/bin/sh
# Toolchain installer for the `go` stack (example external stack, T32). Same contract as
# deploy/toolchains/<id>.sh: run as root in the goose image, idempotent, checksums pinned.
set -eu
GO_VERSION=1.27.5
case "$(uname -m)" in
  aarch64 | arm64) arch=arm64; sha=6646f0fca41f88090aef3ebbfc2b93a80b33c329f16f8a140302809eea0ebbdb ;;
  x86_64 | amd64) arch=amd64; sha=174b28eaedab04ef98bf14ee72d24122d14f66fcde618c76028b61d9f88fff91 ;;
  *) echo "go.sh: unsupported architecture $(uname -m)" >&2; exit 1 ;;
esac
if [ ! -x /usr/local/go/bin/go ]; then
  tmp=$(mktemp -d)
  curl -fsSL -o "$tmp/go.tgz" "https://go.dev/dl/go${GO_VERSION}.linux-${arch}.tar.gz"
  echo "${sha}  $tmp/go.tgz" | sha256sum -c -
  tar -C /usr/local -xzf "$tmp/go.tgz"
  rm -rf "$tmp"
fi
ln -sf /usr/local/go/bin/go /usr/local/bin/go
ln -sf /usr/local/go/bin/gofmt /usr/local/bin/gofmt
go version
