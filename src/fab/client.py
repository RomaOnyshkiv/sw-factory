"""HTTP client for the fab REST API (used by the ``fab`` CLI and the TUI).

Every call sends the API key and the local OS user (``X-Fab-User``), so tasks, answers and
decisions are recorded under the human at the keyboard (SPEC §4 Authentication).
"""

from __future__ import annotations

import builtins
import getpass
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from fab import __version__

API = "/api/v1"
_USER_OK = re.compile(r"[^A-Za-z0-9._@-]+")


class ClientError(Exception):
    """The fabric refused the request (4xx/5xx); ``detail`` is its problem ``detail``."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


class Unreachable(Exception):
    """No fab server answers at the configured URL."""


def os_user() -> str:
    """The local user name, reduced to what the API accepts in ``X-Fab-User``."""
    try:
        name = getpass.getuser()
    except (KeyError, OSError):
        name = "unknown"
    cleaned = _USER_OK.sub("_", name).lstrip("._@-")[:64]
    return cleaned or "unknown"


@dataclass(frozen=True)
class LogEvent:
    """One log line, the run's final status, or (both None) a keep-alive."""

    line: str | None = None
    end_status: str | None = None


class FabClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        user: str | None = None,
        timeout_s: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        headers = {
            "Authorization": f"Bearer {api_key}",
            "X-Fab-User": user or os_user(),
            "User-Agent": f"fab-cli/{__version__}",
        }
        self._http = httpx.Client(
            base_url=self.base_url, headers=headers, timeout=timeout_s, transport=transport
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> FabClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # --- plumbing -------------------------------------------------------------------------------

    def _request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        try:
            response = self._http.request(method, path, **kw)
        except httpx.TransportError as exc:
            raise Unreachable(f"cannot reach the fab server at {self.base_url}: {exc}") from None
        if response.status_code >= 400:
            raise ClientError(response.status_code, _detail(response))
        return response

    def _json(self, method: str, path: str, **kw: Any) -> Any:
        return self._request(method, path, **kw).json()

    # --- probes ---------------------------------------------------------------------------------

    def healthy(self) -> bool:
        try:
            return self._http.get("/healthz", timeout=2.0).status_code == 200
        except httpx.TransportError:
            return False

    # --- tasks ----------------------------------------------------------------------------------

    def submit(
        self,
        *,
        source_type: str,
        value: str,
        destination_type: str,
        destination: str,
        stack: str | None = None,
        summary: str | None = None,
    ) -> dict[str, Any]:
        """``source_type`` prompt/jira sends ``value`` as text; file uploads the file at it."""
        extra = {k: v for k, v in {"stack": stack, "summary": summary}.items() if v}
        if source_type == "file":
            path = Path(value)
            with path.open("rb") as f:
                return self._json(  # type: ignore[no-any-return]
                    "POST",
                    f"{API}/tasks",
                    files={"file": (path.name, f)},
                    data={"destination_type": destination_type, "destination": destination} | extra,
                )
        body = {
            "source": {"type": source_type, "value": value},
            "destination": {"type": destination_type, "value": destination},
        } | extra
        return self._json("POST", f"{API}/tasks", json=body)  # type: ignore[no-any-return]

    def list(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": limit}
        if status:
            params["status"] = status
        return self._json("GET", f"{API}/tasks", params=params)  # type: ignore[no-any-return]

    def show(self, task_id: str) -> dict[str, Any]:
        return self._json("GET", f"{API}/tasks/{task_id}")  # type: ignore[no-any-return]

    def answer(self, task_id: str, text: str) -> dict[str, Any]:
        return self._json(  # type: ignore[no-any-return]
            "POST", f"{API}/tasks/{task_id}/answer", json={"answer": text}
        )

    def approve(self, task_id: str) -> dict[str, Any]:
        return self._json("POST", f"{API}/tasks/{task_id}/approve")  # type: ignore[no-any-return]

    def reject(self, task_id: str, comment: str | None) -> dict[str, Any]:
        return self._json(  # type: ignore[no-any-return]
            "POST", f"{API}/tasks/{task_id}/reject", json={"comment": comment}
        )

    def cancel(self, task_id: str) -> dict[str, Any]:
        return self._json("POST", f"{API}/tasks/{task_id}/cancel")  # type: ignore[no-any-return]

    def retry(self, task_id: str) -> dict[str, Any]:
        return self._json("POST", f"{API}/tasks/{task_id}/retry")  # type: ignore[no-any-return]

    def stacks(self) -> builtins.list[dict[str, Any]]:
        return self._json("GET", f"{API}/stacks")  # type: ignore[no-any-return]

    # --- logs -----------------------------------------------------------------------------------

    def logs(self, task_id: str, *, tail: int = 200) -> str:
        return self._request("GET", f"{API}/tasks/{task_id}/logs", params={"tail": tail}).text

    def follow(self, task_id: str, *, tail: int = 200) -> Iterator[LogEvent]:
        """Server-Sent Events from ``?follow=1``: each log line, then the final status."""
        params = {"tail": tail, "follow": 1}
        try:
            with self._http.stream(
                "GET",
                f"{API}/tasks/{task_id}/logs",
                params=params,
                timeout=httpx.Timeout(30.0, read=None),
            ) as response:
                if response.status_code >= 400:
                    response.read()
                    raise ClientError(response.status_code, _detail(response))
                event = "message"
                for raw in response.iter_lines():
                    if raw.startswith(":"):
                        yield LogEvent()  # keep-alive: lets a reader check for cancellation
                        continue
                    if raw == "":
                        event = "message"
                        continue
                    field, _, value = raw.partition(":")
                    value = value.removeprefix(" ")
                    if field == "event":
                        event = value
                    elif field == "data" and event == "end":
                        yield LogEvent(end_status=value)
                        return
                    elif field == "data":
                        yield LogEvent(line=value)
        except httpx.TransportError as exc:
            raise Unreachable(f"lost the fab server at {self.base_url}: {exc}") from None


def _detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text.strip() or response.reason_phrase
    if not isinstance(body, dict):
        return str(body)
    detail = str(body.get("detail") or body.get("title") or response.reason_phrase)
    errors = body.get("errors")
    if isinstance(errors, list) and errors:
        parts = [
            f"{'.'.join(str(x) for x in e.get('loc', []) if x != 'body')}: {e.get('msg', '')}"
            for e in errors
            if isinstance(e, dict)
        ]
        detail = f"{detail} ({'; '.join(parts)})"
    return detail
