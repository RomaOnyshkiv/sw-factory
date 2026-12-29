from __future__ import annotations

from importlib.metadata import EntryPoint
from pathlib import Path

import pytest
from pydantic import ValidationError

from fab.domain.enums import CheckKind
from fab.stacks.base import CheckSpec, StackProfile, doctor, ordered
from fab.stacks.python import PythonProfile
from fab.stacks.registry import ENTRY_POINT_GROUP, Registry, StackError, stack_noise
from fab.stacks.rust import RustProfile


class DummyProfile:
    def __init__(self, stack: str = "dummy", marker: str = "dummy.txt") -> None:
        self.id = stack
        self.toolchain: tuple[str, ...] = ("dummy-cc", "dummy-ld")
        self.marker = marker

    def detect(self, workspace: Path) -> bool:
        return (workspace / self.marker).is_file()

    def checks(self, workspace: Path) -> list[CheckSpec]:
        return [CheckSpec(name="build", kind=CheckKind.BUILD, command=("dummy-cc",))]

    def prompt_context(self) -> str:
        return "dummy rules"


DUMMY = DummyProfile()


def ep(name: str, value: str) -> EntryPoint:
    return EntryPoint(name=name, value=value, group=ENTRY_POINT_GROUP)


# --- entry points -------------------------------------------------------------------------------


def test_installed_entry_points_include_python() -> None:
    registry = Registry.from_entry_points()
    assert "python" in registry.ids
    assert isinstance(registry.get("python"), PythonProfile)


def test_entry_point_may_be_a_class_or_an_instance() -> None:
    registry = Registry.from_entry_points(
        [
            ep("python", "fab.stacks.python:PythonProfile"),
            ep("dummy", "tests.unit.test_stacks_registry:DUMMY"),
        ]
    )
    assert registry.ids == ["dummy", "python"]
    assert registry.get("dummy") is DUMMY


def test_broken_entry_point_names_itself() -> None:
    with pytest.raises(StackError, match=r"cannot load stack profile 'ghost'.*no_such_module"):
        Registry.from_entry_points([ep("ghost", "no_such_module:Profile")])


def test_entry_point_that_is_not_a_profile_is_rejected() -> None:
    with pytest.raises(StackError, match="does not implement StackProfile"):
        Registry.from_entry_points([ep("dict", "builtins:dict")])


def test_entry_point_name_must_match_profile_id() -> None:
    with pytest.raises(StackError, match="has id 'python' but is registered as 'rust'"):
        Registry.from_entry_points([ep("rust", "fab.stacks.python:PythonProfile")])


def test_duplicate_ids_are_rejected() -> None:
    with pytest.raises(StackError, match="duplicate stack profile id 'dummy'"):
        Registry([DummyProfile(), DummyProfile()])


# --- FAB_ENABLED_STACKS ------------------------------------------------------------------------


def make_registry() -> Registry:
    return Registry([PythonProfile(), DummyProfile(), DummyProfile("other", "other.txt")])


def test_empty_enabled_list_means_all() -> None:
    assert make_registry().restrict([]).ids == ["dummy", "other", "python"]


def test_enabled_list_filters_profiles() -> None:
    registry = make_registry().restrict(["python", "other"])
    assert registry.ids == ["other", "python"]
    with pytest.raises(StackError, match=r"stack 'dummy' is not enabled; enabled: other, python"):
        registry.get("dummy")


def test_enabled_unknown_stack_is_a_config_error() -> None:
    with pytest.raises(StackError, match=r"FAB_ENABLED_STACKS names unknown stack\(s\) rust, go"):
        make_registry().restrict(["python", "rust", "go"])


def test_from_entry_points_applies_enabled() -> None:
    registry = Registry.from_entry_points(
        [ep("python", "fab.stacks.python:PythonProfile")], enabled=["python"]
    )
    assert registry.ids == ["python"]


def test_empty_registry_reports_none() -> None:
    with pytest.raises(StackError, match="enabled: none"):
        Registry([]).get("python")
    with pytest.raises(StackError, match="installed: none"):
        Registry([]).restrict(["python"])


def test_profiles_mapping_is_a_copy() -> None:
    registry = make_registry()
    profiles = dict(registry.profiles)
    profiles.clear()
    assert registry.ids == ["dummy", "other", "python"]


def test_detect_returns_every_matching_stack(tmp_path: Path) -> None:
    registry = make_registry()
    assert registry.detect(tmp_path) == []
    (tmp_path / "dummy.txt").write_text("")
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")
    assert registry.detect(tmp_path) == ["dummy", "python"]


# --- doctor / ordering / spec validation --------------------------------------------------------


def test_doctor_reports_missing_tools() -> None:
    report = doctor(DummyProfile(), which=lambda tool: "/bin/x" if tool == "dummy-cc" else None)
    assert report.stack == "dummy"
    assert report.present == ("dummy-cc",)
    assert report.missing == ("dummy-ld",)
    assert not report.ok


def test_doctor_ok_when_everything_is_present() -> None:
    assert doctor(DummyProfile(), which=lambda tool: f"/bin/{tool}").ok


def test_doctor_uses_real_path_lookup_by_default() -> None:
    report = doctor(PythonProfile())
    assert report.present + report.missing == ("uv",)


def test_profiles_satisfy_the_protocol() -> None:
    assert isinstance(PythonProfile(), StackProfile)
    assert isinstance(DUMMY, StackProfile)


def test_ordered_sorts_by_kind_and_keeps_order_within_a_kind() -> None:
    def spec(name: str, kind: CheckKind) -> CheckSpec:
        return CheckSpec(name=name, kind=kind, command=("x",))

    specs = [
        spec("lint", CheckKind.STATIC),
        spec("unit", CheckKind.UNIT),
        spec("compile", CheckKind.BUILD),
        spec("types", CheckKind.STATIC),
        spec("e2e", CheckKind.E2E),
    ]
    assert [s.name for s in ordered(specs)] == ["compile", "unit", "e2e", "lint", "types"]


@pytest.mark.parametrize(
    "fields",
    [
        {"command": ()},
        {"name": ""},
        {"ok_exit_codes": ()},
        {"timeout_s": 0},
        {"shell": True},
    ],
)
def test_check_spec_validation(fields: dict[str, object]) -> None:
    base: dict[str, object] = {"name": "x", "kind": CheckKind.UNIT, "command": ("x",)}
    with pytest.raises(ValidationError):
        CheckSpec.model_validate(base | fields)


def test_stack_noise_comes_from_the_profile() -> None:
    registry = Registry([RustProfile(), DummyProfile("plain")])
    assert stack_noise(registry, "rust") == ("target/**",)
    assert stack_noise(registry, "plain") == ()  # no noise attribute
    assert stack_noise(registry, None) == () and stack_noise(registry, "gone") == ()
