#!/bin/sh
# python stack (SPEC §3a): its checks need only uv (venv, pip, and the check tools it installs
# per project); CPython 3.13 is the image's own. uv itself is copied in by Dockerfile.goose.
set -eu
uv --version
python3 --version
