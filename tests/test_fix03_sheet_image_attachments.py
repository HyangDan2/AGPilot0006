"""WO-INT-03 FIX-03: XLSX and image session attachments are accepted, parsed and searchable."""

from __future__ import annotations

import io

from fastapi.testclient import TestClient
from openpyxl import Workbook
from PIL import Image

from app.config import settings
from app.parsers import sheet_image_parsers as parsers_module
from app.knowledge.vision import VisionResult
from app.main import app
from app.services.parser_service import DocumentService

HEADERS = {"Authorization": f"Bearer {settings.SERVICE_TOKEN}", "X-Owner-Id": "alice",
           "X-Tenant-Id": "session-attachment-x", "X-Access-Scope": "private"}


def _xlsx() -> bytes:
    book = Workbook()
    sheet = book.active
    sheet.title = "매출"
    sheet.append(["분기", "매출", "비고"])
    for quarter in range(1, 5):
        sheet.append([f"Q{quarter}", 100 * quarter, "spreadsheet_token_fix03" if quarter == 3 else ""])
    book.create_sheet("요약").append(["합계", "=SUM(매출!B2:B5)"])
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (40, 20), "white").save(buf, format="PNG")
    return buf.getvalue()


def _upload(client, name, data, mime):
    response = client.post("/api/v1/documents", headers=HEADERS, files={"file": (name, data, mime)})
    return response


def _complete(client, response):
    assert response.status_code == 202, response.text
    document_id = response.json()["document_id"]
    if response.json()["status"] != "completed":
        DocumentService.process_document(document_id)
    return document_id


def _search(client, query):
    return client.post("/api/v1/knowledge/search", headers=HEADERS, json={"query": query, "mode": "keyword"}).json()


def test_xlsx_attachment_is_parsed_per_sheet_and_searchable():
    client = TestClient(app)
    document_id = _complete(client, _upload(client, "sales.xlsx", _xlsx(),
                                            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))
    status = client.get(f"/api/v1/documents/{document_id}/status", headers=HEADERS).json()
    assert status["status"] == "completed" and status["page_count"] == 2
    hit = _search(client, "spreadsheet_token_fix03")["results"][0]
    assert hit["document"]["document_id"] == document_id


def test_image_attachment_text_comes_only_from_vision(monkeypatch):
    class Seeing:
        def analyze(self, data, mime, prompt=""):
            return VisionResult(True, text="화이트보드 사진: image_token_fix03 일정표", engine="gateway", model="v")

    monkeypatch.setattr(parsers_module, "vision_engine", lambda: Seeing())
    client = TestClient(app)
    document_id = _complete(client, _upload(client, "board.png", _png(), "image/png"))
    assert _search(client, "image_token_fix03")["results"][0]["document"]["document_id"] == document_id


def test_image_without_vision_completes_with_no_invented_text(monkeypatch):
    class Blind:
        def analyze(self, data, mime, prompt=""):
            return VisionResult(False, engine="none", error="vision_unavailable")

    monkeypatch.setattr(parsers_module, "vision_engine", lambda: Blind())
    client = TestClient(app)
    document_id = _complete(client, _upload(client, "photo.jpg", _jpeg(), "image/jpeg"))
    assert client.get(f"/api/v1/documents/{document_id}/status", headers=HEADERS).json()["status"] == "completed"
    assert all(hit["document"]["document_id"] != document_id for hit in _search(client, "photo")["results"])


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (10, 10), "red").save(buf, format="JPEG")
    return buf.getvalue()


def test_mismatched_extension_and_unsupported_formats_are_clear_errors():
    client = TestClient(app)
    assert _upload(client, "fake.xlsx", _png(), "image/png").status_code == 400
    response = _upload(client, "notes.rtf", b"{\\rtf1 hello world}", "application/rtf")
    assert response.status_code == 400 and "Supported" in response.json()["detail"]
