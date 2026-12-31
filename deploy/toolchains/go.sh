#!/bin/sh
# go stack (SPEC §3a, T34): a pinned Go release (sha256 from https://go.dev/dl/?mode=json) in
# /usr/local/go, plus staticcheck and govulncheck built from pinned module versions (the go tool
# checks them against go.sum and the checksum database), and the fab-gofmt-check wrapper. At run
# time GOPATH/GOMODCACHE/GOCACHE live on /cache and GOTOOLCHAIN=local (ENV in Dockerfile.goose):
# a go.mod asking for a newer Go fails instead of downloading a toolchain.
set -eu
here=$(dirname "$0")

GO_VERSION=1.27.5
GO_SHA256_ARM64=6646f0fca41f88090aef3ebbfc2b93a80b33c329f16f8a140302809eea0ebbdb
GO_SHA256_AMD64=174b28eaedab04ef98bf14ee72d24122d14f66fcde618c76028b61d9f88fff91
STATICCHECK_VERSION=v0.8.2  # staticcheck 2026.2.2
GOVULNCHECK_VERSION=v1.11.0

case "$(dpkg --print-architecture)" in
  arm64) arch=arm64; sum=$GO_SHA256_ARM64 ;;
  amd64) arch=amd64; sum=$GO_SHA256_AMD64 ;;
  *) echo "go: unsupported architecture $(dpkg --print-architecture)" >&2; exit 1 ;;
esac

tmp=$(mktemp -d)
if [ "$(/usr/local/go/bin/go env GOVERSION 2>/dev/null || true)" != "go${GO_VERSION}" ]; then
  curl -fsSL -o "$tmp/go.tgz" "https://go.dev/dl/go${GO_VERSION}.linux-${arch}.tar.gz"
  echo "${sum}  $tmp/go.tgz" | sha256sum -c -
  rm -rf /usr/local/go
  tar -C /usr/local -xzf "$tmp/go.tgz"
fi
ln -sf /usr/local/go/bin/go /usr/local/bin/go
ln -sf /usr/local/go/bin/gofmt /usr/local/bin/gofmt

# the tools are built in a throwaway GOPATH; only the binaries stay (one module per go install)
for tool in "honnef.co/go/tools/cmd/staticcheck@${STATICCHECK_VERSION}" \
  "golang.org/x/vuln/cmd/govulncheck@${GOVULNCHECK_VERSION}"; do
  env GOPATH="$tmp/gopath" GOCACHE="$tmp/cache" GOTOOLCHAIN=local GOFLAGS=-trimpath \
    GOBIN=/usr/local/bin CGO_ENABLED=0 go install "$tool"
done
install -m 0755 "$here/fab-gofmt-check" /usr/local/bin/fab-gofmt-check
chmod -R u+w "$tmp" && rm -rf "$tmp"

go version
staticcheck -version
govulncheck -version | head -n 3
