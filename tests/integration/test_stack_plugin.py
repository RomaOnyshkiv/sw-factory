"""SC-16 (T32): a stack shipped as its own package needs no engine change.

``tests/fixtures/fab_stack_go_dummy`` is built into a real wheel and installed into a separate
directory (never into the project's environment). With that directory on the path, fab's entry
point lookup finds the ``go`` profile: ``fab --stacks`` lists it, ``GET /stacks`` reports it,
detection picks it for a Go module and its checks are planned. Without it, fab knows no ``go``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import zipfile
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from langgraph.checkpoint.mongodb import MongoDBSaver
from pydantic import SecretStr

from fab.api.app import create_app
from fab.config import Settings
from fab.db.repos import Repos
from fab.domain.enums import CheckKind
from fab.engine.cancel import CancelBoard
from fab.engine.graph import Engine
from fab.engine.results import Done
from fab.engine.worker import Worker
from fab.notify.notifier import Notifier
from fab.runtime import Runtime
from fab.services.tasks import TaskService
from fab.stacks.base import doctor
from fab.stacks.registry import Registry
from tests.fixtures.stages import ScriptedStages
from tests.integration.test_api import Db
from tests.integration.test_api import checkpointer as checkpointer  # noqa: F401 - fixture

pytestmark = pytest.mark.integration
PLUGIN = Path(__file__).parents[1] / "fixtures" / "fab_stack_go_dummy"
BUILTIN = {
    "python", "java", "node", "rust",
    "esp32-micropython", "esp32-circuitpython", "esp32-idf", "esp32-platformio",
}  # fmt: skip
KEY = "k-" + "p" * 30


@pytest.fixture(scope="module")
def plugin_site(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The plug-in built (hatchling, via uv) and installed into its own directory."""
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is needed to build the plug-in wheel")
    root = tmp_path_factory.mktemp("plugin")
    dist, site = root / "dist", root / "site"
    subprocess.run(  # noqa: S603 - fixed argv
        [uv, "build", "--wheel", "--quiet", "--out-dir", str(dist), str(PLUGIN)], check=True
    )
    [wheel] = dist.glob("fab_stack_go_dummy-*.whl")
    names = zipfile.ZipFile(wheel).namelist()
    assert "fab_stack_go_dummy/toolchain/go.sh" in names  # the installer ships with the stack
    subprocess.run(  # noqa: S603 - fixed argv
        [uv, "pip", "install", "--quiet", "--no-deps", "--python", sys.executable,
         "--target", str(site), str(wheel)],
        check=True,
    )  # fmt: skip
    return site


def test_fab_stacks_lists_the_plugin_only_when_installed(plugin_site: Path, tmp_path: Path) -> None:
    def stacks(extra_path: str | None) -> set[str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("FAB_")}
        env.pop("PYTHONPATH", None)
        if extra_path:
            env["PYTHONPATH"] = extra_path
        env["FAB_MODE"] = "local"
        out = subprocess.run(  # noqa: S603 - fixed argv
            [sys.executable, "-m", "fab", "--stacks"],
            cwd=tmp_path,  # no .env here
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        return {line.split()[0] for line in out.splitlines() if line.strip()} & (BUILTIN | {"go"})

    assert stacks(None) == BUILTIN
    assert stacks(str(plugin_site)) == BUILTIN | {"go"}


def test_the_plugin_detects_plans_and_shows_its_installer(
    plugin_site: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(plugin_site))
    registry = Registry.from_entry_points()
    assert set(registry.ids) == BUILTIN | {"go"}

    module = tmp_path / "hello"
    module.mkdir()
    (module / "go.mod").write_text("module example.com/hello\n\ngo 1.27\n")
    (module / "main.go").write_text("package main\n\nfunc main() {}\n")
    assert registry.detect(module) == ["go"]

    go = registry.get("go")
    planned = [(c.name, c.kind) for c in go.checks(module)]
    assert planned == [
        ("go build", CheckKind.BUILD),
        ("go test", CheckKind.UNIT),
        ("go vet", CheckKind.STATIC),
        ("gofmt", CheckKind.STATIC),
    ]
    assert "gofmt" in go.prompt_context()
    assert doctor(go).stack == "go"
    installer = plugin_site / "fab_stack_go_dummy" / "toolchain" / "go.sh"
    assert installer.is_file() and "sha256sum -c" in installer.read_text()
    assert not (Path(__file__).parents[2] / "deploy" / "toolchains" / "go.sh").exists()


@pytest.fixture
async def api(
    plugin_site: Path,
    db: Db,
    checkpointer: MongoDBSaver,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.syspath_prepend(str(plugin_site))
    repos = Repos(db)
    stages = ScriptedStages(plan_results=[Done("plan ok")])
    cancels = CancelBoard()
    engine = Engine(repos, checkpointer, stages, max_fix_attempts=3, cancels=cancels)
    worker = Worker(repos, engine, cancels, worker_id="w", lease_s=5, heartbeat_s=0.05, poll_s=0.05)
    registry = Registry.from_entry_points()  # what the server does at start-up
    rt = Runtime(
        repos, registry, engine, worker, TaskService(repos, engine, registry=registry), Notifier()
    )
    settings = Settings(api_keys={"alice": SecretStr(KEY)}, workspace_root=tmp_path / "ws")
    transport = httpx.ASGITransport(app=create_app(rt, settings), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://fab.test") as client:
        yield client


async def test_get_stacks_reports_the_plugin(api: httpx.AsyncClient) -> None:
    r = await api.get("/api/v1/stacks", headers={"Authorization": f"Bearer {KEY}"})
    assert r.status_code == 200
    rows = {row["id"]: row for row in r.json()}
    assert set(rows) == BUILTIN | {"go"}
    has_go = shutil.which("go") is not None and shutil.which("gofmt") is not None
    assert rows["go"]["available"] is has_go
    assert set(rows["go"]["missing_tools"]) == (set() if has_go else {"go", "gofmt"})
