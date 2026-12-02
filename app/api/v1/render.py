"""WO-PRERELEASE-01 WP-09: structured Office previews and real PDF export.

``POST /render/preview`` turns a DOCX, XLSX or PPTX into a structured preview (headings,
paragraphs, tables; sheet cells with formulas; slide titles, text and tables). It is a
*structured* view of the content, not a page-faithful layout rendering, and says so in
``fidelity``.

``POST /render/pdf`` produces a real PDF (PyMuPDF Story, Korean-capable font) from Markdown,
plain text, source code or HTML, or from a DOCX/XLSX/PPTX through its structured content. The
result is reopened and its page count checked before it is returned; when no usable font is
installed the endpoint answers ``pdf_unavailable`` instead of a text dump with a .pdf name.

Uploaded content is never executed: HTML is rendered by the PDF engine without scripts, and
Markdown is converted with a small, escaping converter.
"""

from __future__ import annotations

import glob
import html
import io
import os
import re
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response

from app.core.auth import CallerContext, get_current_caller

router = APIRouter(prefix="/render", tags=["Render"])

MAX_INPUT_BYTES = 20 * 1024 * 1024
MAX_TEXT_CHARS = 2_000_000
PREVIEW_MAX_ROWS = 200
PREVIEW_MAX_COLS = 40
PREVIEW_MAX_BLOCKS = 2000
#: WO-R33 WP-08.2: preview limits shape the *preview* only.  An export renders the whole document;
#: above this many cells/blocks it fails explicitly (or the caller picks a sheet / row range).
EXPORT_MAX_CELLS = int(os.environ.get("AGTOOLS_EXPORT_MAX_CELLS", "250000"))

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
_KINDS = {".docx": "docx", ".xlsx": "xlsx", ".pptx": "pptx"}

FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
    "/usr/share/fonts/truetype/nanum/NanumBarunGothic.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/Supplemental/AppleGothic.ttf",
    "C:/Windows/Fonts/malgun.ttf",
)


def _fail(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def _kind(name: str, mime: Optional[str]) -> Optional[str]:
    lower = (name or "").lower()
    for ext, kind in _KINDS.items():
        if lower.endswith(ext):
            return kind
    return {DOCX: "docx", XLSX: "xlsx", PPTX: "pptx"}.get((mime or "").split(";")[0].strip())


async def _read_upload(upload: UploadFile) -> bytes:
    data = await upload.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        raise _fail(413, "input_too_large", "the file is larger than 20 MiB")
    if not data:
        raise _fail(422, "empty_input", "the file is empty")
    return data


# --------------------------------------------------------------------------- previews
def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def preview_docx(data: bytes, *, max_rows: Optional[int] = PREVIEW_MAX_ROWS, max_cols: Optional[int] = PREVIEW_MAX_COLS,
                 max_blocks: Optional[int] = PREVIEW_MAX_BLOCKS) -> Dict[str, Any]:
    import docx  # python-docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = docx.Document(io.BytesIO(data))
    blocks: List[Dict[str, Any]] = []
    body = document.element.body
    for child in body.iterchildren():
        if max_blocks is not None and len(blocks) >= max_blocks:
            blocks.append({"type": "truncated"})
            break
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            paragraph = Paragraph(child, document)
            text = paragraph.text
            style = (paragraph.style.name if paragraph.style is not None else "") or ""
            match = re.match(r"(?i)(heading|제목)\s*(\d)", style)
            if match:
                blocks.append({"type": "heading", "level": int(match.group(2)), "text": text})
            elif style.lower() == "title":
                blocks.append({"type": "heading", "level": 1, "text": text})
            elif "list" in style.lower():
                blocks.append({"type": "bullet", "text": text})
            elif text.strip():
                blocks.append({"type": "paragraph", "text": text})
        elif tag == "tbl":
            table = Table(child, document)
            rows = [[cell.text for cell in row.cells][:max_cols] for row in table.rows[:max_rows]]
            blocks.append({"type": "table", "rows": rows, "truncated": (max_rows is not None and len(table.rows) > max_rows)
                           or (max_cols is not None and any(len(row.cells) > max_cols for row in table.rows))})
    section = document.sections[0] if document.sections else None
    header = " ".join(p.text for p in section.header.paragraphs if p.text.strip()) if section else ""
    footer = " ".join(p.text for p in section.footer.paragraphs if p.text.strip()) if section else ""
    return {"kind": "docx", "blocks": blocks, "header": header, "footer": footer}


def preview_xlsx(data: bytes, *, max_rows: Optional[int] = PREVIEW_MAX_ROWS, max_cols: Optional[int] = PREVIEW_MAX_COLS,
                 max_blocks: Optional[int] = None, sheet_name: Optional[str] = None,
                 row_limit: Optional[int] = None) -> Dict[str, Any]:
    import openpyxl

    formulas = openpyxl.load_workbook(io.BytesIO(data), data_only=False, read_only=False)
    values = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=False)
    sheets = []
    selected = [sheet for sheet in formulas.worksheets if sheet_name in (None, "", sheet.title)]
    if sheet_name and not selected:
        raise _fail(422, "sheet_not_found", f"no sheet named {sheet_name}")
    for sheet in selected:
        cached = values[sheet.title]
        rows: List[List[Dict[str, Any]]] = []
        formula_count = 0
        limit_rows = row_limit if row_limit is not None else max_rows
        max_row = (sheet.max_row or 0) if limit_rows is None else min(sheet.max_row or 0, limit_rows)
        max_col = (sheet.max_column or 0) if max_cols is None else min(sheet.max_column or 0, max_cols)
        for r in range(1, max_row + 1):
            row = []
            for c in range(1, max_col + 1):
                raw = sheet.cell(r, c).value
                cell: Dict[str, Any] = {"v": _cell_text(cached.cell(r, c).value)}
                if isinstance(raw, str) and raw.startswith("="):
                    cell["f"] = raw
                    formula_count += 1
                    if cell["v"] == "":
                        cell["v"] = raw  # never calculated: show the formula itself
                row.append(cell)
            rows.append(row)
        sheets.append({
            "name": sheet.title,
            "rows": rows,
            "max_row": sheet.max_row,
            "max_column": sheet.max_column,
            "truncated": (sheet.max_row or 0) > max_row or (sheet.max_column or 0) > max_col,
            "formulas": formula_count,
            "charts": len(getattr(sheet, "_charts", []) or []),
            "conditional_formats": len(list(sheet.conditional_formatting)),
        })
    return {"kind": "xlsx", "sheets": sheets}


