"""WO-PRERELEASE-01 WP-09: structured Office previews and real PDF export."""
from __future__ import annotations

import io

import pymupdf
import pytest
from fastapi.testclient import TestClient

from app.api.v1.render import pdf_font
from app.main import app

client = TestClient(app)
H = {"Authorization": "Bearer test-only-agtools-service-token-0123456789", "X-Owner-Id": "u1", "X-Tenant-Id": "t1"}


def _docx() -> bytes:
    import docx

    document = docx.Document()
    document.add_heading("기술 보고서", level=1)
    document.add_paragraph("처리량은 분당 1,250건입니다.")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = "항목", "값"
    table.cell(1, 0).text, table.cell(1, 1).text = "지연", "120ms"
    document.sections[0].header.paragraphs[0].text = "HD2Lab 내부"
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _xlsx() -> bytes:
    import openpyxl

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "분기매출"
    sheet.append(["분기", "매출"])
    sheet.append(["Q1", 100])
    sheet.append(["Q2", 150])
    sheet["B4"] = "=SUM(B2:B3)"
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def _pptx() -> bytes:
    from pptx import Presentation

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "프로젝트 현황"
    slide.placeholders[1].text = "진행률 80%"
    buffer = io.BytesIO()
    deck.save(buffer)
    return buffer.getvalue()


def _upload(path, name, data, **extra):
    return client.post(path, files={"file": (name, data)}, data=extra, headers=H)


def test_docx_xlsx_pptx_structured_previews():
    docx_preview = _upload("/api/v1/render/preview", "r.docx", _docx()).json()
    assert docx_preview["kind"] == "docx" and docx_preview["fidelity"] == "structured"
    assert docx_preview["blocks"][0] == {"type": "heading", "level": 1, "text": "기술 보고서"}
    assert any(b["type"] == "table" and b["rows"][1] == ["지연", "120ms"] for b in docx_preview["blocks"])
    assert docx_preview["header"] == "HD2Lab 내부"

    sheet = _upload("/api/v1/render/preview", "s.xlsx", _xlsx()).json()["sheets"][0]
    assert sheet["name"] == "분기매출" and sheet["formulas"] == 1
    assert sheet["rows"][3][1]["f"] == "=SUM(B2:B3)"

    slides = _upload("/api/v1/render/preview", "d.pptx", _pptx()).json()["slides"]
    assert slides[0]["title"] == "프로젝트 현황" and "진행률 80%" in slides[0]["texts"]


def test_preview_rejects_unsupported_and_corrupt_files():
    assert _upload("/api/v1/render/preview", "a.png", b"\x89PNG").status_code == 415
    assert _upload("/api/v1/render/preview", "a.docx", b"not a zip").json()["detail"]["code"] == "unreadable_document"


@pytest.mark.skipif(pdf_font() is None, reason="no Korean-capable font on this host")
def test_markdown_pdf_is_a_real_pdf_with_korean_text():
    md = "# 분석 보고서\n\n처리량 **1,250건/분**\n\n| 항목 | 값 |\n|---|---|\n| 지연 | 120ms |\n\n- 첫째\n- 둘째\n"
    response = client.post("/api/v1/render/pdf", json={"format": "markdown", "content": md, "title": "보고서"}, headers=H)
    assert response.status_code == 200 and response.headers["content-type"] == "application/pdf"
    assert response.content.startswith(b"%PDF-") and int(response.headers["x-pdf-pages"]) >= 1
    with pymupdf.open(stream=response.content, filetype="pdf") as document:
        text = "".join(page.get_text().replace("\xa0", " ") for page in document)
        fonts = {font[3] for page in document for font in page.get_fonts()}
    assert "분석 보고서" in text and "1,250건/분" in text and "120ms" in text
    assert fonts, "the Korean font is embedded"
    assert len(response.content) < 1_500_000, f"fonts are subset ({len(response.content)} bytes)"


@pytest.mark.skipif(pdf_font() is None, reason="no Korean-capable font on this host")
def test_office_and_html_pdf_and_long_documents_paginate():
    response = _upload("/api/v1/render/pdf/file", "r.docx", _docx(), title="기술 보고서")
    # WO-R33: LibreOffice gives the real layout where installed; otherwise the complete structured content
    from app.verification.renderers import soffice_info

    expected = "layout" if soffice_info().available else "structured"
    assert response.status_code == 200 and response.headers["x-pdf-fidelity"] == expected
    with pymupdf.open(stream=response.content, filetype="pdf") as document:
        # LibreOffice places glyphs one by one, so extracted text may lose spaces: compare without them
        assert "처리량은분당1,250건입니다." in "".join("".join(page.get_text().split()) for page in document)
    html = "<html><body><h1>제목</h1><script>alert(1)</script><p onclick='x()'>본문</p></body></html>"
    page = client.post("/api/v1/render/pdf", json={"format": "html", "content": html}, headers=H)
    with pymupdf.open(stream=page.content, filetype="pdf") as document:
        text = document[0].get_text().replace("\xa0", " ")
    assert "본문" in text and "alert" not in text
    long_text = "\n\n".join(f"{i}번째 문단입니다." for i in range(600))
    long_pdf = client.post("/api/v1/render/pdf", json={"format": "markdown", "content": long_text}, headers=H)
    assert int(long_pdf.headers["x-pdf-pages"]) > 5


def test_pdf_reports_unavailable_without_font(monkeypatch):
    from app.api.v1 import render

    monkeypatch.setattr(render, "pdf_font", lambda: None)
    response = client.post("/api/v1/render/pdf", json={"format": "text", "content": "x"}, headers=H)
    assert response.status_code == 503 and response.json()["detail"]["code"] == "pdf_unavailable"
