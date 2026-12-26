"""Application configuration (SPEC §4 "Config").

Single source of configuration for every component. Values come from, in increasing precedence:
``~/.fab/.env`` → ``./.env`` → process environment. ``FAB_ENV_FILE`` replaces both files with one.
"""

from __future__ import annotations

import contextlib
import ipaddress
import os
import re
from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Self
from urllib.parse import urlsplit, urlunsplit

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

MASK = "****"
PLACEHOLDER_API_KEY = "change-me"  # noqa: S105 - documented placeholder, rejected outside local mode
_STACK_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_ESP32_TARGET = re.compile(r"^esp32[a-z0-9]*$")


class Mode(StrEnum):
    LOCAL = "local"
    DOCKER = "docker"
    K8S = "k8s"


class ConfigError(Exception):
    """Configuration is invalid. The message names the offending environment variables."""


def _require_http_url(value: str, *, allow_path: bool = True) -> str:
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError("must be an http(s) URL")
    if not allow_path and parts.path not in {"", "/"}:
        raise ValueError("must not contain a path")
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="FAB_",
        env_ignore_empty=True,
        extra="ignore",
        populate_by_name=True,
        frozen=True,
    )

    # --- service ----------------------------------------------------------------------------
    mode: Mode = Mode.LOCAL
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8420, ge=1, le=65535)
    api_keys: Annotated[dict[str, SecretStr], NoDecode] = Field(
        default=f"default:{PLACEHOLDER_API_KEY}",
        validate_default=True,
    )
    api_key: SecretStr | None = None
    """Key the ``fab`` CLI/TUI sends; defaults to the first of ``FAB_API_KEYS``."""
    api_url: str | None = None
    """Server the CLI/TUI talks to; defaults to ``http://FAB_API_HOST:FAB_API_PORT``."""
    mongo_uri: SecretStr = SecretStr("mongodb://localhost:27017/fab")
    workspace_root: Path = Field(default=Path("~/.fab/workspaces"), validate_default=True)
    projects_dir: Path | None = None
    """docker/k8s: the host directory mounted at the same path in both containers; local
    destinations must be inside it (in local mode it is not used)."""

    # --- engine -----------------------------------------------------------------------------
    max_fix_attempts: int = Field(default=3, ge=1, le=20)
    max_concurrent_runs: int = Field(default=1, ge=1, le=16)
    stage_timeout_min: int = Field(default=60, ge=1, le=24 * 60)

    # --- goose ------------------------------------------------------------------------------
    goose_bin: str = "goose"
    goose_provider: str | None = None
    goose_model: str | None = None
    goose_runner_url: str = "http://goose:8421"
    runner_token: SecretStr | None = None
    """Shared with the goose_runner shim (docker/k8s only)."""

    # --- notifications ----------------------------------------------------------------------
    webhook_url: SecretStr | None = None
    desktop_notify: bool = False

    # --- stacks / ESP32 ---------------------------------------------------------------------
    enabled_stacks: Annotated[list[str], NoDecode] = Field(default_factory=list)
    esp32_target: str = "esp32"
    hil_enabled: bool = False
    hil_port: str | None = None

    # --- third parties (no FAB_ prefix) -----------------------------------------------------
    github_token: SecretStr | None = Field(default=None, validation_alias="GITHUB_TOKEN")
    jira_base_url: str | None = Field(default=None, validation_alias="JIRA_BASE_URL")
    jira_email: str | None = Field(default=None, validation_alias="JIRA_EMAIL")
    jira_api_token: SecretStr | None = Field(default=None, validation_alias="JIRA_API_TOKEN")
    jira_status_in_progress: str = Field(
        default="In Progress", validation_alias="JIRA_STATUS_IN_PROGRESS"
    )
    jira_status_in_review: str = Field(
        default="In Review", validation_alias="JIRA_STATUS_IN_REVIEW"
    )

    # --- field validators -------------------------------------------------------------------
    @field_validator("api_keys", mode="before")
    @classmethod
    def _parse_api_keys(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        keys: dict[str, str] = {}
        for item in (part.strip() for part in value.split(",")):
            name, sep, key = item.partition(":")
            name, key = name.strip(), key.strip()
            if not sep or not name or not key:
                raise ValueError("expected comma-separated name:key pairs")
            if name in keys:
                raise ValueError(f"duplicate key name {name!r}")
            keys[name] = key
        return keys

    @field_validator("enabled_stacks", mode="before")
    @classmethod
    def _parse_stacks(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = [s.strip() for s in value.split(",") if s.strip()]
        for stack in value:
            if not _STACK_ID.match(stack):
                raise ValueError(f"invalid stack id {stack!r}")
        return value

    @field_validator("mongo_uri")
    @classmethod
    def _check_mongo_uri(cls, value: SecretStr) -> SecretStr:
        if urlsplit(value.get_secret_value()).scheme not in {"mongodb", "mongodb+srv"}:
            raise ValueError("must start with mongodb:// or mongodb+srv://")
        return value

    @field_validator("workspace_root")
    @classmethod
    def _expand_workspace(cls, value: Path) -> Path:
        return value.expanduser()

    @field_validator("projects_dir")
    @classmethod
    def _expand_projects(cls, value: Path | None) -> Path | None:
        if value is None or not str(value).strip():
            return None
        value = value.expanduser()
        if not value.is_absolute():
            raise ValueError("must be an absolute path")
        return value

    @field_validator("goose_runner_url")
    @classmethod
    def _check_runner_url(cls, value: str) -> str:
        return _require_http_url(value, allow_path=False)

    @field_validator("api_url")
    @classmethod
    def _check_api_url(cls, value: str | None) -> str | None:
        return None if value is None else _require_http_url(value, allow_path=False)

    @field_validator("webhook_url")
    @classmethod
    def _check_webhook(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            _require_http_url(value.get_secret_value())
        return value

    @field_validator("jira_base_url")
    @classmethod
    def _check_jira_url(cls, value: str | None) -> str | None:
        return None if value is None else _require_http_url(value).rstrip("/")

    @field_validator("esp32_target")
    @classmethod
    def _check_esp32_target(cls, value: str) -> str:
        if not _ESP32_TARGET.match(value):
            raise ValueError("must be an ESP-IDF target such as esp32, esp32s3, esp32c3")
        return value

    # --- cross-field rules ------------------------------------------------------------------
    @model_validator(mode="after")
    def _cross_checks(self) -> Self:
        if not self.api_keys:
            raise ValueError("FAB_API_KEYS needs at least one name:key pair")
        if self.hil_enabled and not self.hil_port:
            raise ValueError("FAB_HIL_PORT is required when FAB_HIL_ENABLED=true")
        jira = {
            "JIRA_BASE_URL": self.jira_base_url,
            "JIRA_EMAIL": self.jira_email,
            "JIRA_API_TOKEN": self.jira_api_token,
        }
        missing = [name for name, v in jira.items() if not v]
        if 0 < len(missing) < len(jira):
            raise ValueError(f"Jira is partially configured; also set {', '.join(missing)}")
        if self.mode is not Mode.LOCAL and any(
            k.get_secret_value() == PLACEHOLDER_API_KEY for k in self.api_keys.values()
        ):
            raise ValueError(
                f"FAB_API_KEYS still contains the placeholder {PLACEHOLDER_API_KEY!r}; "
                f"set real keys for mode {self.mode.value}"
            )
        if self.mode is not Mode.LOCAL and (
            self.runner_token is None or len(self.runner_token.get_secret_value()) < 16
        ):
            raise ValueError(
                f"FAB_RUNNER_TOKEN (16+ characters) is required for mode {self.mode.value}"
            )
        return self

    # --- helpers ----------------------------------------------------------------------------
    @property
    def client_key(self) -> str:
        if self.api_key is not None:
            return self.api_key.get_secret_value()
        return next(iter(self.api_keys.values())).get_secret_value()

    @property
    def client_url(self) -> str:
        if self.api_url:
            return self.api_url.rstrip("/")
        host = self.api_host
        with contextlib.suppress(ValueError):
            if ipaddress.ip_address(host).is_unspecified:  # bind-all: connect locally
                host = "127.0.0.1"
        if ":" in host:
            host = f"[{host}]"
        return f"http://{host}:{self.api_port}"

    @property
    def jira_configured(self) -> bool:
        return self.jira_api_token is not None

    def display(self) -> dict[str, str]:
        """Effective config as ``ENV_NAME -> value``, with every secret masked."""
        out: dict[str, str] = {}
        for name in type(self).model_fields:
            out[env_name(name)] = _render(name, getattr(self, name))
        return out


def env_name(field: str) -> str:
    """Environment variable that feeds a settings field."""
    alias = Settings.model_fields[field].validation_alias
    return alias if isinstance(alias, str) else f"FAB_{field.upper()}"


def _mask_url(url: str) -> str:
    parts = urlsplit(url)
    netloc = parts.netloc
    if "@" in netloc:
        userinfo, host = netloc.rsplit("@", 1)
        user = userinfo.split(":", 1)[0]
        netloc = f"{user}:{MASK}@{host}" if ":" in userinfo else f"{user}@{host}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _render(field: str, value: Any) -> str:
    if value is None:
        return ""
    if field == "api_keys":
        return ",".join(f"{name}:{MASK}" for name in value)
    if field == "mongo_uri":
        return _mask_url(value.get_secret_value())
    if field == "webhook_url":
        parts = urlsplit(value.get_secret_value())
        return f"{parts.scheme}://{parts.netloc.rsplit('@', 1)[-1]}/{MASK}"
    if isinstance(value, SecretStr):
        return MASK
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return ",".join(value)
    if isinstance(value, StrEnum):
        return value.value
    return str(value)


def default_env_files() -> tuple[Path, ...]:
    if explicit := os.environ.get("FAB_ENV_FILE"):
        return (Path(explicit).expanduser(),)
    return (Path.home() / ".fab" / ".env", Path(".env"))


def load_settings(env_files: Sequence[Path | str] | None = None) -> Settings:
    """Load and validate settings; raise :class:`ConfigError` with env-var names on failure."""
    files = default_env_files() if env_files is None else tuple(env_files)
    try:
        return Settings(_env_file=files or None)
    except ValidationError as exc:
        raise ConfigError(_format_errors(exc)) from None


def _format_errors(exc: ValidationError) -> str:
    lines = ["Invalid configuration:"]
    for err in exc.errors(include_url=False, include_input=False):
        loc = err["loc"]
        field = str(loc[0]) if loc else ""
        msg = err["msg"].removeprefix("Value error, ")
        if field in Settings.model_fields:
            lines.append(f"  {env_name(field)}: {msg}")
        elif field:
            lines.append(f"  {field}: {msg}")
        else:
            lines.append(f"  {msg}")
    return "\n".join(lines)
