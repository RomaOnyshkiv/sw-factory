from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pytest
from pypdf import PdfWriter

from fab.domain.enums import SourceType
from fab.domain.models import Source
from fab.integrations import sources
from fab.integrations.sources import (
    JiraIssue,
    SourceError,
    SourceLoader,
    load_file,
    load_prompt,
    normalise,
    title_of,
)
from tests.fixtures.documents import write_docx, write_pdf

FIXTURES = Path(__file__).parents[1] / "fixtures" / "requirements"


# --- prompt --------------------------------------------------------------------------------------


def test_prompt_is_normalised_and_hashed() -> None:
    req = load_prompt("  Build a todo app\r\nwith tags   \n\n\n\n")
    assert req.markdown == "Build a todo app\nwith tags\n"
    assert req.title == "Build a todo app"
    assert req.source.type is SourceType.PROMPT
    assert req.source.content_hash == hashlib.sha256(req.markdown.encode()).hexdigest()
    assert req.content_hash == req.source.content_hash


def test_hash_ignores_whitespace_noise_but_not_content() -> None:
    assert load_prompt("a  \r\nb").content_hash == load_prompt("a\nb\n\n").content_hash
    assert load_prompt("a\nb").content_hash != load_prompt("a\nc").content_hash


@pytest.mark.parametrize("text", ["", "   ", "\n\n\ufeff\n"])
def test_empty_prompt_is_rejected(text: str) -> None:
    with pytest.raises((SourceError, ValueError)):
        load_prompt(text)


def test_oversized_requirements_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "MAX_MARKDOWN_CHARS", 10)
    with pytest.raises(SourceError, match="the limit is 10"):
        load_prompt("x" * 50)


# --- text files ----------------------------------------------------------------------------------


def test_markdown_file() -> None:
    req = load_file(FIXTURES / "todo_app.md")
    assert req.title == "Todo CLI"
    assert req.source == Source.file(str(FIXTURES / "todo_app.md")).model_copy(
        update={"content_hash": req.content_hash}
    )
    assert "\n\n\n" not in req.markdown
    assert "intentional.\n" in req.markdown
    assert req.markdown.startswith("# Todo CLI\n\nBuild a command-line todo app.")


def test_text_file_strips_bom_and_crlf() -> None:
    req = load_file(FIXTURES / "shortener.txt")
    assert req.markdown == "Ship a URL shortener\nwith a REST API\n"
    assert req.title == "Ship a URL shortener"


def test_suffix_is_case_insensitive(tmp_path: Path) -> None:
    target = tmp_path / "SPEC.MD"
    shutil.copy(FIXTURES / "todo_app.md", target)
    assert load_file(target).title == "Todo CLI"


def test_non_utf8_text_is_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "latin.txt"
    bad.write_bytes("caf\xe9".encode("latin-1"))
    with pytest.raises(SourceError, match="not valid UTF-8"):
        load_file(bad)


@pytest.mark.parametrize("name", ["notes.rtf", "README", "slides.pptx"])
def test_unsupported_type_names_supported_ones(tmp_path: Path, name: str) -> None:
    (tmp_path / name).write_text("x")
    with pytest.raises(SourceError, match=r"unsupported requirements file type .*supported: \.md"):
        load_file(tmp_path / name)


def test_missing_file_and_directory(tmp_path: Path) -> None:
    with pytest.raises(SourceError, match="not found"):
        load_file(tmp_path / "nope.md")
    (tmp_path / "dir.md").mkdir()
    with pytest.raises(SourceError, match="not found"):
        load_file(tmp_path / "dir.md")


def test_relative_path_is_rejected() -> None:
    with pytest.raises(ValueError, match="absolute"):
        load_file(Path("relative.md"))


def test_oversized_file_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "MAX_FILE_BYTES", 1024 * 1024)
    big = tmp_path / "big.txt"
    big.write_bytes(b"x" * (2 * 1024 * 1024))
    with pytest.raises(SourceError, match="is 2 MiB; the limit is 1 MiB"):
        load_file(big)


# --- pdf -----------------------------------------------------------------------------------------


