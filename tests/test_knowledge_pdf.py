"""WP-03 PDF engine: page citations, partial reads, tables/images, encryption, corruption."""

from __future__ import annotations

import pytest

from app.knowledge.contracts import (
    DocumentRef,
    KnowledgeError,
    KnowledgeErrorCode,
    LocatorKind,
    ReadMode,
    ReadRequest,
)
from app.knowledge.engines import pdf_engine
from tests.knowledge_fixtures import long_pdf_line, make_encrypted_pdf, make_long_pdf, make_pdf


def _ref(mime: str = "application/pdf") -> DocumentRef:
    return DocumentRef(document_id="kd_pdftest0001", name="sample.pdf", mime_type=mime, revision=1)


def test_reads_every_page_with_page_citations(tmp_path):
    path = make_pdf(tmp_path / "sample.pdf", pages=3)
    response = pdf_engine.read_path(path, _ref(), ReadRequest(document_id="kd_pdftest0001"))
    assert response.stats.pages == 3
    assert {citation.locator.page for citation in response.citations} == {1, 2, 3}
    assert all(citation.locator.kind is LocatorKind.PAGE for citation in response.citations)
    texts = "\n".join(node.text for node in response.nodes)
    assert "Page 2 heading" in texts and "January" in texts
    # Every node carries the page it came from, which is what AGCore turns into a citation.
    assert all(node.locator.page for node in response.nodes if node.kind.value in ("heading", "paragraph"))


def test_partial_read_returns_page_window_and_cursor(tmp_path):
    path = make_pdf(tmp_path / "sample.pdf", pages=4)
    response = pdf_engine.read_path(
        path,
        _ref(),
        ReadRequest(document_id="kd_pdftest0001", mode=ReadMode.PAGES, pages=[2, 3]),
    )
    assert {citation.locator.page for citation in response.citations} == {2, 3}
    assert response.truncated is False
    assert response.next_cursor is None


def test_max_chars_truncates_and_offers_next_cursor(tmp_path):
    path = make_pdf(tmp_path / "sample.pdf", pages=5)
    response = pdf_engine.read_path(
        path,
        _ref(),
        ReadRequest(document_id="kd_pdftest0001", max_chars=256),
    )
    assert response.truncated is True
    assert response.next_cursor and response.next_cursor.startswith("page:")
    assert len(response.nodes) > 0


def _walk_windows(path, max_chars: int):
    """Follow `next_cursor` to the end, returning the windows and the cursors used."""

    windows = []
    cursors = []
    cursor = None
    for _ in range(200):
        response = pdf_engine.read_path(
            path,
            _ref(),
            ReadRequest(document_id="kd_pdftest0001", max_chars=max_chars, cursor=cursor),
        )
        windows.append(response)
        if not response.next_cursor:
            return windows, cursors
        assert response.next_cursor != cursor, "cursor repeated itself, the walk cannot advance"
        cursors.append(response.next_cursor)
        cursor = response.next_cursor
    raise AssertionError("window walk did not terminate")


def test_cursor_resumes_at_the_page_it_names(tmp_path):
    """QP-07: `request.cursor` used to be ignored, so every call returned the first window."""

    path = make_pdf(tmp_path / "sample.pdf", pages=6)
    first = pdf_engine.read_path(path, _ref(), ReadRequest(document_id="kd_pdftest0001", max_chars=256))
    assert first.next_cursor == "page:3"

    second = pdf_engine.read_path(
        path,
        _ref(),
        ReadRequest(document_id="kd_pdftest0001", max_chars=256, cursor=first.next_cursor),
    )
    first_pages = {citation.locator.page for citation in first.citations}
    second_pages = {citation.locator.page for citation in second.citations}
    assert first_pages == {1, 2}
    assert second_pages and second_pages.isdisjoint(first_pages)
    assert min(second_pages) == 3
    assert second.nodes and second.nodes[0].locator.page == 3
    assert second.next_cursor != first.next_cursor


def test_cursor_walk_reads_every_page_exactly_once(tmp_path):
    path = make_pdf(tmp_path / "sample.pdf", pages=6)
    windows, _ = _walk_windows(path, max_chars=256)
    assert len(windows) > 1
    text = "\n".join("\n".join(node.text or "" for node in window.nodes) for window in windows)
    for page in range(1, 7):
        assert text.count(f"Page {page} heading") == 1, page


def test_cursor_reads_one_oversized_page_across_windows(tmp_path):
    """A page bigger than `max_chars` continues from a character offset inside it."""

    lines = 55
    path = make_long_pdf(tmp_path / "long.pdf", lines=lines)
    windows, cursors = _walk_windows(path, max_chars=300)
    assert len(windows) > 1
    assert any(cursor.count(":") == 2 for cursor in cursors), cursors
    text = "\n".join("\n".join(node.text or "" for node in window.nodes) for window in windows)
    for index in range(lines):
        assert text.count(long_pdf_line(index)) == 1, index


def test_invalid_cursor_is_a_contract_error(tmp_path):
    path = make_pdf(tmp_path / "sample.pdf", pages=2)
    for cursor in ("page:99", "page:0", "page:1:-5", "bogus", "page:x"):
        with pytest.raises(KnowledgeError) as excinfo:
            pdf_engine.read_path(
                path, _ref(), ReadRequest(document_id="kd_pdftest0001", cursor=cursor)
            )
        assert excinfo.value.body.code is KnowledgeErrorCode.INVALID_REQUEST


def test_cursor_outside_requested_page_window_is_rejected(tmp_path):
    path = make_pdf(tmp_path / "sample.pdf", pages=4)
    with pytest.raises(KnowledgeError) as excinfo:
        pdf_engine.read_path(
            path,
            _ref(),
            ReadRequest(document_id="kd_pdftest0001", mode=ReadMode.PAGES, pages=[1, 2], cursor="page:4"),
        )
    assert excinfo.value.body.code is KnowledgeErrorCode.INVALID_REQUEST


def test_outline_uses_pages_when_no_bookmarks(tmp_path):
    path = make_pdf(tmp_path / "sample.pdf", pages=2)
    response = pdf_engine.read_path(
        path, _ref(), ReadRequest(document_id="kd_pdftest0001", mode=ReadMode.OUTLINE)
    )
    assert [node.locator.page for node in response.nodes] == [1, 2]


def test_encrypted_pdf_is_rejected_with_contract_error(tmp_path):
    path = make_encrypted_pdf(tmp_path / "locked.pdf")
    with pytest.raises(KnowledgeError) as excinfo:
        pdf_engine.read_path(path, _ref(), ReadRequest(document_id="kd_pdftest0001"))
    assert excinfo.value.body.code is KnowledgeErrorCode.ENCRYPTED_DOCUMENT


def test_corrupt_pdf_is_rejected_with_contract_error(tmp_path):
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"%PDF-1.7 not really a pdf")
    with pytest.raises(KnowledgeError) as excinfo:
        pdf_engine.read_path(path, _ref(), ReadRequest(document_id="kd_pdftest0001"))
    assert excinfo.value.body.code is KnowledgeErrorCode.CORRUPT_CONTENT


def test_page_limit_is_enforced(tmp_path, monkeypatch):
    from app.config import settings

    path = make_pdf(tmp_path / "sample.pdf", pages=3)
    monkeypatch.setattr(settings, "MAX_PAGES_LIMIT", 2)
    with pytest.raises(KnowledgeError) as excinfo:
        pdf_engine.read_path(path, _ref(), ReadRequest(document_id="kd_pdftest0001"))
    assert excinfo.value.body.code is KnowledgeErrorCode.PAGE_LIMIT_EXCEEDED
