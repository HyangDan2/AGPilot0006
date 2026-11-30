"""WO-UAT-01 WP-06: page rendering + crop + vision, honest when vision is unavailable."""

from __future__ import annotations

import base64
import io

import pymupdf as fitz
from fastapi.testclient import TestClient
from PIL import Image

from app.api.v1 import knowledge as api
from app.config import settings
from app.knowledge.vision import VisionResult
from app.main import app

AUTH = {"Authorization": f"Bearer {settings.SERVICE_TOKEN}", "X-Owner-Id": "alice", "X-Tenant-Id": "t"}


def _pdf(pages=3) -> bytes:
    doc = fitz.open()
    for i in range(pages):
        doc.new_page().insert_text((50, 72), f"page {i + 1}")
    buf = io.BytesIO()
    doc.save(buf)
    doc.close()
    return buf.getvalue()


class SeeingEngine:
    def __init__(self):
        self.calls = []

    def analyze(self, image, mime, prompt=""):
        self.calls.append((Image.open(io.BytesIO(image)).size, mime, prompt))
        return VisionResult(True, text="a bar chart with three bars", engine="gateway", model="vision-model")


class BlindEngine:
    def analyze(self, image, mime, prompt=""):
        return VisionResult(False, engine="none", error="vision_unavailable")


def _post(client, **body):
    return client.post("/api/v1/knowledge/vision/analyze-page", headers=AUTH, json=body)


def test_only_the_requested_page_is_rendered_and_cropped(monkeypatch):
    engine = SeeingEngine()
    monkeypatch.setattr(api.get_service(), "vision", engine)
    client = TestClient(app)
    body = dict(content_base64=base64.b64encode(_pdf()).decode(), mime_type="application/pdf", page=2,
                prompt="그림을 설명해", region=[0, 0, 0.5, 0.5])

    out = _post(client, **body).json()

    assert out["analysed"] is True and out["text"].startswith("a bar chart")
    assert out["source"]["pdf_page_number"] == 2 and out["source"]["pdf_page_index"] == 1
    assert out["source"]["region"] == [0, 0, 0.5, 0.5]
    (size, mime, prompt), = engine.calls
    full = fitz.open(stream=_pdf(), filetype="pdf").load_page(1).get_pixmap(dpi=144)
    assert size == (int(full.width * 0.5), int(full.height * 0.5)) and mime == "image/png"


def test_unavailable_vision_is_reported_not_invented(monkeypatch):
    monkeypatch.setattr(api.get_service(), "vision", BlindEngine())
    out = _post(TestClient(app), content_base64=base64.b64encode(_pdf()).decode(),
                mime_type="application/pdf", page=1).json()
    assert out["available"] is False and out["analysed"] is False and out["text"] == ""
    assert out["error"] == "vision_unavailable"


def test_bad_page_region_and_format_are_rejected(monkeypatch):
    monkeypatch.setattr(api.get_service(), "vision", SeeingEngine())
    client = TestClient(app)
    pdf = base64.b64encode(_pdf()).decode()
    assert _post(client, content_base64=pdf, mime_type="application/pdf", page=9).status_code == 400
    assert _post(client, content_base64=pdf, mime_type="application/pdf", page=1, region=[0.5, 0, 0.2, 1]).status_code == 400
    assert _post(client, content_base64=base64.b64encode(b"x").decode(), mime_type="text/plain").status_code in (400, 415)
