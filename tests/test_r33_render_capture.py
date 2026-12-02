"""WO-R33 WP-06 / WP-08: render & capture, deterministic checks, vision judge, export integrity."""
from __future__ import annotations

import base64
import io

import pymupdf
import pytest
from fastapi.testclient import TestClient

from app.api.v1 import render as render_module
from app.api.v1.render import pdf_font
from app.knowledge.contracts import VisionCapability
from app.main import app
from app.verification import capture as capture_module
from app.verification import renderers
from app.verification.capture import capture, deterministic_checks, judge

client = TestClient(app)
H = {"Authorization": "Bearer test-only-agtools-service-token-0123456789", "X-Owner-Id": "u1", "X-Tenant-Id": "t1"}
needs_font = pytest.mark.skipif(pdf_font() is None, reason="no PDF font on this host")


def _xlsx(rows=300, cols=50) -> bytes:
    import openpyxl

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Data"
    for r in range(1, rows + 1):
        sheet.append([f"R{r}C{c}" for c in range(1, cols + 1)])
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def _docx(paragraphs=2100, table_rows=0) -> bytes:
    import docx

    document = docx.Document()
    document.add_heading("Long", level=1)
    for index in range(1, paragraphs + 1):
        document.add_paragraph(f"para-{index}")
    if table_rows:
        table = document.add_table(rows=table_rows, cols=2)
        for r in range(table_rows):
            table.cell(r, 0).text, table.cell(r, 1).text = f"T{r + 1}", "v"
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _pdf_text(data: bytes) -> str:
    with pymupdf.open(stream=data, filetype="pdf") as document:
        return "\n".join(page.get_text("text").replace("\xa0", " ") for page in document)


def _export(name, data, **form):
    return client.post("/api/v1/render/pdf/file", headers=H, files={"file": (name, data)},
                       data={"fidelity": "structured", **form})


@needs_font
def test_export_is_never_truncated_by_preview_limits():
    big_sheet = _xlsx(300, 50)  # > PREVIEW_MAX_ROWS and > PREVIEW_MAX_COLS
    response = _export("big.xlsx", big_sheet)
    assert response.status_code == 200, response.text
    text = _pdf_text(response.content)
    assert "R300C50" in text and "R201C41" in text
    assert response.headers["X-PDF-Content"] == "complete"
    long_doc = _docx(2100, table_rows=250)  # > PREVIEW_MAX_BLOCKS blocks, > 200 table rows
    response = _export("long.docx", long_doc)
    assert response.status_code == 200
    text = _pdf_text(response.content)
    assert "para-2100" in text and "T250" in text
    # the preview itself stays bounded and says so
    preview = client.post("/api/v1/render/preview", headers=H, files={"file": ("big.xlsx", big_sheet)}).json()
    assert len(preview["sheets"][0]["rows"]) == 200 and preview["sheets"][0]["truncated"] is True


@needs_font
def test_too_large_export_fails_explicitly_or_uses_a_stated_range(monkeypatch):
    monkeypatch.setattr(render_module, "EXPORT_MAX_CELLS", 1000)
    response = _export("big.xlsx", _xlsx(300, 50))
    assert response.status_code == 413 and response.json()["detail"]["code"] == "export_too_large"
    response = _export("big.xlsx", _xlsx(300, 50), sheet="Data", row_limit="15")
    assert response.status_code == 200
    assert response.headers["X-PDF-Content"] == "range"
    assert "rows 1-15 of 300" in response.headers["X-PDF-Range"]
    assert "R15C50" in _pdf_text(response.content) and "R16C1" not in _pdf_text(response.content)


def test_layout_export_requires_a_layout_renderer(monkeypatch):
    monkeypatch.setattr(renderers, "soffice_info", lambda: renderers.RendererInfo("libreoffice", False, reason="soffice_not_installed"))
    response = client.post("/api/v1/render/pdf/file", headers=H, files={"file": ("a.docx", _docx(3))},
                           data={"fidelity": "layout"})
    assert response.status_code == 409 and response.json()["detail"]["code"] == "layout_renderer_unavailable"


@needs_font
def test_capture_reports_provenance_and_never_substitutes_structured_preview(monkeypatch):
    pdf = render_module.html_to_pdf("<h1>Title</h1><p>body</p>", "t")
    result = capture(pdf, "a.pdf", max_pages=4, max_px=800)
    assert result.render_mode == "layout" and result.fidelity == "layout" and result.page_count == 1
    page = result.pages[0]
    assert max(page.width, page.height) <= 800 and page.sha256.startswith("sha256:") and page.png[:4] == b"\x89PNG"
    assert result.source_sha256.startswith("sha256:")
    monkeypatch.setattr(renderers, "soffice_info", lambda: renderers.RendererInfo("libreoffice", False, reason="soffice_not_installed"))
    office = capture(_docx(3), "a.docx")
    assert office.render_mode == "unavailable" and office.fidelity == "none" and office.pages == [] and office.limitation
    markdown = capture("# 제목\n\n본문".encode(), "note.md")
    assert markdown.fidelity == "export" and markdown.pages


@pytest.mark.skipif(not renderers.chromium_info().available, reason="no Chromium on this host")
def test_html_layout_capture_with_network_blocked():
    html = "<html><body><h1>Hello</h1><img src='https://example.com/x.png'></body></html>"
    result = capture(html.encode(), "page.html", max_pages=2)
    assert result.fidelity == "layout" and result.pages and result.renderer["name"] == "chromium", result.limitation