def test_pdf_text_layer_is_extracted_page_by_page(tmp_path: Path) -> None:
    pdf = write_pdf(tmp_path / "req.pdf", [["Payment gateway", "Refunds (full)"], ["Page two"]])
    req = load_file(pdf)
    assert req.markdown == "Payment gateway\nRefunds (full)\n\nPage two\n"
    assert req.title == "Payment gateway"


def test_pdf_without_text_is_rejected(tmp_path: Path) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    path = tmp_path / "scan.pdf"
    writer.write(path)
    with pytest.raises(SourceError, match="no text layer"):
        load_file(path)


def test_password_protected_pdf_is_rejected(tmp_path: Path) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.encrypt(user_password="secret", owner_password="owner")  # noqa: S106 - test data
    path = tmp_path / "locked.pdf"
    writer.write(path)
    with pytest.raises(SourceError, match="password-protected"):
        load_file(path)


def test_corrupt_pdf_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"%PDF-1.4\nthis is not a pdf")
    with pytest.raises(SourceError, match="cannot read PDF broken.pdf"):
        load_file(path)


# --- docx ----------------------------------------------------------------------------------------


def test_docx_headings_lists_and_tables_become_markdown(tmp_path: Path) -> None:
    req = load_file(write_docx(tmp_path / "req.docx"))
    assert req.title == "Inventory Service"
    assert req.markdown == (
        "# Inventory Service\n\n"
        "Track stock levels for a small shop.\n\n"
        "## Requirements\n\n"
        "- REST API for items\n- Low-stock alerts\n\n"
        "### Steps\n\n"
        "1. Design the schema\n1. Write the API\n\n"
        "| Field | Type |\n|---|---|\n| sku | string |\n| qty \\| count | int |\n\n"
        "Done when all endpoints are tested.\n"
    )


def test_corrupt_docx_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "broken.docx"
    path.write_bytes(b"not a zip")
    with pytest.raises(SourceError, match="not a valid .docx"):
        load_file(path)


def test_empty_docx_is_rejected(tmp_path: Path) -> None:
    import docx

    path = tmp_path / "empty.docx"
    document = docx.Document()
    document.add_table(rows=1, cols=1)  # an empty table renders as nothing
    document.save(str(path))
    with pytest.raises(SourceError, match="empty"):
        load_file(path)


# --- helpers -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("markdown", "title"),
    [
        ("intro line\n\n## Real title\n", "Real title"),
        ("- first bullet\n", "first bullet"),
        ("1. numbered\n", "numbered"),
        ("plain\n", "plain"),
        ("", ""),
    ],
)
def test_title_of(markdown: str, title: str) -> None:
    assert title_of(markdown) == title


def test_long_title_is_cut_on_a_word() -> None:
    title = title_of("word " * 40)
    assert len(title) <= 80
    assert title.endswith("word…")


def test_normalise_nfc_and_nul() -> None:
    assert normalise("cafe\u0301\x00") == "caf\u00e9\n"


# --- loader dispatch / jira stub -----------------------------------------------------------------


class FakeJira:
    def __init__(self) -> None:
        self.keys: list[str] = []

    async def fetch_issue(self, key: str) -> JiraIssue:
        self.keys.append(key)
        return JiraIssue(key=key, title="Add login", markdown="As a user I can log in.")


async def test_loader_dispatches_prompt_and_file() -> None:
    loader = SourceLoader()
    assert (await loader.load(Source.prompt("Do X"))).markdown == "Do X\n"
    req = await loader.load(Source.file(str(FIXTURES / "todo_app.md")))
    assert req.title == "Todo CLI"


async def test_loader_uses_injected_jira_client() -> None:
    jira = FakeJira()
    req = await SourceLoader(jira).load(Source.jira("https://acme.atlassian.net/browse/ABC-12"))
    assert jira.keys == ["ABC-12"]
    assert req.title == "ABC-12 Add login"
    assert req.markdown == "# ABC-12: Add login\n\nAs a user I can log in.\n"
    assert req.source.jira_key == "ABC-12"
    assert req.source.content_hash == req.content_hash


async def test_jira_without_client_explains_configuration() -> None:
    with pytest.raises(SourceError, match="JIRA_BASE_URL, JIRA_EMAIL and JIRA_API_TOKEN"):
        await SourceLoader().load(Source.jira("ABC-1"))
