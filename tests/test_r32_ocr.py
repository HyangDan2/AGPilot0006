"""WO-R3.2 item 5: scanned documents are read with OCR, page by page, with their page locators.

The fixture is a synthetic scan: real text rendered, rasterised at 200 dpi, rotated 0.6 degrees,
blurred and re-embedded as an image-only PDF, so no text layer exists. Tests that need Tesseract
skip when it (or a language) is not installed; the unavailable path is always tested.
"""

from __future__ import annotations

import io
import shutil
import subprocess

import pymupdf as fitz
import pytest

from app.config import settings
from app.knowledge import ocr
from app.knowledge.contracts import DocumentRef, ReadMode, ReadRequest
from app.knowledge.service import KnowledgeService
from app.knowledge.store import KnowledgeStore
from app.parsers.pdf_parser import PDFParser


def _langs():
    exe = shutil.which("tesseract")
    if not exe:
        return set()
    out = subprocess.run([exe, "--list-langs"], capture_output=True, text=True).stdout.splitlines()[1:]
    return {line.strip() for line in out}


LANGS = _langs()
needs = lambda *langs: pytest.mark.skipif(not set(langs) <= LANGS, reason=f"tesseract with {'+'.join(langs)} not installed")


def scanned_pdf(pages):
    """Each entry is a page's text, or None for a born-digital page with a real text layer."""
    from PIL import Image, ImageFilter

    out = fitz.open()
    for text in pages:
        if text is None:
            out.new_page().insert_textbox(fitz.Rect(60, 80, 540, 300), "Born digital page with a text layer.", fontsize=12)
            continue
        src = fitz.open()
        page = src.new_page()
        page.insert_textbox(fitz.Rect(60, 80, 540, 500), text, fontname="korea", fontsize=16)
        image = Image.open(io.BytesIO(page.get_pixmap(dpi=200).tobytes("png"))).convert("L")
        image = image.rotate(0.6, expand=False, fillcolor=255).filter(ImageFilter.GaussianBlur(0.6))
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        target = out.new_page()
        target.insert_image(target.rect, stream=buf.getvalue())
    data = out.tobytes()
    assert all(not p.get_text().strip() for p, t in zip(fitz.open(stream=data, filetype="pdf"), pages) if t is not None)
    return data


@pytest.fixture()
def tmp_store(tmp_path, monkeypatch):
    from app.storage.store import DocumentStore

    monkeypatch.setattr(settings, "DOCUMENTS_DIR", tmp_path / "documents")
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "DATABASE_PATH", tmp_path / "test.db")
    settings.init_directories()
    return DocumentStore("doc_scan")


@pytest.fixture()
def ocr_on(monkeypatch):
    def configure(languages="eng"):
        monkeypatch.setattr(settings, "KNOWLEDGE_OCR_ENABLED", True)
        monkeypatch.setattr(settings, "KNOWLEDGE_OCR_LANGUAGES", languages)
        ocr._installed.cache_clear()
    return configure


def _read(tmp_path, data, pages):
    service = KnowledgeService(store=KnowledgeStore(tmp_path / "store"))
    ref = DocumentRef(document_id="doc-scan", name="scan.pdf", mime_type="application/pdf")
    return service.read_bytes(data, ref, ReadRequest(document_id="doc-scan", mode=ReadMode.PAGES, pages=pages))


def test_disabled_ocr_reports_why_and_invents_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "KNOWLEDGE_OCR_ENABLED", False)
    assert ocr.status()["reason"] == "ocr_disabled" and ocr.image_to_text(b"x") is None
    response = _read(tmp_path, scanned_pdf([None, "Throughput 1,250 requests per minute"]), [2])
    assert not any((n.text or "").strip() for n in response.nodes)
    assert "page_2_no_text_layer" in response.warnings and "ocr_unavailable:ocr_disabled" in response.warnings


def test_missing_language_is_unavailable_not_latin_noise(ocr_on):
    ocr_on("eng+zzz")
    state = ocr.status()
    assert state["available"] is False and "zzz" in state["missing_languages"]


@needs("eng")
def test_reader_ocrs_only_the_scanned_page_with_its_locator(tmp_path, ocr_on):
    ocr_on("eng")
    response = _read(tmp_path, scanned_pdf([None, "Throughput is 1,250 requests per minute.\nLatency p95 is 180 ms."]), [1, 2])
    scanned = [n for n in response.nodes if n.node_id == "ocr-p2"]
    assert len(scanned) == 1 and "1,250" in scanned[0].text and "180" in scanned[0].text
    assert scanned[0].locator.page == 2 and scanned[0].meta["pdf_page_number"] == 2 and scanned[0].meta["engine"] == "ocr"
    assert "page_2_ocr_used" in response.warnings and "ocr-p1" not in {n.node_id for n in response.nodes}
    assert any(c.locator.page == 2 and "1,250" in c.quote for c in response.citations)


@needs("eng")
def test_upload_pipeline_indexes_scanned_pages_by_page(tmp_path, ocr_on, tmp_store):
    ocr_on("eng")
    path = tmp_path / "scan.pdf"
    path.write_bytes(scanned_pdf(["Safety report\nLeakage current measured 0.31 mA.", None,
                                  "Performance\nThroughput is 1,250 requests per minute."]))
    result = PDFParser().parse("doc_scan", path, tmp_store)
    assert result.metadata["ocr"]["pages"] == [1, 3]
    by_page = {chunk.source.page: chunk.content for chunk in result.chunks}
    assert "Leakage current" in by_page[1] and "1,250" in by_page[3] and "Born digital" in by_page[2]


@needs("kor", "eng")
def test_korean_scan(tmp_path, ocr_on):
    ocr_on("kor+eng")
    response = _read(tmp_path, scanned_pdf(["평가 항목 B 성능\n처리량은 분당 1,250건입니다."]), [1])
    text = " ".join(n.text for n in response.nodes if n.node_id == "ocr-p1")
    assert "처리량" in text and "1,250" in text
