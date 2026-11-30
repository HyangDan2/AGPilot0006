"""WO-UAT-01 WP-02: physical page index/number and printed page label are reported separately."""

from __future__ import annotations

import io

import pymupdf as fitz

from app.knowledge.contracts import DocumentRef, ReadMode, ReadRequest
from app.knowledge.service import KnowledgeService
from app.knowledge.store import KnowledgeStore


def _pdf(pages: int, labels: bool) -> bytes:
    doc = fitz.open()
    for index in range(pages):
        doc.new_page().insert_text((50, 72), f"body of physical page {index + 1}")
    if labels:
        # front matter i, ii then arabic numbering starting at 1 on the third physical page
        doc.set_page_labels([
            {"startpage": 0, "prefix": "", "style": "r", "firstpagenum": 1},
            {"startpage": 2, "prefix": "", "style": "D", "firstpagenum": 1},
        ])
    buf = io.BytesIO()
    doc.save(buf)
    doc.close()
    return buf.getvalue()


def _read(tmp_path, data: bytes, pages):
    service = KnowledgeService(store=KnowledgeStore(tmp_path))
    ref = DocumentRef(document_id="doc-labels", name="labels.pdf", mime_type="application/pdf")
    response = service.read_bytes(data, ref, ReadRequest(document_id="doc-labels", mode=ReadMode.PAGES, pages=pages))
    return {node.meta["pdf_page_number"]: node.meta for node in response.nodes if "pdf_page_number" in node.meta}


def test_labels_are_reported_and_differ_from_physical_numbers(tmp_path):
    seen = _read(tmp_path, _pdf(4, labels=True), [1, 2, 3, 4])
    assert seen[1]["pdf_page_index"] == 0 and seen[1]["printed_page_label"] == "i"
    assert seen[2]["printed_page_label"] == "ii"
    assert seen[3]["pdf_page_number"] == 3 and seen[3]["printed_page_label"] == "1"
    assert seen[4]["printed_page_label"] == "2"


def test_without_labels_the_printed_label_is_null_not_guessed(tmp_path):
    seen = _read(tmp_path, _pdf(2, labels=False), [2])
    assert seen[2]["pdf_page_index"] == 1
    assert seen[2]["printed_page_label"] is None
