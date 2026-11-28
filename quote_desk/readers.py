"""Turn each RFQ file into plain text, with no per-format column mapping.

The model gets the document as it is and decides what each part means, so a
new layout or column order needs no code change (the old RPA bot broke on that).

- .txt / .eml: the email exactly as received
- .pdf: page text from pdfplumber, followed by every table pdfplumber finds
- .xlsx / .xls: every row of every sheet, cell by cell, empty cells kept
- images: a stub for now (no OCR / vision yet)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import openpyxl
import pdfplumber

EMPTY_CELL = "<empty>"
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".tif", ".tiff", ".bmp", ".heic"}


@dataclass(frozen=True)
class RFQDocument:
    rfq_id: str
    source_file: str
    source_format: str          # email | pdf | excel | image
    text: str                   # what the model reads; empty for a stub
    is_stub: bool = False
    stub_reason: str | None = None


def read_rfq(path: str | Path) -> RFQDocument:
    path = Path(path)
    suffix = path.suffix.lower()
    rfq_id = path.stem
    if suffix in {".txt", ".eml"}:
        return RFQDocument(rfq_id, path.name, "email", _read_text(path))
    if suffix == ".pdf":
        return RFQDocument(rfq_id, path.name, "pdf", _read_pdf(path))
    if suffix in {".xlsx", ".xlsm", ".xls"}:
        return RFQDocument(rfq_id, path.name, "excel", _read_excel(path))
    if suffix in IMAGE_SUFFIXES:
        return RFQDocument(
            rfq_id, path.name, "image", "", is_stub=True,
            stub_reason="Photo/scan RFQ: image reading is not implemented yet, so a specialist must key it in.",
        )
    raise ValueError(f"Unsupported RFQ format: {path.name}")


def _read_text(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _read_pdf(path: Path) -> str:
    parts: list[str] = []
    with pdfplumber.open(path) as pdf:
        for page_no, page in enumerate(pdf.pages, 1):
            parts.append(f"=== PAGE {page_no} TEXT ===")
            parts.append(page.extract_text() or "")
            for table_no, table in enumerate(page.extract_tables(), 1):
                parts.append(f"=== PAGE {page_no} TABLE {table_no} (same content as the page text, shown as rows) ===")
                for row in table:
                    parts.append(" | ".join(_cell(c) for c in row))
    return "\n".join(parts).strip()


def _read_excel(path: Path) -> str:
    parts: list[str] = []
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        for ws in wb.worksheets:
            parts.append(f"=== SHEET {ws.title} ===")
            for row_no, row in enumerate(ws.iter_rows(values_only=True), 1):
                parts.append(f"Row {row_no}: " + " | ".join(_cell(c) for c in row))
    finally:
        wb.close()
    return "\n".join(parts).strip()


def _cell(value: object) -> str:
    if value is None:
        return EMPTY_CELL
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    text = str(value).replace("\n", " ").strip()
    return text if text else EMPTY_CELL
