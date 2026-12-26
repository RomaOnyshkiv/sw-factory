"""GitHub as a :class:`~fab.integrations.git_provider.GitProvider` (REST API + ``git``).

The token (``GITHUB_TOKEN``) reaches ``git`` only through a credential helper that reads it from
the child's environment. The helper itself is configured with ``GIT_CONFIG_*`` variables, so the
token is never in an argument list, a remote URL, ``.git/config`` or an error message. The user's
own credential helpers are switched off for these calls, so the token is never stored either.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import SecretStr

from fab import __version__
from fab.integrations.git import Git, GitError
from fab.integrations.git_provider import ProviderError, RepoRef, check_pushable

log = logging.getLogger("fab.github")

API_URL = "https://api.github.com"
API_VERSION = "2022-11-28"
TIMEOUT_S = 30.0
# the name of the variable that carries the token to the credential helper, not a token
TOKEN_ENV = "FAB_GIT_TOKEN"  # noqa: S105  # nosec B105
CREDENTIAL_HELPER = (
    '!f() { test "$1" = get || exit 0; echo username=x-access-token; '
    f'echo "password=${TOKEN_ENV}"; }}; f'
)


def https_clone_url(repo: RepoRef) -> str:
    return f"https://github.com/{repo.slug}.git"


class GitHubProvider:
    def __init__(
        self,
        token: SecretStr,
        *,
        api_url: str = API_URL,
        git: Git | None = None,
        clone_url: Callable[[RepoRef], str] = https_clone_url,
        credential_host: str = "https://github.com",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._token = token
        self._api_url = api_url.rstrip("/")
        self.git = git or Git()
        self._clone_url = clone_url
        self._host = credential_host
        self._transport = transport

    # --- git ------------------------------------------------------------------------------------

    def git_env(self) -> dict[str, str]:
        """Environment for a git call that may authenticate to GitHub."""
        return {
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "credential.helper",
            "GIT_CONFIG_VALUE_0": "",  # drop the user's helpers: nothing stores our token
            "GIT_CONFIG_KEY_1": f"credential.{self._host}.helper",
            "GIT_CONFIG_VALUE_1": CREDENTIAL_HELPER,
            TOKEN_ENV: self._token.get_secret_value(),
        }

    async def clone(self, repo: RepoRef, dest: Path) -> None:
        try:
            await self.git.run(
                dest.parent,
                "clone",
                "--quiet",
                "--single-branch",
                "--origin",
                "origin",
                "--",
                self._clone_url(repo),
                str(dest),
                env=self.git_env(),
            )
        except GitError as exc:
            raise ProviderError(f"cannot clone {repo.slug}: {_last_line(exc)}") from exc

    async def push_branch(self, repo: RepoRef, workdir: Path, branch: str) -> None:
        check_pushable(branch, await self.default_branch(repo))
        try:
            await self.git.run(
                workdir,
                "push",
                "--quiet",
                "--no-verify",
                "origin",
                f"refs/heads/{branch}:refs/heads/{branch}",  # no '+': never forced
                env=self.git_env(),
            )
        except GitError as exc:
            raise ProviderError(f"cannot push {branch} to {repo.slug}: {_last_line(exc)}") from exc
        log.info("pushed %s to %s", branch, repo.slug)

    # --- REST -------------------------------------------------------------------------------------

    async def default_branch(self, repo: RepoRef) -> str:
        data = await self._request("GET", f"/repos/{repo.slug}", what=f"read {repo.slug}")
        branch = data.get("default_branch")
        if not isinstance(branch, str) or not branch:
            raise ProviderError(f"GitHub did not say which branch is the default of {repo.slug}")
        return branch

    async def branch_exists(self, repo: RepoRef, branch: str) -> bool:
        path = f"/repos/{repo.slug}/git/ref/heads/{quote(branch, safe='/')}"
        response = await self._send("GET", path)
        if response.status_code == 404:
            return False
        self._raise_for(response, f"look up branch {branch} in {repo.slug}")
        return True

    async def open_pr(self, repo: RepoRef, *, branch: str, base: str, title: str, body: str) -> str:
        check_pushable(branch, base)
        payload = {"title": title, "head": branch, "base": base, "body": body}
        response = await self._send("POST", f"/repos/{repo.slug}/pulls", json=payload)
        if response.status_code == 422 and "already exists" in response.text:
            existing = await self.pr_url(repo, branch)
            if existing is not None:
                log.info("pull request for %s already open: %s", branch, existing)
                return existing
        data = self._raise_for(response, f"open a pull request for {branch} on {repo.slug}")
        url = data.get("html_url")
        if not isinstance(url, str):
            raise ProviderError("GitHub created the pull request but returned no URL")
        log.info("opened pull request %s", url)
        return url

    async def pr_url(self, repo: RepoRef, branch: str) -> str | None:
        data = await self._request(
            "GET",
            f"/repos/{repo.slug}/pulls",
            params={"head": f"{repo.owner}:{branch}", "state": "open"},
            what=f"list pull requests of {repo.slug}",
        )
        if isinstance(data, list) and data and isinstance(data[0].get("html_url"), str):
            return str(data[0]["html_url"])
        return None

    async def _request(self, method: str, path: str, *, what: str, **kw: Any) -> Any:
        return self._raise_for(await self._send(method, path, **kw), what)

    async def _send(self, method: str, path: str, **kw: Any) -> httpx.Response:
        headers = {
            "Authorization": f"Bearer {self._token.get_secret_value()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": f"fab/{__version__}",
        }
        try:
            async with httpx.AsyncClient(
                base_url=self._api_url,
                headers=headers,
                timeout=TIMEOUT_S,
                transport=self._transport,
                follow_redirects=False,
            ) as client:
                return await client.request(method, path, **kw)
        except httpx.HTTPError as exc:
            raise ProviderError(f"GitHub is not reachable ({type(exc).__name__})") from None

    @staticmethod
    def _raise_for(response: httpx.Response, what: str) -> Any:
        if response.is_success:
            return response.json() if response.content else {}
        code = response.status_code
        if code == 401:
            raise ProviderError(f"cannot {what}: GitHub rejected GITHUB_TOKEN (401)")
        reason = _github_message(response)
        if code in (403, 404):
            hint = "check that GITHUB_TOKEN can access the repository"
            raise ProviderError(f"cannot {what}: {reason} ({code}); {hint}")
        raise ProviderError(f"cannot {what}: {reason} ({code})")


def _github_message(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return response.reason_phrase or "error"
    message = str(data.get("message") or "error") if isinstance(data, dict) else "error"
    errors = data.get("errors") if isinstance(data, dict) else None
    details = [
        str(e.get("message")) for e in errors or [] if isinstance(e, dict) and e.get("message")
    ]
    return "; ".join([message, *details])[:300]


def _last_line(exc: GitError) -> str:
    text = str(exc).strip().splitlines()
    return text[-1][-300:] if text else "git failed"
