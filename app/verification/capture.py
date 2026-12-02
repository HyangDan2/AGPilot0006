"""WO-R33 WP-06: Render & Capture, deterministic checks and the vision judge.

``capture`` turns one artifact into page images *with their provenance*: render mode,
renderer and version, fidelity, page numbers, pixel size and hashes.  The fidelity is honest:

* ``layout``     — LibreOffice (Office), Chromium print (HTML), the PDF itself, the image itself
* ``export``     — AGTools' own content PDF (Markdown / Canvas text), i.e. what the user exports
* ``viewport``   — a browser screenshot of a web UI (one viewport, not the full page)
* ``none``       — no renderer: no images, ``limitation`` says why (never a structured stand-in)

``deterministic_checks`` inspects the file itself (python-docx / openpyxl / python-pptx /
PyMuPDF): integrity, size, overflow of shapes outside the slide, formula errors, text layer.
``judge`` asks the Gateway-selected vision model (``KNOWLEDGE_VISION_CAPABILITY_FILE``) for a
per-criterion verdict on each page; OCR is *not* a substitute here — no vision, no visual verdict.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Dict, List, Optional

from app.verification import renderers
from app.verification.renderers import RenderError

__all__ = ["capture", "deterministic_checks", "judge", "CaptureResult", "kind_of", "LIMITS"]

LIMITS = {"max_pages": 12, "max_px": 1600, "max_input_bytes": 20 * 1024 * 1024}
_OFFICE = {".docx": "docx", ".xlsx": "xlsx", ".pptx": "pptx"}
_IMAGES = {".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image", ".gif": "image"}
_TEXT = {".md": "markdown", ".markdown": "markdown", ".html": "html", ".htm": "html", ".txt": "text"}


def kind_of(name: str) -> Optional[str]:
    suffix = PurePosixPath(name or "").suffix.lower()
    if suffix == ".pdf":
        return "pdf"
    return _OFFICE.get(suffix) or _IMAGES.get(suffix) or _TEXT.get(suffix)


@dataclass
class CaptureResult:
    kind: str
    render_mode: str
    fidelity: str
    renderer: Dict[str, Any]
    source_sha256: str
    pages: List[renderers.RasterPage] = field(default_factory=list)
    page_count: int = 0
    truncated: bool = False
    limitation: str = ""
    duration_ms: int = 0

    def as_dict(self, *, include_images: bool = True) -> Dict[str, Any]:
        return {
            "kind": self.kind, "render_mode": self.render_mode, "fidelity": self.fidelity,
            "renderer": self.renderer, "source_sha256": self.source_sha256, "page_count": self.page_count,
            "captured_pages": len(self.pages), "truncated": self.truncated, "limitation": self.limitation,
            "duration_ms": self.duration_ms,
            "pages": [{"page": page.page, "width": page.width, "height": page.height, "sha256": page.sha256,
                       **({"png_base64": base64.b64encode(page.png).decode("ascii")} if include_images else {})}
                      for page in self.pages],
        }


def capture(data: bytes, name: str, *, max_pages: int = 12, max_px: int = 1600, url: Optional[str] = None) -> CaptureResult:
    started = time.perf_counter()
    max_pages = max(1, min(int(max_pages), LIMITS["max_pages"] * 4))
    max_px = max(320, min(int(max_px), 2400))
    digest = "sha256:" + hashlib.sha256(data or (url or "").encode("utf-8")).hexdigest()
    kind = "web_ui" if url else (kind_of(name) or "unknown")

    def done(result: CaptureResult) -> CaptureResult:
        result.duration_ms = int((time.perf_counter() - started) * 1000)
        return result

    def from_pdf(pdf: bytes, mode: str, fidelity: str, renderer: Dict[str, Any]) -> CaptureResult:
        pages, total = renderers.rasterize_pdf(pdf, max_pages=max_pages, max_px=max_px)
        return done(CaptureResult(kind, mode, fidelity, renderer, digest, pages, total, total > len(pages)))

    pymupdf_info = {"name": "pymupdf", "version": _pymupdf_version()}
    try:
        if kind == "pdf":
            return from_pdf(data, "layout", "layout", pymupdf_info)
        if kind in ("docx", "xlsx", "pptx"):
            info = renderers.soffice_info()
            if not info.available:
                return done(CaptureResult(kind, "unavailable", "none", info.as_dict(), digest,
                                          limitation="이 서버에 LibreOffice가 없어 Office 레이아웃을 렌더링할 수 없습니다."))
            pdf = renderers.office_to_pdf(data, PurePosixPath(name).suffix.lower())
            return from_pdf(pdf, "layout", "layout", info.as_dict())
        if kind == "html":
            info = renderers.chromium_info()
            if not info.available:
                return done(CaptureResult(kind, "unavailable", "none", info.as_dict(), digest,
                                          limitation="이 서버에 Chromium이 없어 HTML을 렌더링할 수 없습니다."))
            pdf = renderers.html_to_pdf_browser(data.decode("utf-8", errors="replace"))
            return from_pdf(pdf, "layout", "layout", info.as_dict())
        if kind in ("markdown", "text"):
            from app.api.v1.render import html_to_pdf, markdown_to_html

            from fastapi import HTTPException

            text = data.decode("utf-8", errors="replace")
            body = markdown_to_html(text) if kind == "markdown" else "<pre>" + _escape(text) + "</pre>"
            try:
                pdf = html_to_pdf(body, PurePosixPath(name).stem)
            except HTTPException as exc:  # e.g. no Korean-capable font: say so, do not fail the capture
                detail = exc.detail if isinstance(exc.detail, dict) else {"code": "render_failed"}
                return done(CaptureResult(kind, "unavailable", "none", {"name": "agtools-pdf-story", "error": detail.get("code")},
                                          digest, limitation=str(detail.get("message") or detail.get("code"))))
            return from_pdf(pdf, "export", "export", {"name": "agtools-pdf-story", "version": _pymupdf_version()})
        if kind == "image":
            page = renderers.image_page(data, max_px=max_px)
            return done(CaptureResult(kind, "passthrough", "layout", {"name": "pillow", "version": _pil_version()},
                                      digest, [page], 1))
        if kind == "web_ui":
            info = renderers.chromium_info()
            if not info.available:
                return done(CaptureResult(kind, "unavailable", "none", info.as_dict(), digest,
                                          limitation="이 서버에 Chromium이 없어 화면을 캡처할 수 없습니다."))
            png = renderers.url_screenshot(url or "", width=1280, height=900)
            page = renderers.image_page(png, max_px=max_px)
            return done(CaptureResult(kind, "viewport", "viewport", info.as_dict(), digest, [page], 1))
    except RenderError as exc:
        return done(CaptureResult(kind, "failed", "none", {"error": exc.code}, digest, limitation=str(exc)[:300]))
    return done(CaptureResult(kind, "unsupported", "none", {}, digest, limitation=f"unsupported artifact type: {name}"))


def _escape(text: str) -> str:
    import html

    return html.escape(text, quote=False)


def _pymupdf_version() -> str:
    try:
        import pymupdf

        return str(getattr(pymupdf, "VersionBind", "") or getattr(pymupdf, "__version__", ""))
    except Exception:  # noqa: BLE001
        return ""


def _pil_version() -> str:
    try:
        import PIL

        return str(PIL.__version__)
    except Exception:  # noqa: BLE001
        return ""


# --------------------------------------------------------------------------- deterministic checks
def _check(check_id: str, passed: Optional[bool], detail: str, **data: Any) -> Dict[str, Any]:
    status = "pass" if passed is True else ("fail" if passed is False else "not_applicable")
    return {"id": check_id, "status": status, "detail": detail, **({"data": data} if data else {})}


def deterministic_checks(data: bytes, name: str) -> List[Dict[str, Any]]:
    kind = kind_of(name)
    checks: List[Dict[str, Any]] = [_check("non_empty", bool(data), f"{len(data or b'')} bytes")]
    if not data:
        return checks
    try:
        if kind == "pptx":
            checks += _pptx_checks(data)
        elif kind == "docx":
            checks += _docx_checks(data)
        elif kind == "xlsx":
            checks += _xlsx_checks(data)
        elif kind == "pdf":
            checks += _pdf_checks(data)
        elif kind in ("markdown", "text", "html"):
            text = data.decode("utf-8", errors="replace")
            checks.append(_check("utf8_text", "�" not in text, "decodes as UTF-8"))
            if kind == "markdown":
                fences = text.count("```")
                checks.append(_check("code_fences_closed", fences % 2 == 0, f"{fences} fence markers"))
        elif kind == "image":
            page = renderers.image_page(data, max_px=64)
            checks.append(_check("image_decodes", page.width > 0, f"{page.width}x{page.height}"))
        else:
            checks.append(_check("supported_type", None, f"no structural checks for {name}"))
    except Exception as exc:  # noqa: BLE001 - an unreadable file is a failed integrity check
        checks.append(_check("opens", False, f"{type(exc).__name__}: {str(exc)[:200]}"))
        return checks
    checks.insert(1, _check("opens", True, f"{kind} parsed"))
    return checks


def _pptx_checks(data: bytes) -> List[Dict[str, Any]]:
    from pptx import Presentation
    from pptx.util import Emu

    deck = Presentation(io.BytesIO(data))
    width, height = int(deck.slide_width or 0), int(deck.slide_height or 0)
    outside, empty_titles, overfull = [], [], []
    for index, slide in enumerate(deck.slides, start=1):
        title = slide.shapes.title if hasattr(slide.shapes, "title") else None
        if title is not None and not (title.text_frame.text or "").strip():
            empty_titles.append(index)
        for shape in slide.shapes:
            left, top = int(shape.left or 0), int(shape.top or 0)
            right, bottom = left + int(shape.width or 0), top + int(shape.height or 0)
            tolerance = int(Emu(9525 * 2))  # 2px
            if left < -tolerance or top < -tolerance or right > width + tolerance or bottom > height + tolerance:
                outside.append({"slide": index, "shape": shape.name})
            if getattr(shape, "has_text_frame", False) and shape.has_text_frame and shape.height:
                lines = sum(max(1, len(p.text) // 60 + 1) for p in shape.text_frame.paragraphs if p.text.strip())
                capacity = max(1, int(int(shape.height) / Emu(228600)))  # ~18pt line height
                if lines > capacity * 1.6:
                    overfull.append({"slide": index, "shape": shape.name, "lines": lines, "capacity": capacity})
    return [
        _check("slides_present", len(deck.slides) > 0, f"{len(deck.slides)} slides", slides=len(deck.slides)),
        _check("shapes_within_slide", not outside, f"{len(outside)} shapes outside the slide", items=outside[:20]),
        _check("titles_filled", not empty_titles, f"empty titles on {empty_titles[:10]}", slides=empty_titles[:20]),
        _check("text_fits_estimate", not overfull, f"{len(overfull)} text boxes likely overflow", items=overfull[:20]),
    ]


def _docx_checks(data: bytes) -> List[Dict[str, Any]]:
    import docx

    document = docx.Document(io.BytesIO(data))
    paragraphs = [p for p in document.paragraphs if p.text.strip()]
    headings = [p.text for p in document.paragraphs if (p.style.name if p.style is not None else "").lower().startswith(("heading", "title"))]
    return [
        _check("has_text", bool(paragraphs) or bool(document.tables), f"{len(paragraphs)} paragraphs, {len(document.tables)} tables",
               paragraphs=len(paragraphs), tables=len(document.tables)),
        _check("has_headings", bool(headings) if paragraphs else None, f"{len(headings)} headings", headings=headings[:20]),
    ]


_FORMULA_ERRORS = re.compile(r"^#(REF!|DIV/0!|VALUE!|NAME\?|N/A|NUM!|NULL!)")


def _xlsx_checks(data: bytes) -> List[Dict[str, Any]]:
    import openpyxl

    book = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    errors, cells = [], 0
    for sheet in book.worksheets:
        for row in sheet.iter_rows(values_only=False):
            for cell in row:
                cells += 1
                if isinstance(cell.value, str) and _FORMULA_ERRORS.match(cell.value):
                    errors.append({"sheet": sheet.title, "cell": cell.coordinate, "value": cell.value})
                if cells > 500_000:
                    break
    return [
        _check("sheets_present", bool(book.worksheets), f"{len(book.worksheets)} sheets", sheets=[s.title for s in book.worksheets]),
        _check("no_formula_errors", not errors, f"{len(errors)} cells show a formula error", items=errors[:20]),
    ]


def _pdf_checks(data: bytes) -> List[Dict[str, Any]]:
    import pymupdf

    with pymupdf.open(stream=data, filetype="pdf") as document:
        pages = document.page_count
        text_pages = sum(1 for page in document if page.get_text("text").strip())
    return [
        _check("pages_present", pages > 0, f"{pages} pages", pages=pages),
        _check("text_layer", text_pages > 0 if pages else None, f"{text_pages}/{pages} pages have a text layer"),
    ]


# --------------------------------------------------------------------------- vision judge
JUDGE_PROMPT = (
    "첨부 이미지는 결과물의 {page}페이지(전체 {total}페이지)를 실제로 렌더링한 것입니다. "
    "아래 기준마다 이 페이지에서 보이는 것만으로 판정하세요. 추측하지 마세요.\n"
    "- pass: 기준을 만족하는 것이 이 페이지에 보임\n"
    "- fail: 기준을 어기는 것이 보임(잘림·겹침·넘침·빈 페이지·깨진 글자), 또는 요구한 내용이 있어야 하는데 없음{single}\n"
    "- not_applicable: 이 페이지와 관계없는 기준(다른 페이지에 있을 수 있음)\n"
    "- unclear: 판단할 수 없음\n\n"
    "답은 아래 형식의 줄만 쓰세요. 다른 말은 쓰지 마세요.\n"
    "<기준 id> | <pass|fail|not_applicable|unclear> | <보이는 근거 한 문장>\n"
    "ISSUE | <그 밖에 보이는 레이아웃 문제 한 문장> (없으면 생략)\n\n기준:\n{criteria}"
)
JUDGE_INSTRUCTIONS = "You are a strict visual QA reviewer. Answer only in the requested line format, in Korean."


def judge(pages: List[Dict[str, Any]], criteria: List[Dict[str, Any]], *, total_pages: int,
          analyzer: Any = None, capability: Any = None) -> Dict[str, Any]:
    """Per-page vision verdicts.  ``available=False`` when the Gateway reports no vision model."""
    from app.knowledge.vision import GatewayVisionAnalyzer, load_vision_capability

    capability = capability or load_vision_capability()
    if analyzer is None and capability.available:
        analyzer = GatewayVisionAnalyzer.from_settings()
    if not capability.available or analyzer is None:
        return {"available": False, "reason": (capability.reason or "vision_unavailable") if not capability.available
                else "analyzer_not_bound", "model": capability.model, "capability_source": capability.capability_source,
                "pages": []}
    listed = "\n".join(f"- {item['id']}: {item['description']}" for item in criteria)
    if hasattr(analyzer, "extra_body"):
        analyzer.extra_body = {"reasoning_effort": "off", "task_instructions": JUDGE_INSTRUCTIONS}
        analyzer.max_tokens = max(int(getattr(analyzer, "max_tokens", 0) or 0), 1500)
    results = []
    for page in pages:
        single = " (이 문서는 이 한 페이지뿐입니다)" if total_pages <= 1 else ""
        prompt = JUDGE_PROMPT.format(page=page["page"], total=total_pages, criteria=listed, single=single)
        started = time.perf_counter()
        try:
            raw = analyzer(base64.b64decode(page["png_base64"]), "image/png", prompt)
            parsed = _parse_judgement(raw)
            results.append({"page": page["page"], "sha256": page.get("sha256"), "ok": parsed is not None,
                            "verdicts": (parsed or {}).get("criteria", []), "issues": (parsed or {}).get("issues", []),
                            "raw_excerpt": None if parsed else str(raw)[:300],
                            "duration_ms": int((time.perf_counter() - started) * 1000)})
        except Exception as exc:  # noqa: BLE001 - one failed page is recorded, not hidden
            results.append({"page": page["page"], "sha256": page.get("sha256"), "ok": False,
                            "error": f"{type(exc).__name__}: {str(exc)[:200]}", "verdicts": [], "issues": []})
    return {"available": True, "model": capability.model, "engine": capability.engine,
            "capability_source": capability.capability_source, "pages": results}


_VERDICT_ALIASES = {"pass": "pass", "fail": "fail", "unclear": "unclear", "not_applicable": "not_applicable",
                    "n/a": "not_applicable", "na": "not_applicable", "not applicable": "not_applicable"}


def _parse_judgement(raw: str) -> Optional[Dict[str, Any]]:
    """Line format first (``id | verdict | evidence``), then lenient JSON; None when nothing parses."""
    text = re.sub(r"(?s)<think>.*?</think>", "", raw or "").strip()
    criteria: List[Dict[str, Any]] = []
    issues: List[str] = []
    for line in text.splitlines():
        parts = [part.strip().strip("`*-").strip() for part in line.split("|")]
        if len(parts) >= 2 and parts[0].upper() == "ISSUE":
            if parts[1] and parts[1] not in ("없음", "없다", "none", "None", "-"):
                issues.append(parts[1][:200])
            continue
        if len(parts) >= 2:
            verdict = _VERDICT_ALIASES.get(parts[1].lower())
            if verdict and parts[0]:
                criteria.append({"id": parts[0], "verdict": verdict, "evidence": (parts[2] if len(parts) > 2 else "")[:300]})
    if criteria:
        return {"criteria": criteria, "issues": issues[:10]}
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    blob = text[start:end + 1]
    try:
        data = json.loads(blob)
    except json.JSONDecodeError:
        # tolerate unquoted string values, e.g. "evidence": 제목이 보임"
        found = re.findall(r'"id"\s*:\s*"([^"]+)"\s*,\s*"verdict"\s*:\s*"([a-z_/ ]+)"\s*,\s*"evidence"\s*:\s*"?([^"\n}]*)', blob)
        if not found:
            return None
        data = {"criteria": [{"id": i, "verdict": v, "evidence": e} for i, v, e in found], "issues": []}
    if not isinstance(data, dict):
        return None
    items = data.get("criteria") or data.get("crit") or data.get("results") or []
    criteria = [{"id": str(item.get("id")), "verdict": _VERDICT_ALIASES.get(str(item.get("verdict")).lower()),
                 "evidence": str(item.get("evidence") or "")[:300]}
                for item in items if isinstance(item, dict) and item.get("id")]
    criteria = [item for item in criteria if item["verdict"]]
    if not criteria:
        return None
    return {"criteria": criteria, "issues": [str(item)[:200] for item in (data.get("issues") or []) if str(item).strip()][:10]}
