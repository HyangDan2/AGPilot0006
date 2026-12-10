"""WO-B01-S02-U2.6 FC-03 — DOCX paragraph locator (limited AGTools unfreeze).

Paragraph index = 1-based ordinal of body-level ``w:p`` in document order (python-docx
``Document.paragraphs``): headings and empty paragraphs count; table-cell and text-box paragraphs do not.
"""
from __future__ import annotations

import docx
import pytest
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls

from app.config import settings
from app.models.document import SourceLocation
from app.parsers.chunking_engine import ChunkingEngine
from app.parsers.docx_parser import DOCXParser
from app.services.docx_markdown import convert_docx
from app.storage.store import DocumentStore


@pytest.fixture
def store(tmp_path):
    settings.DOCUMENTS_DIR = tmp_path / "documents"
    settings.DATA_DIR = tmp_path
    settings.DATABASE_PATH = tmp_path / "test.db"
    settings.init_directories()
    return DocumentStore("doc_fc03")


def _save(doc, tmp_path, name="d.docx"):
    path = tmp_path / name
    doc.save(str(path))
    return path


def _parse(path, store):
    return DOCXParser().parse("doc_fc03", path, store)


def _add_textbox(paragraph, text):
    paragraph._p.append(parse_xml(
        f'<w:r {nsdecls("w")} xmlns:v="urn:schemas-microsoft-com:vml"><w:pict><v:shape><v:textbox><w:txbxContent>'
        f'<w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:txbxContent></v:textbox></v:shape></w:pict></w:r>'))


def _range(source):
    return (source.paragraph_start, source.paragraph_end, source.paragraph_partial)


def _assert_citations_match(doc, chunks):
    """Every body paragraph whose text is in a chunk lies in the chunk's range, and both range ends are
    real paragraphs whose text (or a piece of it) is in the chunk."""
    texts = [p.text for p in doc.paragraphs]
    for chunk in chunks:
        s, e = chunk.source.paragraph_start, chunk.source.paragraph_end
        if s is None:
            continue
        assert 1 <= s <= e <= len(texts)
        for idx, text in enumerate(texts, start=1):
            if text.strip() and len(text) > 12 and text in chunk.content:
                assert s <= idx <= e, (idx, chunk.content[:60])
        for end in (s, e):
            words = texts[end - 1].split()
            assert words and any(w in chunk.content for w in words), (end, chunk.content[:60])


def test_single_paragraph(tmp_path, store):
    doc = docx.Document()
    doc.add_paragraph("Only paragraph of the document.")
    res = _parse(_save(doc, tmp_path), store)
    assert [_range(c.source) for c in res.chunks] == [(1, 1, False)]
    assert _range(res.sections[0].source) == (1, 1, False)
    _assert_citations_match(doc, res.chunks)


def test_multiple_paragraphs_count_headings_and_empty_paragraphs(tmp_path, store):
    doc = docx.Document()
    doc.add_heading("Title", level=1)              # 1
    doc.add_paragraph("Second paragraph text.")    # 2
    doc.add_paragraph("Third paragraph text.")     # 3
    doc.add_paragraph("")                          # 4 (empty, still counted)
    doc.add_paragraph("Fifth paragraph text.")     # 5
    res = _parse(_save(doc, tmp_path), store)
    assert [_range(c.source) for c in res.chunks] == [(2, 5, False)]
    assert doc.paragraphs[4].text == "Fifth paragraph text."
    _assert_citations_match(doc, res.chunks)


def test_multiple_sections_keep_section_locator(tmp_path, store):
    doc = docx.Document()
    doc.add_heading("Alpha", level=1)              # 1
    doc.add_paragraph("Alpha body text here.")     # 2
    doc.add_heading("Beta", level=1)               # 3
    doc.add_paragraph("Beta body one.")            # 4
    doc.add_paragraph("Beta body two.")            # 5
    res = _parse(_save(doc, tmp_path), store)
    by_section = {c.parent_section_id: _range(c.source) for c in res.chunks}
    titles = {s.section_id: s.title for s in res.sections}
    assert {titles[k]: v for k, v in by_section.items()} == {"Alpha": (2, 2, False), "Beta": (4, 5, False)}
    assert all(c.source.type == "docx" and c.parent_section_id for c in res.chunks)
    assert {s.title: _range(s.source) for s in res.sections} == {"Alpha": (2, 2, False), "Beta": (4, 5, False)}
    _assert_citations_match(doc, res.chunks)


