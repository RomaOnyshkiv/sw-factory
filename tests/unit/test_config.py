from pathlib import Path

import pytest
from click.testing import CliRunner

from fab.cli.main import cli
from fab.config import ConfigError, Mode, Settings, load_settings


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate every test from the developer's real environment and .env files."""
    import os

    for key in list(os.environ):
        if key.startswith(("FAB_", "GITHUB_", "JIRA_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)


def write_env(path: Path, **values: str) -> Path:
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    return path


# --- defaults -------------------------------------------------------------------------------


def test_defaults_match_spec(tmp_path: Path) -> None:
    s = load_settings(env_files=())

    assert s.mode is Mode.LOCAL
    assert (s.api_host, s.api_port) == ("127.0.0.1", 8420)
    assert s.mongo_uri.get_secret_value() == "mongodb://localhost:27017/fab"
    assert s.workspace_root == tmp_path / "home" / ".fab" / "workspaces"
    assert (s.max_fix_attempts, s.max_concurrent_runs, s.stage_timeout_min) == (3, 1, 60)
    assert s.goose_provider is None and s.goose_model is None
    assert s.goose_bin == "goose"
    assert s.enabled_stacks == []
    assert s.esp32_target == "esp32"
    assert s.hil_enabled is False and s.hil_port is None
    assert s.webhook_url is None and s.desktop_notify is False
    assert s.github_token is None
    assert (s.jira_status_in_progress, s.jira_status_in_review) == ("In Progress", "In Review")


# --- sources & precedence -------------------------------------------------------------------


def test_reads_dotenv_file(tmp_path: Path) -> None:
    env = write_env(tmp_path / ".env", FAB_MAX_FIX_ATTEMPTS="5", FAB_GOOSE_MODEL="claude-x")

    s = load_settings(env_files=(env,))

    assert s.max_fix_attempts == 5
    assert s.goose_model == "claude-x"


def test_process_env_overrides_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = write_env(tmp_path / ".env", FAB_MAX_FIX_ATTEMPTS="5")
    monkeypatch.setenv("FAB_MAX_FIX_ATTEMPTS", "7")

    assert load_settings(env_files=(env,)).max_fix_attempts == 7


def test_later_env_file_overrides_earlier(tmp_path: Path) -> None:
    user = write_env(tmp_path / "user.env", FAB_API_PORT="9000", FAB_MAX_FIX_ATTEMPTS="4")
    project = write_env(tmp_path / "project.env", FAB_API_PORT="9100")

    s = load_settings(env_files=(user, project))

    assert (s.api_port, s.max_fix_attempts) == (9100, 4)


def test_default_env_files_are_user_then_cwd(tmp_path: Path) -> None:
    (tmp_path / "home" / ".fab").mkdir(parents=True)
    write_env(tmp_path / "home" / ".fab" / ".env", FAB_API_PORT="9000", FAB_MAX_FIX_ATTEMPTS="4")
    write_env(tmp_path / ".env", FAB_API_PORT="9100")

    s = load_settings()

    assert (s.api_port, s.max_fix_attempts) == (9100, 4)


def test_fab_env_file_variable_selects_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom = write_env(tmp_path / "custom.env", FAB_API_PORT="9200")
    write_env(tmp_path / ".env", FAB_API_PORT="9100")
    monkeypatch.setenv("FAB_ENV_FILE", str(custom))

    assert load_settings().api_port == 9200


def test_empty_values_fall_back_to_defaults(tmp_path: Path) -> None:
    env = write_env(tmp_path / ".env", FAB_GOOSE_MODEL="", FAB_GOOSE_PROVIDER="", FAB_API_PORT="")

    s = load_settings(env_files=(env,))

    assert s.goose_model is None and s.goose_provider is None
    assert s.api_port == 8420


# --- parsing --------------------------------------------------------------------------------


def test_api_keys_parsed_as_named_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAB_API_KEYS", "ci:k3y-one-xxxx, roma:k3y-two-yyyy")

    keys = load_settings(env_files=()).api_keys

    assert {n: k.get_secret_value() for n, k in keys.items()} == {
        "ci": "k3y-one-xxxx",
        "roma": "k3y-two-yyyy",
    }


@pytest.mark.parametrize("raw", ["nocolon", ":key", "name:", "a:k1,a:k2", ""])
def test_api_keys_malformed_rejected(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("FAB_API_KEYS", raw)
    if raw == "":  # empty is ignored -> default applies, which is valid
        assert "default" in load_settings(env_files=()).api_keys
        return

    with pytest.raises(ConfigError, match="FAB_API_KEYS"):
        load_settings(env_files=())


def test_enabled_stacks_comma_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAB_ENABLED_STACKS", "python, esp32-idf ,rust")

    assert load_settings(env_files=()).enabled_stacks == ["python", "esp32-idf", "rust"]


def test_enabled_stacks_invalid_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAB_ENABLED_STACKS", "python,Bad Stack!")

    with pytest.raises(ConfigError, match="FAB_ENABLED_STACKS"):
        load_settings(env_files=())


def test_workspace_root_expands_user(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FAB_WORKSPACE_ROOT", "~/ws")

    assert load_settings(env_files=()).workspace_root == tmp_path / "home" / "ws"


# --- validation -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("FAB_MAX_FIX_ATTEMPTS", "0"),
        ("FAB_MAX_CONCURRENT_RUNS", "0"),
        ("FAB_STAGE_TIMEOUT_MIN", "0"),
        ("FAB_API_PORT", "70000"),
        ("FAB_MODE", "cloud"),
        ("FAB_ESP32_TARGET", "stm32"),
        ("FAB_WEBHOOK_URL", "ftp://example.com/hook"),
        ("FAB_GOOSE_RUNNER_URL", "not a url"),
        ("FAB_DESKTOP_NOTIFY", "maybe"),
    ],
)
def test_invalid_value_names_the_variable(
    monkeypatch: pytest.MonkeyPatch, key: str, value: str
) -> None:
    monkeypatch.setenv(key, value)

    with pytest.raises(ConfigError, match=key):
        load_settings(env_files=())


def test_hil_enabled_requires_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAB_HIL_ENABLED", "true")

    with pytest.raises(ConfigError, match="FAB_HIL_PORT"):
        load_settings(env_files=())


def test_jira_settings_all_or_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JIRA_BASE_URL", "https://acme.atlassian.net")

    with pytest.raises(ConfigError, match="JIRA_API_TOKEN"):
        load_settings(env_files=())


def test_jira_configured_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JIRA_BASE_URL", "https://acme.atlassian.net")
    monkeypatch.setenv("JIRA_EMAIL", "me@example.com")
    monkeypatch.setenv("JIRA_API_TOKEN", "t0ken")

    assert load_settings(env_files=()).jira_configured is True


@pytest.mark.parametrize("mode", ["docker", "k8s"])
def test_placeholder_api_key_rejected_outside_local(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv("FAB_MODE", mode)

    with pytest.raises(ConfigError, match="FAB_API_KEYS"):
        load_settings(env_files=())


@pytest.mark.parametrize("token", [None, "short"])
def test_container_modes_need_a_runner_token(
    monkeypatch: pytest.MonkeyPatch, token: str | None
) -> None:
    monkeypatch.setenv("FAB_MODE", "docker")
    monkeypatch.setenv("FAB_API_KEYS", "ci:a-real-key-123")
    if token:
        monkeypatch.setenv("FAB_RUNNER_TOKEN", token)
    with pytest.raises(ConfigError, match="FAB_RUNNER_TOKEN"):
        load_settings(env_files=())
    monkeypatch.setenv("FAB_RUNNER_TOKEN", "r" * 16)
    assert load_settings(env_files=()).runner_token is not None


# --- display / masking ----------------------------------------------------------------------


def test_display_masks_every_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    secrets = {
        "FAB_API_KEYS": "ci:super-secret-key",
        "FAB_MONGO_URI": "mongodb://fab:hunter2@mongo:27017/fab",
        "FAB_WEBHOOK_URL": "https://hooks.example.com/T000/B000/s3cr3tpath",
        "GITHUB_TOKEN": "ghp_abcdef123456",
        "FAB_RUNNER_TOKEN": "runner-token-0123456789",
        "JIRA_BASE_URL": "https://acme.atlassian.net",
        "JIRA_EMAIL": "me@example.com",
        "JIRA_API_TOKEN": "jira-tok-987",
    }
    for k, v in secrets.items():
        monkeypatch.setenv(k, v)

    shown = load_settings(env_files=()).display()
    text = "\n".join(f"{k}={v}" for k, v in shown.items())

    for leaked in ("super-secret-key", "hunter2", "s3cr3tpath", "ghp_abcdef123456", "jira-tok-987"):
        assert leaked not in text
    assert shown["FAB_MONGO_URI"] == "mongodb://fab:****@mongo:27017/fab"
    assert shown["FAB_API_KEYS"] == "ci:****"
    assert shown["GITHUB_TOKEN"] == "****"
    assert shown["FAB_RUNNER_TOKEN"] == "****"
    assert shown["FAB_WEBHOOK_URL"] == "https://hooks.example.com/****"
    assert shown["JIRA_BASE_URL"] == "https://acme.atlassian.net"


def test_display_covers_every_documented_key() -> None:
    example = Path(__file__).resolve().parents[2] / ".env.example"
    documented = {
        line.split("=", 1)[0]
        for line in example.read_text().splitlines()
        if line and not line.startswith("#") and "=" in line
    }

    assert set(load_settings(env_files=()).display()) == documented


def test_settings_repr_does_not_leak(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_abcdef123456")

    assert "ghp_abcdef123456" not in repr(load_settings(env_files=()))


def test_settings_type_is_exported() -> None:
    assert isinstance(load_settings(env_files=()), Settings)


# --- CLI ------------------------------------------------------------------------------------


def test_cli_config_prints_masked(tmp_path: Path) -> None:
    write_env(tmp_path / ".env", GITHUB_TOKEN="ghp_abcdef123456", FAB_MAX_FIX_ATTEMPTS="4")

    result = CliRunner().invoke(cli, ["--config"])

    assert result.exit_code == 0, result.output
    assert "FAB_MAX_FIX_ATTEMPTS=4" in result.output
    assert "GITHUB_TOKEN=****" in result.output
    assert "ghp_abcdef123456" not in result.output


def test_cli_invalid_config_exits_with_config_error(tmp_path: Path) -> None:
    write_env(tmp_path / ".env", FAB_MAX_FIX_ATTEMPTS="0")

    result = CliRunner().invoke(cli, ["--config"])

    assert result.exit_code == 78
    assert "Invalid configuration" in result.output
    assert "FAB_MAX_FIX_ATTEMPTS" in result.output


def test_env_example_loads_to_defaults() -> None:
    example = Path(__file__).resolve().parents[2] / ".env.example"

    assert load_settings(env_files=(example,)).display() == load_settings(env_files=()).display()
