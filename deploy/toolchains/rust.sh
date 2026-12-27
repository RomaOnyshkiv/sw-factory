#!/bin/sh
# rust stack (SPEC §3a): rustup (checksum pinned) with a pinned stable toolchain plus clippy and
# rustfmt, and a prebuilt cargo-audit. The toolchain lives read-only in /opt/rustup; at run time
# CARGO_HOME=/cache/cargo holds the registry and the advisory database (ENV in Dockerfile.goose).
set -eu

RUSTUP_VERSION=1.29.4
RUST_VERSION=1.101.0
CARGO_AUDIT_VERSION=0.23.0
RUSTUP_SHA256_ARM64=62688ed6e38d7331725d3d7d6029811188350be85d74f07f6edf22929a8a9125
RUSTUP_SHA256_AMD64=dd881cd289f588cae10e098b675fe77e2dc66cba7246a2ef2381f33a0f363c13
# cargo-audit publishes no checksums; these are the release tarballs' sha256, taken at pin time.
AUDIT_SHA256_ARM64=00eff3158429b9629abe8748e971f29f99ee53d4cff54a25072cbb15167bdda8
AUDIT_SHA256_AMD64=b77993532b253fcbf550996d7716465ec3d734d4e74e7f87bfb65a19add0fb59

case "$(dpkg --print-architecture)" in
  arm64) triple=aarch64-unknown-linux-gnu; rustup_sum=$RUSTUP_SHA256_ARM64; audit_sum=$AUDIT_SHA256_ARM64 ;;
  amd64) triple=x86_64-unknown-linux-gnu; rustup_sum=$RUSTUP_SHA256_AMD64; audit_sum=$AUDIT_SHA256_AMD64 ;;
  *) echo "rust: unsupported architecture $(dpkg --print-architecture)" >&2; exit 1 ;;
esac

apt-get update
apt-get install -y --no-install-recommends gcc libc6-dev pkg-config
rm -rf /var/lib/apt/lists/*

tmp=$(mktemp -d)
curl -fsSL -o "$tmp/rustup-init" \
  "https://static.rust-lang.org/rustup/archive/${RUSTUP_VERSION}/${triple}/rustup-init"
echo "${rustup_sum}  $tmp/rustup-init" | sha256sum -c -
chmod +x "$tmp/rustup-init"
RUSTUP_HOME=/opt/rustup CARGO_HOME=/opt/cargo "$tmp/rustup-init" -y --no-modify-path \
  --profile minimal --default-toolchain "$RUST_VERSION" --component clippy,rustfmt
for tool in cargo rustc rustup rustfmt cargo-fmt cargo-clippy clippy-driver; do
  ln -sf "/opt/cargo/bin/$tool" "/usr/local/bin/$tool"
done

audit="cargo-audit-${triple}-v${CARGO_AUDIT_VERSION}"
curl -fsSL -o "$tmp/audit.tgz" \
  "https://github.com/rustsec/rustsec/releases/download/cargo-audit%2Fv${CARGO_AUDIT_VERSION}/${audit}.tgz"
echo "${audit_sum}  $tmp/audit.tgz" | sha256sum -c -
tar -xzf "$tmp/audit.tgz" -C "$tmp"
install -m 0755 "$tmp/$audit/cargo-audit" /usr/local/bin/cargo-audit
rm -rf "$tmp" /opt/cargo/registry
chmod -R a+rX /opt/rustup /opt/cargo

RUSTUP_HOME=/opt/rustup cargo --version
RUSTUP_HOME=/opt/rustup cargo clippy --version
RUSTUP_HOME=/opt/rustup cargo fmt --version
cargo-audit --version