def test_deterministic_checks_find_layout_and_formula_problems():
    from pptx import Presentation
    from pptx.util import Inches

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "Title"
    box = slide.shapes.add_textbox(Inches(8), Inches(6), Inches(4), Inches(2))  # beyond 10x7.5in
    box.text_frame.text = "overflow"
    buffer = io.BytesIO()
    deck.save(buffer)
    checks = {item["id"]: item for item in deterministic_checks(buffer.getvalue(), "d.pptx")}
    assert checks["opens"]["status"] == "pass"
    assert checks["shapes_within_slide"]["status"] == "fail"

    import openpyxl

    book = openpyxl.Workbook()
    book.active["A1"] = "#DIV/0!"
    out = io.BytesIO()
    book.save(out)
    checks = {item["id"]: item for item in deterministic_checks(out.getvalue(), "e.xlsx")}
    assert checks["no_formula_errors"]["status"] == "fail"
    assert {item["id"]: item for item in deterministic_checks(b"", "x.pdf")}["non_empty"]["status"] == "fail"
    broken = {item["id"]: item for item in deterministic_checks(b"not a zip", "x.docx")}
    assert broken["opens"]["status"] == "fail"


def test_judge_uses_only_a_gateway_declared_vision_model():
    page = {"page": 1, "sha256": "sha256:x", "png_base64": base64.b64encode(b"\x89PNG fake").decode()}
    criteria = [{"id": "no-overflow", "description": "텍스트가 영역 밖으로 넘치지 않음"}]
    unavailable = judge([page], criteria, total_pages=1,
                        capability=VisionCapability(available=False, reason="capability_absent"))
    assert unavailable["available"] is False and unavailable["pages"] == []
    calls = []

    def analyzer(image, mime, prompt):
        calls.append(prompt)
        return '{"criteria":[{"id":"no-overflow","verdict":"fail","evidence":"표가 오른쪽에서 잘림"}],"issues":["표 잘림"]}'

    result = judge([page], criteria, total_pages=3, analyzer=analyzer,
                   capability=VisionCapability(available=True, engine="gateway", model="gw/vision-a",
                                               capability_source="gateway:model-capabilities"))
    assert result["model"] == "gw/vision-a" and result["pages"][0]["verdicts"][0]["verdict"] == "fail"
    assert "no-overflow" in calls[0] and "1페이지(전체 3페이지)" in calls[0]
    garbage = judge([page], criteria, total_pages=1, analyzer=lambda *a: "looks fine",
                    capability=VisionCapability(available=True, model="m"))
    assert garbage["pages"][0]["ok"] is False
    # what real models send: the line format, or near-JSON with an odd key and unquoted values
    lines = judge([page], criteria, total_pages=1, analyzer=lambda *a: "no-overflow | pass | 표가 영역 안에 있음\nISSUE | 여백이 좁음",
                  capability=VisionCapability(available=True, model="m"))
    assert lines["pages"][0]["verdicts"][0]["verdict"] == "pass" and lines["pages"][0]["issues"] == ["여백이 좁음"]
    near = judge([page], criteria, total_pages=1,
                 analyzer=lambda *a: '{ "crit": [ { "id": "no-overflow", "verdict": "fail", "evidence": 오른쪽이 잘림" } ] }',
                 capability=VisionCapability(available=True, model="m"))
    assert near["pages"][0]["verdicts"][0]["verdict"] == "fail"


def test_judge_asks_the_route_for_reasoning_off():
    from app.knowledge.vision import GatewayVisionAnalyzer

    analyzer = GatewayVisionAnalyzer(base_url="http://gw", route="r", token="t")
    sent = {}
    analyzer.__class__ = type("Probe", (GatewayVisionAnalyzer,), {"__call__": lambda self, img, mime, prompt: (
        sent.update(self.payload(img, mime, prompt)) or "no-overflow | pass | ok")})
    judge([{"page": 1, "png_base64": base64.b64encode(b"x").decode()}], [{"id": "no-overflow", "description": "d"}],
          total_pages=1, analyzer=analyzer, capability=VisionCapability(available=True, model="m"))
    assert sent["reasoning_effort"] == "off" and sent["max_tokens"] >= 1500 and sent["task_instructions"]
    assert "이 한 페이지뿐" in sent["messages"][0]["content"][0]["text"]


def test_capture_api_and_url_allowlist():
    response = client.post("/api/v1/verification/capture", headers=H, files={"file": ("n.md", "# A\n\nb".encode())},
                           data={"max_pages": "2"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["checks"][0]["id"] == "non_empty"
    if pdf_font() is None:  # no Korean font: an honest "unavailable", never an error or a stand-in
        assert body["fidelity"] == "none" and body["limitation"] and body["pages"] == []
    else:
        assert body["fidelity"] == "export" and body["pages"]
    assert client.post("/api/v1/verification/capture/url", headers=H, json={"url": "https://example.com"}).status_code == 403
    caps = client.get("/api/v1/verification/capabilities", headers=H).json()
    assert set(caps["renderers"]) == {"libreoffice", "chromium", "pymupdf"} and "vision" in caps
