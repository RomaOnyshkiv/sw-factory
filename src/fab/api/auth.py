"""Bearer API keys from ``FAB_API_KEYS`` (SPEC §4 Authentication).

Every configured key is compared in constant time, and the loop never stops early, so the time
taken says nothing about which key (if any) almost matched. The key's *name* identifies the
caller. A trusted client (the ``fab`` CLI/TUI) may name the human it acts for in ``X-Fab-User``.
That header is attribution recorded as ``owner``/``answered_by``, not authentication.
"""

from __future__ import annotations

import hmac
import re
from dataclasses import dataclass

from fastapi import Request
from pydantic import SecretStr

from fab.api.problems import Problem

USER_HEADER = "X-Fab-User"
_USER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")


@dataclass(frozen=True)
class Caller:
    key_name: str
    user: str
    """Who is recorded as acting: ``X-Fab-User`` when sent, else the key name."""


def match_key(keys: dict[str, SecretStr], token: str) -> str | None:
    found: str | None = None
    given = token.encode()
    for name, secret in keys.items():
        if hmac.compare_digest(secret.get_secret_value().encode(), given):
            found = name
    return found


def authenticate(request: Request, keys: dict[str, SecretStr]) -> Caller:
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    name = match_key(keys, token.strip()) if scheme.lower() == "bearer" and token.strip() else None
    if name is None:
        raise Problem(
            401,
            "missing or invalid API key: send 'Authorization: Bearer <key>'",
            kind="unauthorized",
            headers={"WWW-Authenticate": 'Bearer realm="fab"'},
        )
    user = request.headers.get(USER_HEADER, "").strip()
    if user and not _USER.match(user):
        raise Problem(400, f"invalid {USER_HEADER} header", kind="bad-user")
    return Caller(key_name=name, user=user or name)
