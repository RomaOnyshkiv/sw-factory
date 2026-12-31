"""Test guard: inventory per language, comparison, baseline refresh."""

from __future__ import annotations

from pathlib import Path

import pytest

from fab.engine import test_guard
from fab.engine.test_guard import FileTests, compare, snapshot


def write(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


@pytest.mark.parametrize(
    ("rel", "text", "expected"),
    [
        (
            "tests/test_a.py",
            "def test_a():\n    pass\n\nasync def test_b():\n    pass\n\n# def test_c():\n",
            FileTests(2, 0),
        ),
        (
            "tests/test_s.py",
            "@pytest.mark.skip\ndef test_a(): ...\n@pytest.mark.xfail\ndef test_b(): ...\n"
            "def test_c():\n    pytest.skip('x')\n",
            FileTests(3, 3),
        ),
        (
            "tests/u.py",
            "class T:\n    @unittest.skip('x')\n    def test_a(self): ...\n",
            FileTests(1, 1),
        ),
        (
            "src/app.test.ts",
            "it('a', () => {})\ntest('b', () => {})\nit.skip('c', () => {})\nxit('d')\n",
            FileTests(2, 2),
        ),
        ("web/__tests__/x.js", "describe.only('a', () => { test('b', f) })\n", FileTests(1, 1)),
        ("src/main/Foo.java", "@Test void a() {}\n@Disabled @Test void b() {}\n", FileTests(2, 1)),
        (
            "src/lib.rs",
            "#[test]\nfn a() {}\n#[tokio::test]\n#[ignore]\nasync fn b() {}\n",
            FileTests(2, 1),
        ),
        (
            "test/test_main.c",
            'void test_add(void) {}\nTEST_CASE("x", "[y]") { TEST_IGNORE(); }\n',
            FileTests(2, 1),
        ),
        ("tests/foo_test.cpp", "TEST(Foo, Bar) {}\nTEST_F(Fx, DISABLED_Baz) {}\n", FileTests(2, 1)),
        (
            "pkg/calc/calc_test.go",
            'func TestMain(m *testing.M) {}\nfunc TestAdd(t *testing.T) {\n\tt.Skip("x")\n}\n'
            "func FuzzAdd(f *testing.F) {}\n// func TestOld(t *testing.T) {}\n"
            "func helper(tb testing.TB) { tb.SkipNow() }\n",
            FileTests(2, 2),
        ),
    ],
)
def test_inventory_per_language(tmp_path: Path, rel: str, text: str, expected: FileTests) -> None:
    assert snapshot(write(tmp_path, {rel: text})) == {rel: expected}


def test_go_counts_only_test_files_and_skips_vendor(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "pkg/reader.go": "func TestLike() {}\nfunc f(r R) { r.Skip(4) }\n",
            "vendor/x/y/y_test.go": "func TestY(t *testing.T) {}\n",
        },
    )
    assert snapshot(tmp_path) == {}


def test_files_without_tests_and_ignored_dirs_are_not_listed(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "src/app.py": "def add(a, b):\n    return a + b\n",
            "src/regex.js": "if (/x/.test(s)) { it(s) }\n",  # JS outside test paths: ignored
            ".venv/lib/test_x.py": "def test_x(): ...\n",
            "node_modules/p/a.test.js": "it('x')\n",
            "notes.txt": "def test_x(): ...\n",
        },
    )
    assert snapshot(tmp_path) == {}


def test_huge_files_are_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_guard, "MAX_FILE_BYTES", 10)
    write(tmp_path, {"tests/test_a.py": "def test_a():\n    pass\n"})
    assert snapshot(tmp_path) == {}


def test_file_count_is_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_guard, "MAX_FILES", 2)
    write(tmp_path, {f"tests/test_{i}.py": "def test_x(): ...\n" for i in range(5)})
    assert len(snapshot(tmp_path)) == 2


def test_compare_reports_every_kind_of_loss() -> None:
    baseline = {
        "a.py": FileTests(2, 0),
        "b.py": FileTests(3, 0),
        "c.py": FileTests(1, 0),
        "d.py": FileTests(1, 0),
        "e.py": FileTests(0, 1),  # only skips: deleting it is fine
    }
    current = {
        "b.py": FileTests(1, 0),
        "c.py": FileTests(1, 2),
        "d.py": FileTests(4, 0),  # more tests: fine
        "new.py": FileTests(1, 1),
        "clean.py": FileTests(2, 0),
    }
    assert compare(baseline, current) == [
        "`a.py` was deleted (it had 2 tests)",
        "`b.py` lost 2 tests (3 -> 1)",
        "`c.py` gained 2 skip markers",
        "`new.py` is new and has 1 skip marker",
    ]
    assert compare(baseline, baseline) == []


def test_check_refreshes_the_baseline_only_when_clean(tmp_path: Path) -> None:
    assert test_guard.load_baseline(tmp_path) is None
    assert test_guard.check(tmp_path) == []  # no baseline yet: nothing to lose
    write(tmp_path, {"tests/test_a.py": "def test_a(): ...\ndef test_b(): ...\n"})
    assert test_guard.check(tmp_path) == []  # new tests join the baseline
    assert test_guard.load_baseline(tmp_path) == {"tests/test_a.py": FileTests(2, 0)}

    (tmp_path / "tests/test_a.py").write_text("def test_a(): ...\n")
    assert test_guard.check(tmp_path) == ["`tests/test_a.py` lost 1 test (2 -> 1)"]
    assert test_guard.check(tmp_path) != []  # still lost: the old baseline is kept

    (tmp_path / "tests/test_a.py").write_text("def test_a(): ...\ndef test_b(): ...\n")
    assert test_guard.check(tmp_path) == []


def test_ensure_baseline_keeps_an_existing_one(tmp_path: Path) -> None:
    write(tmp_path, {"tests/test_a.py": "def test_a(): ...\n"})
    test_guard.ensure_baseline(tmp_path)
    (tmp_path / "tests/test_a.py").unlink()
    test_guard.ensure_baseline(tmp_path)
    assert test_guard.load_baseline(tmp_path) == {"tests/test_a.py": FileTests(1, 0)}


def test_report_lists_problems() -> None:
    text = test_guard.report(["`a.py` was deleted (it had 1 test)"])
    assert text.startswith("### test guard: tests were removed or skipped")
    assert "- `a.py` was deleted" in text and "Tests may only be added." in text
