"""Requirement files sent with ``multipart/form-data`` (SPEC §4).

An upload is copied to ``FAB_WORKSPACE_ROOT/.uploads/<random>/<name>``, where the worker's intake
reads it like any local requirements file. Only the base name of the client's file name is kept,
reduced to safe characters, so a name can never point outside that directory. The size limit is
the loader's own (``MAX_FILE_BYTES``) and is enforced while copying.
"""

from __future__ import annotations

import re
import secrets
import shutil
from pathlib import Path, PurePath
from typing import BinaryIO

from fab.integrations.sources import MAX_FILE_BYTES, SUPPORTED_SUFFIXES

UPLOADS_DIR = ".uploads"
CHUNK = 1024 * 1024
MAX_NAME = 80
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


class UploadError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status


def safe_name(filename: str | None) -> str:
    """``../../etc/My Spec.MD`` -> ``My_Spec.md``; raises for unsupported types."""
    base = PurePath((filename or "").replace("\\", "/")).name
    suffix = PurePath(base).suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise UploadError(
            415,
            f"unsupported requirements file type {suffix or '(none)'!r}; "
            f"supported: {', '.join(SUPPORTED_SUFFIXES)}",
        )
    stem = _UNSAFE.sub("_", PurePath(base).stem).strip("._-")[: MAX_NAME - len(suffix)]
    return f"{stem or 'requirements'}{suffix}"


def store(root: Path, filename: str | None, data: BinaryIO) -> Path:
    """Copy an upload under ``root/.uploads``; returns its absolute path (blocking I/O)."""
    name = safe_name(filename)
    folder = root / UPLOADS_DIR / secrets.token_hex(8)
    folder.mkdir(parents=True, mode=0o700)
    target = folder / name
    written = 0
    try:
        with target.open("xb") as out:
            while chunk := data.read(CHUNK):
                written += len(chunk)
                if written > MAX_FILE_BYTES:
                    raise UploadError(
                        413, f"the requirements file exceeds {MAX_FILE_BYTES // (1024 * 1024)} MiB"
                    )
                out.write(chunk)
        if written == 0:
            raise UploadError(422, "the requirements file is empty")
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return target.resolve()


def discard(path: Path) -> None:
    """Remove a stored upload and its folder (the task it was for was not created)."""
    shutil.rmtree(path.parent, ignore_errors=True)
