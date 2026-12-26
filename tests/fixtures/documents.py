"""Build PDF and DOCX requirement documents at test time (no binary fixtures in git)."""

from __future__ import annotations

from pathlib import Path

import docx


def write_pdf(path: Path, pages: list[list[str]]) -> Path:
    """A minimal valid PDF: one Helvetica text line per entry, one list per page."""
    objects: list[bytes] = []
    kids = []
    font_id = 3
    next_id = 4
    page_ids = []
    for lines in pages:
        content = (
            "BT /F1 12 Tf 72 720 Td 14 TL "
            + " ".join(f"({_escape(line)}) Tj T*" for line in lines)
            + " ET"
        )
        page_ids.append((next_id, next_id + 1, content.encode("latin-1")))
        kids.append(f"{next_id} 0 R")
        next_id += 2

    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode())
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for _page_id, content_id, stream in page_ids:
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {content_id} 0 R >>".encode()
        )
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    trailer = f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
    out += (trailer + f"startxref\n{xref}\n%%EOF\n").encode()
    path.write_bytes(bytes(out))
    return path


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def write_docx(path: Path) -> Path:
    document = docx.Document()
    document.add_paragraph("Inventory Service", style="Title")
    document.add_paragraph("Track stock levels for a small shop.")
    document.add_paragraph("Requirements", style="Heading 1")
    document.add_paragraph("REST API for items", style="List Bullet")
    document.add_paragraph("Low-stock alerts", style="List Bullet")
    document.add_paragraph("Steps", style="Heading 2")
    document.add_paragraph("Design the schema", style="List Number")
    document.add_paragraph("Write the API", style="List Number")
    document.add_paragraph("")
    table = document.add_table(rows=3, cols=2)
    for row, (field, kind) in zip(
        table.rows, [("Field", "Type"), ("sku", "string"), ("qty | count", "int")], strict=True
    ):
        row.cells[0].text, row.cells[1].text = field, kind
    document.add_paragraph("Done when all endpoints are tested.")
    document.save(str(path))
    return path
