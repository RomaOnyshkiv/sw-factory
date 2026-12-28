"""ESP32 Python profiles: detection, supersession of `python`, `.fab/stack`, planned checks."""

from __future__ import annotations

from pathlib import Path

import pytest

from fab.domain.enums import CheckKind
from fab.engine.workspace import init_fab_dir
from fab.stacks.esp32_circuitpython import Esp32CircuitpythonProfile
from fab.stacks.esp32_micropython import Esp32MicropythonProfile
from fab.stacks.python import PythonProfile
from fab.stacks.registry import Registry, pinned_stack

MICROPYTHON = Esp32MicropythonProfile()
CIRCUITPYTHON = Esp32CircuitpythonProfile()
REGISTRY = Registry([PythonProfile(), MICROPYTHON, CIRCUITPYTHON])


def files(root: Path, **content: str) -> Path:
    for rel, text in content.items():
        path = root / rel.replace("__", "/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


@pytest.mark.parametrize(
    ("layout", "expected"),
    [
        ({"main_py": "import machine\n"}, ["esp32-micropython"]),
        ({"boot_py": "", "requirements_txt": "micropython-umqtt\n"}, ["esp32-micropython"]),
        ({"main_py": "print('hi')\n"}, []),  # a plain script is not firmware
        ({"main_py": "import machine\n", "pyproject_toml": ""}, ["esp32-micropython"]),
        ({"code_py": "", "lib__x_py": ""}, ["esp32-circuitpython"]),
        ({"code_py": "import board\n", "requirements_txt": ""}, ["esp32-circuitpython"]),
        ({"code_py": "print('hi')\n"}, []),
        ({"pyproject_toml": ""}, ["python"]),
    ],
)
def test_detection_and_supersession(
    tmp_path: Path, layout: dict[str, str], expected: list[str]
) -> None:
    named = {k.replace("_py", ".py").replace("_txt", ".txt").replace("_toml", ".toml"): v
             for k, v in layout.items()}  # fmt: skip
    files(tmp_path, **named)
    assert REGISTRY.detect(tmp_path) == expected


def test_fab_stack_pins_the_stack(tmp_path: Path) -> None:
    files(tmp_path, **{"pyproject.toml": "", "main.py": "import machine\n"})
    (tmp_path / ".fab").mkdir()
    (tmp_path / ".fab" / "stack").write_text("python\n")
    assert pinned_stack(tmp_path) == "python"
    assert REGISTRY.detect(tmp_path) == ["python"]
    (tmp_path / ".fab" / "stack").write_text("esp32-idf\n")  # not enabled: detection decides
    assert REGISTRY.detect(tmp_path) == ["esp32-micropython"]
    (tmp_path / ".fab" / "stack").write_text("\n")
    assert pinned_stack(tmp_path) is None


def test_the_stack_marker_is_not_gitignored(tmp_path: Path) -> None:
    ignore = (init_fab_dir(tmp_path) / ".gitignore").read_text()
    assert ignore.splitlines()[1:] == ["*", "!stack"]


def test_micropython_checks(tmp_path: Path) -> None:
    files(tmp_path, **{"main.py": "import machine\n", "tests/test_a.py": ""})
    specs = MICROPYTHON.checks(tmp_path)
    assert [(s.name, s.kind) for s in specs] == [
        ("mpy-cross", CheckKind.BUILD), ("pytest host", CheckKind.UNIT),
        ("ruff check", CheckKind.STATIC), ("mypy", CheckKind.STATIC),
    ]  # fmt: skip
    assert specs[0].command == ("fab-mpy-compile", "mpy-cross", ".")
    assert specs[1].ok_exit_codes == (0,)  # host tests are the only tests: required
    assert "pythonpath=. lib" in specs[1].command
    assert {"--ignore=tests/unix", "--ignore=tests/hil"} <= set(specs[1].command)
    assert specs[-1].command[-3:] == ("--config-file", "/opt/micropython/mypy.ini", ".")

    files(tmp_path, **{"tests/unix/test_b.py": ""})
    specs = MICROPYTHON.checks(tmp_path)
    assert [s.name for s in specs][:3] == ["mpy-cross", "pytest host", "micropython unix"]
    assert specs[1].ok_exit_codes == (0, 5)  # unix-port tests exist: host tests optional


def test_circuitpython_checks(tmp_path: Path) -> None:
    specs = CIRCUITPYTHON.checks(files(tmp_path, **{"code.py": "", "lib/x.py": ""}))
    assert [s.name for s in specs] == ["mpy-cross", "pytest host", "ruff check", "mypy"]
    assert specs[0].command[1] == "mpy-cross-circuitpython"
    assert "pythonpath=lib" in specs[1].command  # not ".": code.py would shadow stdlib `code`
    assert "circuitpython-stubs==11.0.1" in specs[-1].command


def test_registered_with_prompt_context() -> None:
    ids = Registry.from_entry_points().ids
    assert {"esp32-micropython", "esp32-circuitpython"} <= set(ids)
    assert "mpy-cross" in MICROPYTHON.prompt_context()
    assert "type: ignore[attr-defined]" in CIRCUITPYTHON.prompt_context()