def preview_pptx(data: bytes, *, max_rows: Optional[int] = PREVIEW_MAX_ROWS, max_cols: Optional[int] = PREVIEW_MAX_COLS,
                 max_blocks: Optional[int] = None) -> Dict[str, Any]:
    from pptx import Presentation

    deck = Presentation(io.BytesIO(data))
    slides = []
    for index, slide in enumerate(deck.slides, start=1):
        title = ""
        texts: List[str] = []
        tables: List[List[List[str]]] = []
        charts = 0
        for shape in slide.shapes:
            if shape.has_text_frame:
                text = shape.text_frame.text.strip()
                if not text:
                    continue
                if shape == getattr(slide.shapes, "title", None) or (not title and getattr(shape, "is_placeholder", False)
                                                                   and "title" in str(getattr(shape.placeholder_format, "type", "")).lower()):
                    title = title or text
                else:
                    texts.append(text)
            if getattr(shape, "has_table", False) and shape.has_table:
                tables.append([[cell.text for cell in row.cells][:max_cols] for row in list(shape.table.rows)[:max_rows]])
            if getattr(shape, "has_chart", False) and shape.has_chart:
                charts += 1
        notes = slide.notes_slide.notes_text_frame.text if slide.has_notes_slide and slide.notes_slide.notes_text_frame else ""
        slides.append({"index": index, "title": title, "texts": texts, "tables": tables, "charts": charts, "notes": notes})
    return {"kind": "pptx", "slides": slides,
            "slide_width": int(deck.slide_width or 0), "slide_height": int(deck.slide_height or 0)}


def build_preview(name: str, mime: Optional[str], data: bytes, *, full: bool = False, **options: Any) -> Dict[str, Any]:
    """``full=True`` (export) lifts every preview limit; options pick an explicit sheet / row range."""
    kind = _kind(name, mime)
    if kind is None:
        raise _fail(415, "unsupported_media_type", "preview supports DOCX, XLSX and PPTX")
    limits: Dict[str, Any] = {"max_rows": None, "max_cols": None, "max_blocks": None} if full else {}
    if kind == "xlsx":
        limits.update({key: value for key, value in options.items() if key in ("sheet_name", "row_limit")})
    try:
        result = {"docx": preview_docx, "xlsx": preview_xlsx, "pptx": preview_pptx}[kind](data, **limits)
    except HTTPException:
        raise
    except Exception as exc:  # corrupt archive, encrypted file
        raise _fail(422, "unreadable_document", f"{type(exc).__name__}: {str(exc)[:200]}") from exc
    result.update({"name": name, "fidelity": "structured",
                   "fidelity_note": "구조화 미리보기입니다. 글꼴·위치 등 실제 페이지 레이아웃과 다를 수 있습니다."})
    return result


