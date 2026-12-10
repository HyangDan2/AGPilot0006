"""XLSX and image parsers for the legacy upload pipeline (WO-INT-03 FIX-03).

Both feed the same ParseResult/DocumentStore/DocumentSearchService path as PDF/DOCX/PPTX, so a
spreadsheet or image session attachment becomes readable and searchable in its conversation.

* XLSX: values only (formulas are not executed), one section per sheet, row windows as chunks with
  the header row repeated so every chunk is self-describing.
* Images: the capability-driven vision engine (Gateway route, OCR fallback) produces the only text
  an image has. Without vision the document still completes but carries no text and records
  ``vision_unavailable`` - the image content is never invented.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import List

from app.models.document import ChunkItem, FigureInfo, SectionNode, SourceLocation
from app.parsers.base import BaseParser, ParseResult
from app.storage.store import DocumentStore

ROWS_PER_CHUNK = 40
MAX_CHUNK_CHARS = 4000
MAX_ROWS_PER_SHEET = 20000


def _tokens(text: str) -> int:
    return max(1, len(text) // 3)


def _cell(value) -> str:
    if value is None:
        return ""
    return str(value).replace("\t", " ").replace("\n", " ").strip()


class XLSXParser(BaseParser):
    def parse(self, document_id: str, file_path: Path, store: DocumentStore) -> ParseResult:
        from openpyxl import load_workbook

        workbook = load_workbook(str(file_path), read_only=True, data_only=True)
        # Formula text for cells without a cached value (a workbook never opened in Excel):
        # the index shows "=B2/C2" instead of an empty cell, so formula and value stay distinct.
        formulas = load_workbook(str(file_path), read_only=True, data_only=False)
        sections: List[SectionNode] = []
        chunks: List[ChunkItem] = []
        markdown: List[str] = []
        try:
            for sheet_index, sheet in enumerate(workbook.worksheets, start=1):
                section_id = f"sec_{sheet_index:04d}"
                rows = []
                formula_rows = formulas[sheet.title].iter_rows(values_only=True)
                for row_number, row in enumerate(sheet.iter_rows(values_only=True), start=1):
                    if row_number > MAX_ROWS_PER_SHEET:
                        break
                    raw = next(formula_rows, ())
                    cells = [
                        _cell(v) if v is not None or not (isinstance(f, str) and f.startswith("=")) else f
                        for v, f in zip(row, list(raw) + [None] * (len(row) - len(raw)))
                    ]
                    if any(cells):
                        rows.append((row_number, "\t".join(cells).rstrip("\t")))
                header = rows[0][1] if rows else ""
                sections.append(SectionNode(
                    section_id=section_id, title=sheet.title, level=1,
                    content=f"{len(rows)} non-empty rows",
                    source=SourceLocation(type="xlsx", page=sheet_index, sheet=sheet.title),
                ))
                markdown.append(f"## {sheet.title}\n")
                body = rows[1:] if len(rows) > 1 else rows
                for start in range(0, len(body), ROWS_PER_CHUNK):
                    window = body[start:start + ROWS_PER_CHUNK]
                    first, last = window[0][0], window[-1][0]
                    text = f"[{sheet.title}] rows {first}-{last}\n{header}\n" + "\n".join(line for _, line in window)
                    text = text[:MAX_CHUNK_CHARS]
                    chunks.append(ChunkItem(
                        chunk_id=f"chk_{len(chunks) + 1:04d}", document_id=document_id, parent_section_id=section_id,
                        content=text, token_count=_tokens(text),
                        source=SourceLocation(type="xlsx", page=sheet_index, sheet=sheet.title, row_start=first, row_end=last),
                    ))
                    markdown.append(text + "\n")
        finally:
            workbook.close()
            formulas.close()
        return ParseResult(
            document_id=document_id, doc_type="xlsx", page_count=len(sections), sections=sections,
            chunks=chunks, markdown="\n".join(markdown), metadata={"sheets": [s.title for s in sections]},
        )


def vision_engine():
    """The capability-driven engine (Gateway vision route, OCR fallback). Patched in tests."""
    from app.knowledge.vision import VisionEngine

    return VisionEngine.from_settings()


class ImageParser(BaseParser):
    def __init__(self, doc_type: str, mime_type: str) -> None:
        self.doc_type, self.mime_type = doc_type, mime_type

    def parse(self, document_id: str, file_path: Path, store: DocumentStore) -> ParseResult:
        data = file_path.read_bytes()
        result = vision_engine().analyze(
            data, self.mime_type, "이미지의 텍스트를 그대로 옮기고, 그림·표·도형의 내용을 사실대로 설명하세요."
        )
        source = SourceLocation(type="image", page=1)
        figure = FigureInfo(
            figure_id="fig_0001", document_id=document_id, page_or_slide=1, asset_id=file_path.name,
            visual_description=result.text if result.available and result.text else None,
            analysis_status="completed" if result.available and result.text else "failed",
            source_type="embedded_image",
        )
        chunks: List[ChunkItem] = []
        if result.available and result.text:
            chunks.append(ChunkItem(
                chunk_id="chk_0001", document_id=document_id, parent_section_id="sec_0001",
                content=result.text, figure_ids=["fig_0001"], source=source, token_count=_tokens(result.text),
            ))
        section = SectionNode(section_id="sec_0001", title=file_path.name, level=1,
                              content=result.text or "", figure_ids=["fig_0001"], source=source)
        return ParseResult(
            document_id=document_id, doc_type=self.doc_type, page_count=1, sections=[section], figures=[figure],
            chunks=chunks, markdown=result.text or "",
            metadata={"vision": {"available": result.available, "engine": result.engine, "model": result.model,
                                 "error": None if result.text else (result.error or "vision_unavailable")}},
        )


class TextParser(BaseParser):
    """WO-B01-S02 FIX-03 (T1): text-family attachments through the existing dk/v1 ``text_engine``.

    The engine decodes (strict FIX-03 order, ``decode_attachment_text``) and gives the structure:
    logical CSV rows (``csv.reader``, quoted newlines respected) and Markdown headings. This class
    only lays that structure out as the legacy ParseResult. Locators are the engine's: logical rows
    for CSV (header = row 1), physical line ranges for every other text file.
    """

    def __init__(self, doc_type: str) -> None:
        self.doc_type = doc_type

    def parse(self, document_id: str, file_path: Path, store: DocumentStore) -> ParseResult:
        from app.knowledge.contracts import DocumentRef, ReadMode, ReadRequest
        from app.knowledge.engines import text_engine

        text, encoding = text_engine.decode_attachment_text(file_path.read_bytes())
        name = file_path.name
        utf8 = text.encode("utf-8")
        if self.doc_type == "csv":
            ref = DocumentRef(document_id=document_id, name=name, mime_type="text/csv")
            response = text_engine.read_text(utf8, ref, ReadRequest(document_id=document_id, max_rows=MAX_ROWS_PER_SHEET))
            rows = response.nodes[0].table.rows if response.nodes and response.nodes[0].table else []
            sections, chunks = self._csv(document_id, name, rows)
            truncated = len(rows) >= MAX_ROWS_PER_SHEET
        else:
            headings = []
            if PurePosixPath(name).suffix.lower() in (".md", ".markdown"):
                ref = DocumentRef(document_id=document_id, name=name, mime_type="text/markdown")
                outline = text_engine.read_text(utf8, ref, ReadRequest(document_id=document_id, mode=ReadMode.OUTLINE))
                headings = [(int(node.node_id[1:]), node.text or "", node.level or 1) for node in outline.nodes]
            sections, chunks = self._lines(document_id, name, text.splitlines(), headings)
            truncated = False
        return ParseResult(
            document_id=document_id, doc_type=self.doc_type, page_count=1, sections=sections, chunks=chunks,
            markdown=text, metadata={"text": {"encoding": encoding, "engine": "text_engine", "rows_truncated": truncated}},
        )

    @staticmethod
    def _lines(document_id, name, lines, headings):
        starts = [(1, name, 1)] if not headings or headings[0][0] != 1 else []
        starts += headings
        sections, chunks = [], []
        for index, (start, title, level) in enumerate(starts):
            end = (starts[index + 1][0] - 1) if index + 1 < len(starts) else len(lines)
            end = max(start, end)
            section_id = f"sec_{index + 1:04d}"
            body = "\n".join(lines[start - 1:end])
            sections.append(SectionNode(section_id=section_id, title=title or name, level=level, content=body,
                                        source=SourceLocation(type="text", line_start=start, line_end=end)))
            window, first = [], start
            for number in range(start, end + 1):
                line = lines[number - 1] if number - 1 < len(lines) else ""
                if window and sum(len(x) + 1 for x in window) + len(line) > MAX_CHUNK_CHARS:
                    chunks.append(_text_chunk(document_id, len(chunks) + 1, section_id, window, first, number - 1))
                    window, first = [], number
                window.append(line)
            if any(x.strip() for x in window):
                chunks.append(_text_chunk(document_id, len(chunks) + 1, section_id, window, first, end))
        return sections, chunks

    @staticmethod
    def _csv(document_id, name, rows):
        header = rows[0] if rows else []
        source = SourceLocation(type="csv", row_start=1, row_end=max(1, len(rows)))
        section = SectionNode(section_id="sec_0001", title=name, level=1, content=", ".join(header),
                              table_count=1, source=source)
        chunks = []
        for start in range(1, len(rows), ROWS_PER_CHUNK):
            block = rows[start:start + ROWS_PER_CHUNK]
            body = _csv_text([header, *block])[:MAX_CHUNK_CHARS]
            chunks.append(ChunkItem(
                chunk_id=f"chk_{len(chunks) + 1:04d}", document_id=document_id, parent_section_id="sec_0001",
                content=body, source=SourceLocation(type="csv", row_start=start + 1, row_end=start + len(block)),
                token_count=_tokens(body),
            ))
        if not chunks and header:
            body = _csv_text([header])
            chunks.append(ChunkItem(chunk_id="chk_0001", document_id=document_id, parent_section_id="sec_0001",
                                    content=body, source=SourceLocation(type="csv", row_start=1, row_end=1),
                                    token_count=_tokens(body)))
        return [section], chunks


def _csv_text(rows) -> str:
    """Rows written back as CSV, so a cell with a comma or newline stays one cell."""
    import csv
    import io

    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\n").writerows(rows)
    return buffer.getvalue().rstrip("\n")


def _text_chunk(document_id, number, section_id, window, first, last):
    body = "\n".join(window)
    return ChunkItem(chunk_id=f"chk_{number:04d}", document_id=document_id, parent_section_id=section_id, content=body,
                     source=SourceLocation(type="text", line_start=first, line_end=last), token_count=_tokens(body))
