"""Bounded extraction for Deck Update attachments."""
from __future__ import annotations

import io
import posixpath
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from lxml import etree

from app.services.document_extract import DocumentError, MAX_BYTES, MAX_TEXT, extract_document

UPDATE_ATTACHMENT_BYTES = 50 * 1024 * 1024

SHEET = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def _xml(archive: ZipFile, name: str):
    info = archive.getinfo(name)
    if info.file_size > MAX_BYTES:
        raise DocumentError("The Excel worksheet is too large. Upload a smaller workbook.")
    tree = etree.fromstring(archive.read(info), etree.XMLParser(
        resolve_entities=False, load_dtd=False, no_network=True,
    ))
    if tree.getroottree().docinfo.doctype:
        raise DocumentError("Invalid Excel XML.")
    return tree


def _extract_workbook(data: bytes) -> str:
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > 1500 or sum(item.file_size for item in entries) > 40 * 1024 * 1024:
                raise DocumentError("The Excel workbook is too large. Upload a smaller workbook.")
            names = {entry.filename for entry in entries}
            if len(names) != len(entries):
                raise DocumentError("Invalid Excel workbook.")
            shared = []
            if "xl/sharedStrings.xml" in names:
                for item in _xml(archive, "xl/sharedStrings.xml"):
                    shared.append("".join(item.itertext()))
            links = {
                link.get("Id"): link.get("Target", "")
                for link in _xml(archive, "xl/_rels/workbook.xml.rels")
                if link.get("Type", "").endswith("/worksheet") and link.get("TargetMode") != "External"
            }
            lines = []
            length = 0
            sheets = _xml(archive, "xl/workbook.xml").findall(f".//{SHEET}sheet")
            for sheet in sheets:
                if sheet.get("state", "visible") != "visible":
                    continue
                target = links.get(sheet.get(REL + "id"))
                if not target:
                    continue
                part = posixpath.normpath(target.lstrip("/") if target.startswith("/") else "xl/" + target)
                if not part.startswith("xl/worksheets/"):
                    raise DocumentError("Invalid Excel worksheet path.")
                heading = "Sheet: " + sheet.get("name", "")
                lines.append(heading)
                length += len(heading) + 1
                for row in _xml(archive, part).iter(SHEET + "row"):
                    cells = []
                    for cell in row.findall(SHEET + "c"):
                        value = cell.findtext(SHEET + "v", default="")
                        if cell.get("t") == "s" and value:
                            value = shared[int(value)]
                        if cell.get("t") == "inlineStr":
                            value = "".join(cell.find(SHEET + "is").itertext())
                        if value:
                            cells.append(f"{cell.get('r', '')}: {value}")
                    if cells:
                        line = " | ".join(cells)
                        length += len(line) + 1
                        if length > MAX_TEXT:
                            raise DocumentError("The Excel workbook contains too much data. Use a smaller range.")
                        lines.append(line)
            if not any(" | " in line or not line.startswith("Sheet: ") for line in lines):
                raise DocumentError("The Excel workbook has no cached cell values to read.")
            return "\n".join(lines)
    except (BadZipFile, IndexError, KeyError, ValueError, RuntimeError, AttributeError, etree.XMLSyntaxError) as exc:
        if isinstance(exc, DocumentError):
            raise
        raise DocumentError("This Excel workbook could not be read.") from None


def attachment_text(filename: str, data: bytes) -> str:
    if not data or len(data) > UPDATE_ATTACHMENT_BYTES:
        raise DocumentError("Choose a non-empty attachment up to 50 MB.")
    suffix = Path(filename).suffix.lower()
    if suffix == ".xlsx":
        return _extract_workbook(data)
    if suffix == ".csv":
        filename = "attachment.txt"
    try:
        return extract_document(filename, data, compact_pdf_spacing=True, max_bytes=UPDATE_ATTACHMENT_BYTES)["text"]
    except DocumentError as exc:
        raise DocumentError(
            "The attachment could not be read. Use a readable PDF, DOCX, XLSX, UTF-8 CSV, TXT or Markdown."
        ) from exc
