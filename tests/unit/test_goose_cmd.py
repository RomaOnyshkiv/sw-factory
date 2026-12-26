from pathlib import Path

from fab.domain.models import Stage
from fab.goose.executor import GooseRequest, LocalGooseExecutor, child_env

REQ = GooseRequest(stage=Stage.PLAN, prompt="hi", workspace=Path("/w"), session="t_1-plan")


def test_command_minimal() -> None:
    ex = LocalGooseExecutor(goose_bin="goose")

    assert ex.command(REQ, Path("/w/.fab/prompts/p.md")) == [
        "goose", "run", "--name", "t_1-plan", "-i", "/w/.fab/prompts/p.md",
    ]  # fmt: skip


def test_command_with_resume_provider_model_turns() -> None:
    ex = LocalGooseExecutor(
        goose_bin="/opt/goose", provider="anthropic", model="claude-x", max_turns=50
    )
    req = REQ.model_copy(update={"resume": True})

    assert ex.command(req, Path("/p.md")) == [
        "/opt/goose", "run", "--name", "t_1-plan", "-i", "/p.md", "--resume",
        "--provider", "anthropic", "--model", "claude-x", "--max-turns", "50",
    ]  # fmt: skip


def test_empty_provider_and_model_are_not_passed() -> None:
    ex = LocalGooseExecutor(goose_bin="goose", provider="", model=None)

    cmd = ex.command(REQ, Path("/p.md"))

    assert "--provider" not in cmd and "--model" not in cmd


def test_child_env_drops_fab_secrets_but_keeps_the_rest() -> None:
    env = child_env(
        {
            "PATH": "/bin",
            "HOME": "/h",
            "GOOSE_PROVIDER": "x",
            "ANTHROPIC_API_KEY": "kept-for-goose",
            "GITHUB_TOKEN": "drop",
            "GH_TOKEN": "drop",
            "JIRA_API_TOKEN": "drop",
            "FAB_API_KEYS": "drop",
            "FAB_MONGO_URI": "drop",
        }
    )

    assert env == {
        "PATH": "/bin", "HOME": "/h", "GOOSE_PROVIDER": "x", "ANTHROPIC_API_KEY": "kept-for-goose",
    }  # fmt: skip
