# syntax=docker/dockerfile:1.7
# goose + the goose_runner shim + the stack toolchains (SPEC §3a). FAB_STACKS picks the
# toolchains: a comma list of stack ids, empty = every deploy/toolchains/<id>.sh.
ARG PYTHON_IMAGE=python:3.13-slim-bookworm

FROM ghcr.io/astral-sh/uv:0.9 AS uv

FROM ${PYTHON_IMAGE} AS runner
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /src
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
# The shim needs only fab.proc and fab.goose.command (stdlib) plus FastAPI/uvicorn, pinned by uv.lock.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv export --frozen --no-dev --no-emit-project --no-hashes -o /tmp/constraints.txt \
 && uv build --wheel -o /tmp/dist \
 && uv venv /opt/runner \
 && uv pip install --python /opt/runner/bin/python --no-deps /tmp/dist/*.whl \
 && uv pip install --python /opt/runner/bin/python -c /tmp/constraints.txt fastapi uvicorn

FROM ${PYTHON_IMAGE} AS goose
ARG TARGETARCH
ARG GOOSE_VERSION=1.64.0
ARG GOOSE_SHA256_ARM64=0249f932e4018d6989e6ab5333c4fbfc6c886e1e2fffe9f250610008737da0f2
ARG GOOSE_SHA256_AMD64=60d18abe7a93a38b4986192e317e11346761c4d25a5bd6faf831a1fc3246f4ad
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl bzip2 \
 && case "${TARGETARCH}" in \
      arm64) arch=aarch64; sum="${GOOSE_SHA256_ARM64}" ;; \
      amd64) arch=x86_64;  sum="${GOOSE_SHA256_AMD64}" ;; \
      *) echo "unsupported architecture: ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
 && curl -fsSL -o /tmp/goose.tar.bz2 \
      "https://github.com/block/goose/releases/download/v${GOOSE_VERSION}/goose-${arch}-unknown-linux-gnu.tar.bz2" \
 && echo "${sum}  /tmp/goose.tar.bz2" | sha256sum -c - \
 && tar -xjf /tmp/goose.tar.bz2 -C /tmp \
 && install -m 0755 /tmp/goose /usr/local/bin/goose

FROM ${PYTHON_IMAGE}
ARG FAB_STACKS=
# ESP-IDF chips to install compilers for (ESP-IDF install.sh syntax: esp32,esp32s3,esp32c3 or all)
ARG FAB_IDF_TARGETS=esp32
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates curl libxcb1 libdbus-1-3 \
 && rm -rf /var/lib/apt/lists/* \
 && printf '[safe]\n\tdirectory = *\n' > /etc/gitconfig \
 && useradd --uid 10001 --create-home --home-dir /home/fab fab \
 && install -d -m 1777 /workspaces /cache \
 && chmod 1777 /home/fab
COPY --from=uv /uv /uvx /usr/local/bin/
COPY --from=goose /usr/local/bin/goose /usr/local/bin/goose
COPY --from=runner /opt/runner /opt/runner
COPY --chmod=0755 deploy/docker/goose-entrypoint.sh /usr/local/bin/goose-entrypoint
# ESP-IDF first, in its own layer: it is the heaviest and changes least, so editing another
# toolchain does not download it again.
COPY deploy/toolchains/install.sh deploy/toolchains/esp32-idf.sh deploy/toolchains/fab-idf-* \
  /opt/toolchains/
RUN FAB_STACKS="${FAB_STACKS}" FAB_IDF_TARGETS="${FAB_IDF_TARGETS}" \
    sh /opt/toolchains/install.sh --only esp32-idf
COPY deploy/toolchains/ /opt/toolchains/
RUN FAB_STACKS="${FAB_STACKS}" sh /opt/toolchains/install.sh --except esp32-idf
ENV PATH=/usr/local/bin:/usr/bin:/bin \
    PYTHONUNBUFFERED=1 \
    HOME=/home/fab \
    XDG_CACHE_HOME=/cache \
    UV_CACHE_DIR=/cache/uv \
    UV_PYTHON_DOWNLOADS=never \
    JAVA_HOME=/opt/java/jdk-21 \
    MAVEN_ARGS="-B -ntp -Dmaven.repo.local=/cache/m2" \
    GRADLE_USER_HOME=/cache/gradle \
    RUSTUP_HOME=/opt/rustup \
    CARGO_HOME=/cache/cargo \
    CARGO_TERM_COLOR=never \
    GOPATH=/cache/go \
    GOMODCACHE=/cache/go/mod \
    GOCACHE=/cache/go-build \
    GOTOOLCHAIN=local \
    NPM_CONFIG_CACHE=/cache/npm \
    COREPACK_HOME=/cache/corepack \
    npm_config_store_dir=/cache/pnpm-store \
    COREPACK_ENABLE_DOWNLOAD_PROMPT=0 \
    npm_config_update_notifier=false \
    IDF_PATH=/opt/esp-idf \
    IDF_TOOLS_PATH=/opt/espressif \
    IDF_COMPONENT_CACHE_PATH=/cache/idf-components \
    PLATFORMIO_CORE_DIR=/cache/platformio \
    PLATFORMIO_SETTING_ENABLE_TELEMETRY=No \
    PLATFORMIO_SETTING_CHECK_PLATFORMIO_INTERVAL=0 \
    GOOSE_DISABLE_KEYRING=1 \
    FAB_WORKSPACE_ROOT=/workspaces \
    FAB_GOOSE_BIN=goose
USER 10001
WORKDIR /home/fab
EXPOSE 8421
HEALTHCHECK --interval=10s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8421/healthz', timeout=4)"]
ENTRYPOINT ["/usr/local/bin/goose-entrypoint"]
# The shim's venv stays off PATH: goose and the checks see the image's own python.
CMD ["/opt/runner/bin/uvicorn", "--factory", "goose_runner.app:create_app_from_env", "--host", "0.0.0.0", "--port", "8421", "--no-access-log"]
