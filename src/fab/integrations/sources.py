"""Requirement sources (SPEC US-1): turn a prompt, a file or a Jira ticket into markdown.

Every loader returns :class:`Requirements`: normalised markdown, a short title and the sha256
``content_hash`` of the markdown (stored on the task's :class:`~fab.domain.models.Source`, so a
changed file or ticket is visible on re-runs). Files: ``.md``/``.markdown``/``.txt`` (UTF-8),
``.pdf`` (text layer via pypdf) and ``.docx`` (headings, lists and tables via python-docx).
Jira is fetched through an injected :class:`JiraIssueSource`; the real client comes in T20.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import unicodedata
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import docx
from docx.opc.exceptions import PackageNotFoundError
from docx.table import Table
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from fab.domain.enums import SourceType
from fab.domain.models import Source

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_MARKDOWN_CHARS = 200_000
"""Upper bound for what we hand to goose; longer requirements should be split or summarised."""
TITLE_MAX_CHARS = 80

TEXT_SUFFIXES = frozenset({".md", ".markdown", ".txt"})
SUPPORTED_SUFFIXES = (".md", ".markdown", ".txt", ".pdf", ".docx")


class SourceError(Exception):
    """The requirements cannot be loaded; the message is shown to the user as-is."""


@dataclass(frozen=True)
class Requirements:
    source: Source
    """The input source, with ``content_hash`` filled in."""
    title: str
    markdown: str

    @property
    def content_hash(self) -> str:
        return content_hash(self.markdown)


@dataclass(frozen=True)
class JiraIssue:
    key: str
    title: str
    markdown: str
    """Description, acceptance criteria and comments, already rendered as markdown."""


class JiraIssueSource(Protocol):
    async def fetch_issue(self, key: str) -> JiraIssue: ...


class SourceLoader:
    def __init__(self, jira: JiraIssueSource | None = None) -> None:
        self.jira = jira

    async def load(self, source: Source) -> Requirements:
        match source.type:
            case SourceType.PROMPT:
                return load_prompt(source.ref)
            case SourceType.FILE:
                return await asyncio.to_thread(load_file, Path(source.ref))
            case SourceType.JIRA:
                return await self._load_jira(source.ref)

    async def _load_jira(self, key: str) -> Requirements:
        if self.jira is None:
            raise SourceError(
                f"cannot load Jira ticket {key}: Jira is not configured "
                "(set JIRA_BASE_URL, JIRA_EMAIL and JIRA_API_TOKEN)"
            )
        issue = await self.jira.fetch_issue(key)
        body = f"# {issue.key}: {issue.title}\n\n{issue.markdown}"
        return _requirements(Source.jira(key), body, title=f"{issue.key} {issue.title}")


# --- loaders ------------------------------------------------------------------------------------


def load_prompt(text: str) -> Requirements:
    return _requirements(Source.prompt(text), text)


def load_file(path: Path) -> Requirements:
    source = Source.file(str(path))  # validates that the path is absolute
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise SourceError(
            f"unsupported requirements file type {suffix or '(none)'!r} for {path.name}; "
            f"supported: {', '.join(SUPPORTED_SUFFIXES)}"
        )
    if not path.is_file():
        raise SourceError(f"requirements file not found: {path}")
    size = path.stat().st_size
    if size > MAX_FILE_BYTES:
        raise SourceError(
            f"requirements file {path.name} is {size // (1024 * 1024)} MiB; "
            f"the limit is {MAX_FILE_BYTES // (1024 * 1024)} MiB"
        )
    if suffix in TEXT_SUFFIXES:
        text = _read_text(path)
    elif suffix == ".pdf":
        text = _read_pdf(path)
    else:
        text = _read_docx(path)
    return _requirements(source, text)


def _read_text(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SourceError(f"{path.name} is not valid UTF-8 text") from None


def _read_pdf(path: Path) -> str:
    try:
        reader = PdfReader(path)
        if reader.is_encrypted and not reader.decrypt(""):
            raise SourceError(f"{path.name} is password-protected; export an unprotected copy")
        pages = [page.extract_text() or "" for page in reader.pages]
    except PyPdfError as exc:
        raise SourceError(f"cannot read PDF {path.name}: {exc}") from exc
    text = "\n\n".join(page.strip() for page in pages if page.strip())
    if not text:
        raise SourceError(f"{path.name} has no text layer (scanned PDF?); provide a text version")
    return text


def _read_docx(path: Path) -> str:
    try:
        document = docx.Document(str(path))
    except (PackageNotFoundError, zipfile.BadZipFile, KeyError) as exc:
        raise SourceError(f"cannot read Word document {path.name}: not a valid .docx") from exc

    blocks: list[str] = []
    for item in document.iter_inner_content():
        if isinstance(item, Table):
            blocks.append(_docx_table(item))
            continue
        text = item.text.strip()
        if not text:
            continue
        style = item.style.name if item.style is not None else ""
        blocks.append(_docx_paragraph(text, style or ""))
    return _join_blocks(blocks)


_HEADING = re.compile(r"Heading (\d)")


def _docx_paragraph(text: str, style: str) -> str:
    if style == "Title":
        return f"# {text}"
    if heading := _HEADING.fullmatch(style):
        level = min(int(heading.group(1)) + 1, 6)  # Title is h1, so Heading 1 becomes h2
        return f"{'#' * level} {text}"
    if style.startswith("List Number"):
        return f"1. {text}"
    if style.startswith("List"):  # List Bullet, List Paragraph, ...
        return f"- {text}"
    return text


def _docx_table(table: Table) -> str:
    rows = [[_cell(cell.text) for cell in row.cells] for row in table.rows]
    rows = [row for row in rows if any(row)]
    if not rows:
        return ""
    width = max(len(row) for row in rows)
    rows = [row + [""] * (width - len(row)) for row in rows]
    header, *body = rows
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * width]
    lines += ["| " + " | ".join(row) + " |" for row in body]
    return "\n".join(lines)


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def _join_blocks(blocks: list[str]) -> str:
    """Blank line between blocks, except between consecutive items of the same list."""
    out: list[str] = []
    for block in blocks:
        if not block:
            continue
        if out and _is_list_item(block) and _is_list_item(out[-1]):
            out[-1] += "\n" + block
        else:
            out.append(block)
    return "\n\n".join(out)


def _is_list_item(block: str) -> bool:
    last = block.splitlines()[-1]
    return last.startswith(("- ", "1. "))


# --- normalisation ------------------------------------------------------------------------------


def normalise(text: str) -> str:
    """Canonical markdown: NFC, ``\\n`` line ends, no trailing spaces, at most one blank line."""
    text = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\ufeff", "").replace("\x00", "")
    lines = [line.rstrip() for line in text.split("\n")]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
    return text.strip() + "\n" if text.strip() else ""


def content_hash(markdown: str) -> str:
    return hashlib.sha256(markdown.encode("utf-8")).hexdigest()


def title_of(markdown: str) -> str:
    """First heading, else the first non-empty line, without markdown markers, ≤ 80 chars."""
    lines = [line.strip() for line in markdown.splitlines() if line.strip()]
    heading = next((line for line in lines if line.startswith("#")), None)
    first = heading or (lines[0] if lines else "")
    first = re.sub(r"^(#+|[-*+]|\d+\.)\s*", "", first).strip()
    if len(first) <= TITLE_MAX_CHARS:
        return first
    return first[: TITLE_MAX_CHARS - 1].rsplit(" ", 1)[0].rstrip(" ,.;:") + "…"


def _requirements(source: Source, text: str, *, title: str | None = None) -> Requirements:
    markdown = normalise(text)
    if not markdown:
        raise SourceError("the requirements are empty")
    if len(markdown) > MAX_MARKDOWN_CHARS:
        raise SourceError(
            f"the requirements are {len(markdown):,} characters; the limit is "
            f"{MAX_MARKDOWN_CHARS:,}. Split the work or summarise it."
        )
    return Requirements(
        source=source.model_copy(update={"content_hash": content_hash(markdown)}),
        title=title or title_of(markdown),
        markdown=markdown,
    )