@router.post("/preview")
async def render_preview(
    file: UploadFile = File(...),
    caller: CallerContext = Depends(get_current_caller),
) -> Dict[str, Any]:
    data = await _read_upload(file)
    return build_preview(file.filename or "", file.content_type, data)


# --------------------------------------------------------------------------- PDF
@lru_cache(maxsize=1)
def pdf_font() -> Optional[str]:
    configured = (os.environ.get("AGTOOLS_PDF_FONT") or "").strip()
    for path in ([configured] if configured else []) + list(FONT_CANDIDATES) + sorted(glob.glob("/usr/share/fonts/**/*Nanum*Gothic*.ttf", recursive=True)):
        if path and os.path.isfile(path):
            return path
    return None


_INLINE = [
    (re.compile(r"`([^`]+)`"), r"<code>\1</code>"),
    (re.compile(r"\*\*([^*]+)\*\*"), r"<b>\1</b>"),
    (re.compile(r"(?<![*\w])\*([^*\n]+)\*(?!\w)"), r"<i>\1</i>"),
]


def _inline(text: str) -> str:
    out = html.escape(text, quote=False)
    for pattern, repl in _INLINE:
        out = pattern.sub(repl, out)
    return out


def markdown_to_html(text: str) -> str:
    """A small, escaping Markdown subset: headings, lists, tables, code blocks, quotes, rules."""
    lines = text.replace("\r\n", "\n").split("\n")
    out: List[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("```"):
            block = []
            i += 1
            while i < len(lines) and not lines[i].startswith("```"):
                block.append(lines[i])
                i += 1
            out.append("<pre>" + html.escape("\n".join(block), quote=False) + "</pre>")
            i += 1
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", line)
        if heading:
            level = len(heading.group(1))
            out.append(f"<h{level}>{_inline(heading.group(2))}</h{level}>")
            i += 1
            continue
        if line.strip().startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|?\s*:?-{2,}", lines[i + 1]):
            rows = [line]
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(lines[i])
                i += 1
            cells = [[c.strip() for c in r.strip().strip("|").split("|")] for r in rows]
            head = "".join(f"<th>{_inline(c)}</th>" for c in cells[0])
            body = "".join("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>" for r in cells[1:])
            out.append(f"<table><tr>{head}</tr>{body}</table>")
            continue
        if re.match(r"^\s*([-*+]|\d+[.)])\s+", line):
            ordered = bool(re.match(r"^\s*\d+[.)]", line))
            items = []
            while i < len(lines) and re.match(r"^\s*([-*+]|\d+[.)])\s+", lines[i]):
                items.append("<li>" + _inline(re.sub(r"^\s*([-*+]|\d+[.)])\s+", "", lines[i])) + "</li>")
                i += 1
            tag = "ol" if ordered else "ul"
            out.append(f"<{tag}>{''.join(items)}</{tag}>")
            continue
        if line.startswith(">"):
            out.append("<blockquote>" + _inline(line.lstrip("> ")) + "</blockquote>")
            i += 1
            continue
        if re.match(r"^\s*(-{3,}|\*{3,})\s*$", line):
            out.append("<hr/>")
            i += 1
            continue
        if line.strip():
            para = [line]
            i += 1
            while i < len(lines) and lines[i].strip() and not re.match(r"^(#{1,6}\s|```|\s*[-*+]\s|\s*\d+[.)]\s|>|\|)", lines[i]):
                para.append(lines[i])
                i += 1
            out.append("<p>" + "<br/>".join(_inline(p) for p in para) + "</p>")
            continue
        i += 1
    return "\n".join(out)


def _strip_active_html(source: str) -> str:
    source = re.sub(r"(?is)<(script|style|iframe|object|embed|link|meta)[^>]*>.*?</\1>", "", source)
    source = re.sub(r"(?is)<(script|iframe|object|embed|link|meta)[^>]*/?>", "", source)
    source = re.sub(r"(?i)\son\w+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", "", source)
    source = re.sub(r"(?i)(src|href)\s*=\s*(\"|')\s*(javascript|https?|file):[^\"']*(\"|')", "", source)
    match = re.search(r"(?is)<body[^>]*>(.*)</body>", source)
    return match.group(1) if match else source


#: Columns per printed table band.  A page cannot show 50 columns; instead of letting the layout
#: engine clip them (WO-R33 WP-08.2), wide tables are printed as consecutive column bands.
EXPORT_BAND_COLUMNS = 8


def _column_label(index: int) -> str:
    label = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        label = chr(65 + rem) + label
    return label


def _table_html(rows: List[List[str]], *, letters: bool = False) -> str:
    esc = lambda value: html.escape(str(value), quote=False)  # noqa: E731
    width = max((len(row) for row in rows), default=0)
    if width <= EXPORT_BAND_COLUMNS:
        return "<table>" + "".join("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in row) + "</tr>" for row in rows) + "</table>"
    parts = []
    for start in range(0, width, EXPORT_BAND_COLUMNS):
        end = min(width, start + EXPORT_BAND_COLUMNS)
        label = (f"{_column_label(start)}–{_column_label(end - 1)}" if letters else f"{start + 1}–{end}")
        parts.append(f"<p class=\"band\">열 {label} / 전체 {width}열</p>")
        parts.append("<table>" + "".join(
            "<tr>" + "".join(f"<td>{esc(c)}</td>" for c in row[start:end]) + "</tr>" for row in rows) + "</table>")
    return "\n".join(parts)


def _preview_to_html(preview: Dict[str, Any]) -> str:
    esc = lambda value: html.escape(str(value), quote=False)  # noqa: E731
    parts: List[str] = []
    if preview["kind"] == "docx":
        for block in preview["blocks"]:
            if block["type"] == "heading":
                level = min(max(int(block.get("level", 1)), 1), 6)
                parts.append(f"<h{level}>{esc(block['text'])}</h{level}>")
            elif block["type"] == "paragraph":
                parts.append(f"<p>{esc(block['text'])}</p>")
            elif block["type"] == "bullet":
                parts.append(f"<ul><li>{esc(block['text'])}</li></ul>")
            elif block["type"] == "table":
                parts.append(_table_html(block["rows"]))
    elif preview["kind"] == "xlsx":
        for sheet in preview["sheets"]:
            parts.append(f"<h2>{esc(sheet['name'])}</h2>")
            parts.append(_table_html([[c["v"] for c in row] for row in sheet["rows"]], letters=True))
    elif preview["kind"] == "pptx":
        for slide in preview["slides"]:
            parts.append(f"<h2>{slide['index']}. {esc(slide['title'] or '(제목 없음)')}</h2>")
            parts.extend(f"<p>{esc(t)}</p>" for t in slide["texts"])
            for table in slide["tables"]:
                parts.append(_table_html(table))
            parts.append('<hr/>')
    return "\n".join(parts)


CSS = """
* { font-family: hdfont, sans-serif; }
body { font-size: 10.5pt; line-height: 1.55; color: #111111; }
h1 { font-size: 20pt; margin: 0 0 8pt; color: #514369; }
h2 { font-size: 15pt; margin: 14pt 0 6pt; color: #514369; }
h3 { font-size: 12.5pt; margin: 12pt 0 4pt; }
h4, h5, h6 { font-size: 11pt; margin: 10pt 0 4pt; }
p { margin: 0 0 6pt; }
pre, code { font-size: 9pt; background-color: #F5F5F5; }
pre { padding: 6pt; white-space: pre-wrap; }
table { border-collapse: collapse; margin: 6pt 0 10pt; }
th, td { border: 0.5pt solid #C4B5E9; padding: 3pt 5pt; font-size: 9.5pt; vertical-align: top; }
th { background-color: #F2EDF9; }
blockquote { color: #514369; margin-left: 10pt; }
hr { color: #C4B5E9; }
p.band { font-size: 8.5pt; color: #6B5E85; margin: 8pt 0 2pt; }
"""


def html_to_pdf(body_html: str, title: str) -> bytes:
    import pymupdf

    font = pdf_font()
    if font is None:
        raise _fail(503, "pdf_unavailable", "no font with Korean glyphs is installed for PDF export")
    archive = pymupdf.Archive(os.path.dirname(font))
    css = f"@font-face {{ font-family: hdfont; src: url({os.path.basename(font)}); }}" + CSS
    heading = f"<h1>{html.escape(title, quote=False)}</h1>" if title else ""
    story = pymupdf.Story(html=f"<html><body>{heading}{body_html}</body></html>", user_css=css, archive=archive)
    buffer = io.BytesIO()
    writer = pymupdf.DocumentWriter(buffer)
    mediabox = pymupdf.paper_rect("a4")
    where = mediabox + (48, 56, -48, -56)
    more = True
    pages = 0
    while more:
        device = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(device)
        writer.end_page()
        pages += 1
        if pages > 2000:
            break
    writer.close()
    # Embed only the glyphs used (a full CJK font is several MB per file), then verify: a real
    # PDF that opens and has pages.
    check = pymupdf.open(stream=buffer.getvalue(), filetype="pdf")
    try:
        if check.page_count < 1:
            raise _fail(500, "pdf_render_failed", "the rendered PDF has no pages")
        try:
            check.subset_fonts()
        except Exception:  # noqa: BLE001 - an unsubsettable font still yields a valid PDF
            pass
        data = check.tobytes(garbage=3, deflate=True)
    finally:
        check.close()
    return data


def _content_html(fmt: str, content: str, language: str = "") -> str:
    if fmt == "markdown":
        return markdown_to_html(content)
    if fmt == "html":
        return _strip_active_html(content)
    if fmt in ("text", "code", "json"):
        return "<pre>" + html.escape(content, quote=False) + "</pre>"
    raise _fail(415, "unsupported_format", f"cannot export {fmt} to PDF")


def _safe_name(title: str) -> str:
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", title or "document").strip(" .") or "document"
    return stem[:120] + ".pdf"


def _pdf_response(data: bytes, title: str) -> Response:
    from urllib.parse import quote

    name = _safe_name(title)
    return Response(
        content=data,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"attachment; filename=\"document.pdf\"; filename*=UTF-8''{quote(name)}",
            "X-PDF-Pages": str(_page_count(data)),
        },
    )


def _page_count(data: bytes) -> int:
    import pymupdf

    with pymupdf.open(stream=data, filetype="pdf") as document:
        return document.page_count


@router.post("/pdf")
def render_pdf(
    payload: Dict[str, Any] = Body(...),
    caller: CallerContext = Depends(get_current_caller),
) -> Response:
    fmt = str(payload.get("format") or "").lower()
    content = payload.get("content")
    title = str(payload.get("title") or "")[:200]
    if not isinstance(content, str):
        raise _fail(422, "missing_content", "content is required")
    if len(content) > MAX_TEXT_CHARS:
        raise _fail(413, "input_too_large", "content is too long for PDF export")
    data = html_to_pdf(_content_html(fmt, content, str(payload.get("language") or "")), title)
    return _pdf_response(data, title)


@router.post("/layout")
async def render_layout(
    file: UploadFile = File(...),
    max_pages: int = Form(12),
    caller: CallerContext = Depends(get_current_caller),
) -> Dict[str, Any]:
    """WO-R33 WP-08.1: layout-faithful page images (LibreOffice / PDF), never a structured stand-in."""
    from starlette.concurrency import run_in_threadpool

    from app.verification.capture import capture

    data = await _read_upload(file)
    result = await run_in_threadpool(capture, data, file.filename or "document", max_pages=max_pages, max_px=1400)
    payload = result.as_dict()
    payload["fidelity_note"] = ("실제 페이지 레이아웃 렌더링입니다." if result.fidelity == "layout"
                                else (result.limitation or "레이아웃 렌더링을 사용할 수 없습니다."))
    return payload


def _export_size(preview: Dict[str, Any]) -> int:
    kind = preview["kind"]
    if kind == "docx":
        return sum(sum(len(row) for row in block["rows"]) if block["type"] == "table" else 1 for block in preview["blocks"])
    if kind == "xlsx":
        return sum(len(sheet["rows"]) * max((len(row) for row in sheet["rows"]), default=0) for sheet in preview["sheets"])
    return sum(len(slide["texts"]) + sum(len(row) for table in slide["tables"] for row in table) for slide in preview["slides"])


def _source_size(name: str, data: bytes) -> Dict[str, Any]:
    """What the export must contain (rows/columns/blocks of the source), for the completeness check."""
    kind = _kind(name, None)
    if kind == "xlsx":
        import openpyxl

        book = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
        return {sheet.title: {"rows": sheet.max_row or 0, "columns": sheet.max_column or 0} for sheet in book.worksheets}
    return {}


@router.post("/pdf/file")
async def render_pdf_file(
    file: UploadFile = File(...),
    title: str = Form(""),
    fidelity: str = Form("auto"),
    sheet: str = Form(""),
    row_limit: Optional[int] = Form(None),
    caller: CallerContext = Depends(get_current_caller),
) -> Response:
    """Export a file to PDF — the whole file, never the preview's first 200 rows / 40 columns.

    * ``fidelity=layout`` (or ``auto`` when LibreOffice is installed and no range is chosen):
      LibreOffice renders the real page layout (``X-PDF-Fidelity: layout``).
    * otherwise the full structured content is laid out (``X-PDF-Fidelity: structured``).
    * a document above ``EXPORT_MAX_CELLS`` fails with ``export_too_large`` unless the caller picks a
      ``sheet`` and/or ``row_limit`` — the chosen range is stated in ``X-PDF-Range``.
    """
    data = await _read_upload(file)
    name = file.filename or "document"
    stem = title or name.rsplit(".", 1)[0]
    if name.lower().endswith(".pdf"):
        return _pdf_response(data, stem)
    mode = (fidelity or "auto").strip().lower()
    if mode not in ("auto", "layout", "structured"):
        raise _fail(422, "invalid_fidelity", "fidelity must be auto, layout or structured")
    ranged = bool(sheet) or row_limit is not None
    if mode in ("auto", "layout") and not ranged:
        from app.verification import renderers

        if renderers.soffice_info().available:
            from starlette.concurrency import run_in_threadpool

            try:
                pdf = await run_in_threadpool(renderers.office_to_pdf, data, "." + name.rsplit(".", 1)[-1].lower())
            except renderers.RenderError as exc:
                if mode == "layout":
                    raise _fail(502, exc.code, str(exc)) from exc
            else:
                response = _pdf_response(pdf, stem)
                response.headers["X-PDF-Fidelity"] = "layout"
                response.headers["X-PDF-Content"] = "complete"
                return response
        elif mode == "layout":
            raise _fail(409, "layout_renderer_unavailable", "LibreOffice is not installed on this server")
    if row_limit is not None and row_limit < 1:
        raise _fail(422, "invalid_row_limit", "row_limit must be positive")
    preview = build_preview(name, file.content_type, data, full=True, sheet_name=sheet or None, row_limit=row_limit)
    size = _export_size(preview)
    if size > EXPORT_MAX_CELLS:
        raise _fail(413, "export_too_large",
                    f"{size} cells exceed the export limit of {EXPORT_MAX_CELLS}; choose a sheet or row range")
    pdf = html_to_pdf(_preview_to_html(preview), stem)
    response = _pdf_response(pdf, stem)
    response.headers["X-PDF-Fidelity"] = "structured"
    if ranged:
        source = _source_size(name, data)
        chosen = [s for s in preview.get("sheets", [])]
        detail = ", ".join(f"{item['name']}: rows 1-{len(item['rows'])} of {source.get(item['name'], {}).get('rows', '?')}"
                           for item in chosen) or "range"
        response.headers["X-PDF-Content"] = "range"
        response.headers["X-PDF-Range"] = quote_header(detail)
    else:
        response.headers["X-PDF-Content"] = "complete"
    return response


def quote_header(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe=" :,-=")


def capabilities() -> Dict[str, Any]:
    font = pdf_font()
    return {"preview": ["docx", "xlsx", "pptx"],
            "pdf": {"available": font is not None, "sources": ["markdown", "html", "text", "code", "json", "docx", "xlsx", "pptx"],
                    "office_fidelity": "layout" if _soffice_available() else "structured",
                    "export_max_cells": EXPORT_MAX_CELLS},
            "layout_preview": {"available": _soffice_available(), "formats": ["docx", "xlsx", "pptx", "pdf"]}}


def _soffice_available() -> bool:
    from app.verification.renderers import soffice_info

    return soffice_info().available


@router.get("/capabilities")
def render_capabilities(caller: CallerContext = Depends(get_current_caller)) -> Dict[str, Any]:
    return capabilities()


__all__: Tuple[str, ...] = ("router", "build_preview", "markdown_to_html", "html_to_pdf", "capabilities")