def test_paragraphs_across_chunk_boundaries_and_overlap(tmp_path):
    doc = docx.Document()
    for i in range(1, 9):
        doc.add_paragraph(f"Paragraph number {i} talks about subject {i} in plain words for a while.")
    giant = " ".join(f"Sentence {k} of the long ninth paragraph keeps going." for k in range(30))
    doc.add_paragraph(giant)                                                      # 9
    path = _save(doc, tmp_path)
    sec = convert_docx(path, filename="d.docx").sections[0]
    engine = ChunkingEngine(target_tokens=40, max_tokens=60, overlap_tokens=30)
    chunks = engine.chunk_section("d", sec.section_id, sec.title, sec.content, SourceLocation(type="docx"),
                                  [], 1, paragraph_spans=sec.paragraph_spans)
    assert len(chunks) >= 5
    ranges = [_range(c.source) for c in chunks]
    assert all(r[0] is not None and r[2] is False for r in ranges)
    assert ranges[0][0] == 1 and ranges[-1][1] == 9
    # an overlap chunk starts with the tail of the previous chunk's last paragraph and says so
    for prev, cur in zip(ranges, ranges[1:]):
        assert cur[0] in (prev[1], prev[1] + 1)
    # pieces of the split giant paragraph are located in paragraph 9 only
    giant_chunks = [c for c in chunks if "long ninth paragraph" in c.content and "Paragraph number" not in c.content]
    assert len(giant_chunks) >= 2 and all(_range(c.source) == (9, 9, False) for c in giant_chunks)
    _assert_citations_match(doc, chunks)


def test_tables_get_no_paragraph_locator(tmp_path, store):
    doc = docx.Document()
    doc.add_paragraph("Intro before table.")       # 1
    table = doc.add_table(rows=2, cols=2)          # (table cells are not body paragraphs)
    table.rows[0].cells[0].text, table.rows[0].cells[1].text = "Key", "Value"
    table.rows[1].cells[0].text, table.rows[1].cells[1].text = "MCU", "M4"
    doc.add_paragraph("Outro after table.")        # 2
    doc.add_heading("Only table", level=1)         # 3
    t2 = doc.add_table(rows=1, cols=2)
    t2.rows[0].cells[0].text, t2.rows[0].cells[1].text = "A", "B"
    res = _parse(_save(doc, tmp_path), store)
    first, table_only = res.chunks[0], res.chunks[-1]
    assert _range(first.source) == (1, 2, True)                   # holds a table the range does not describe
    assert "| Key | Value |" in first.content
    assert "| A | B |" in table_only.content and _range(table_only.source) == (None, None, None)
    assert _range(res.sections[-1].source) == (None, None, None)
    _assert_citations_match(doc, res.chunks)


def test_textbox_content_gets_no_paragraph_locator(tmp_path, store):
    doc = docx.Document()
    doc.add_paragraph("Body paragraph one.")       # 1
    host = doc.add_paragraph("")                   # 2 hosts only a text box
    _add_textbox(host, "Callout inside a text box")
    doc.add_heading("Boxes", level=1)              # 3
    only = doc.add_paragraph("")                   # 4
    _add_textbox(only, "Lonely text box")
    res = _parse(_save(doc, tmp_path), store)
    first, boxed = res.chunks[0], res.chunks[-1]
    assert "Callout inside a text box" in first.content and _range(first.source) == (1, 1, True)
    assert "Lonely text box" in boxed.content and _range(boxed.source) == (None, None, None)


def test_api_consumers_stay_compatible():
    old = {"type": "docx", "page": None}
    loc = SourceLocation(**old)
    assert _range(loc) == (None, None, None)
    for kind in ("pdf", "xlsx", "csv", "text"):
        assert _range(SourceLocation(type=kind)) == (None, None, None)
    # other parsers call chunk_section without spans: their source is passed through unchanged
    src = SourceLocation(type="pdf", page=3)
    chunks = ChunkingEngine().chunk_section("d", "sec_001", "T", "Some text.", src, [], 1)
    assert chunks[0].source == src and chunks[0].source.paragraph_start is None
    dumped = chunks[0].source.model_dump()
    assert {"paragraph_start", "paragraph_end", "paragraph_partial"} <= set(dumped)   # additive only
    assert {k: dumped[k] for k in ("type", "page")} == {"type": "pdf", "page": 3}


def test_no_guessed_locator_for_unlocatable_text():
    spans = [(0, 10, 1), (12, 30, None)]
    base = SourceLocation(type="docx", paragraph_start=7, paragraph_end=9, paragraph_partial=False)
    assert _range(ChunkingEngine._paragraph_source(base, [None], spans)) == (None, None, None)
    assert _range(ChunkingEngine._paragraph_source(base, [(12, 30)], spans)) == (None, None, None)
    assert _range(ChunkingEngine._paragraph_source(base, [(0, 10), None], spans)) == (1, 1, True)
    assert ChunkingEngine._paragraph_source(base, [(0, 10)], None) is base


def test_chunk_contents_are_unchanged_by_the_locator(tmp_path):
    doc = docx.Document()
    for i in range(12):
        doc.add_paragraph(f"Line {i} " + "word " * 40)
    sec = convert_docx(_save(doc, tmp_path), filename="d.docx").sections[0]
    engine = ChunkingEngine(target_tokens=50, max_tokens=80, overlap_tokens=20)
    with_spans = engine.chunk_section("d", "s", "T", sec.content, SourceLocation(type="docx"), [], 1,
                                      paragraph_spans=sec.paragraph_spans)
    without = engine.chunk_section("d", "s", "T", sec.content, SourceLocation(type="docx"), [], 1)
    assert [c.content for c in with_spans] == [c.content for c in without]
    assert [c.chunk_id for c in with_spans] == [c.chunk_id for c in without]
