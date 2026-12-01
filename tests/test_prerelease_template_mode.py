"""WO-PRERELEASE-01 WP-12: a styles-only template keeps the look, never the example's content."""
from __future__ import annotations

import io
from pathlib import Path

import docx
import openpyxl
from pptx import Presentation

from app.knowledge.contracts import ContentBlock
from app.knowledge.engines import docx_engine, pptx_engine, xlsx_engine

EXAMPLES = Path(__file__).resolve().parents[2] / "AGPilot0011" / "hd2ai-beta" / "public" / "assets" / "examples"
BLOCKS = [ContentBlock(kind="heading", text="새 회의록", level=1), ContentBlock(kind="paragraph", text="새 내용입니다."),
          ContentBlock(kind="table", rows=[["담당", "기한"], ["이도윤", "12/5"]])]


def _template(tmp_path, name, maker):
    path = tmp_path / name
    path.write_bytes(maker())
    return path


def _docx_template():
    document = docx.Document()
    document.styles["Heading 1"].font.color.rgb = docx.shared.RGBColor.from_string("514369")
    document.sections[0].header.paragraphs[0].text = "예시 머리글"
    document.add_heading("예시 원본 제목", level=1)
    document.add_paragraph("예시 원본 문단 — 새 문서에 남으면 안 됩니다.")
    document.add_table(rows=1, cols=1).cell(0, 0).text = "예시 표"
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def test_docx_styles_mode_keeps_styles_header_not_content(tmp_path):
    template = _template(tmp_path, "t.docx", _docx_template)
    out = docx.Document(io.BytesIO(docx_engine.create_docx(BLOCKS, template=template, template_mode="styles")))
    text = "\n".join(p.text for p in out.paragraphs)
    assert "예시 원본" not in text and "새 회의록" in text
    assert [t.cell(0, 0).text for t in out.tables] == ["담당"]
    assert str(out.styles["Heading 1"].font.color.rgb) == "514369"
    assert out.sections[0].header.paragraphs[0].text == "예시 머리글"
    whole = docx.Document(io.BytesIO(docx_engine.create_docx(BLOCKS, template=template)))
    assert "예시 원본 제목" in "\n".join(p.text for p in whole.paragraphs), "default mode unchanged"


def _pptx_template():
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "예시 원본 슬라이드"
    buffer = io.BytesIO()
    deck.save(buffer)
    return buffer.getvalue()


def test_pptx_styles_mode_drops_template_slides(tmp_path):
    template = _template(tmp_path, "t.pptx", _pptx_template)
    out = Presentation(io.BytesIO(pptx_engine.create_pptx(BLOCKS, template=template, template_mode="styles")))
    titles = [s.shapes.title.text for s in out.slides if s.shapes.title is not None]
    assert "예시 원본 슬라이드" not in titles and "새 회의록" in titles
    whole = Presentation(io.BytesIO(pptx_engine.create_pptx(BLOCKS, template=template)))
    assert "예시 원본 슬라이드" in [s.shapes.title.text for s in whole.slides if s.shapes.title is not None]


def _xlsx_template():
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "원자료"
    sheet.append(["예시", "값"])
    sheet.append(["예시 원본 데이터", 1])
    sheet.column_dimensions["A"].width = 30
    book.create_sheet("분석")["A1"] = "예시 분석"
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def test_xlsx_styles_mode_clears_content_keeps_layout(tmp_path):
    template = _template(tmp_path, "t.xlsx", _xlsx_template)
    out = openpyxl.load_workbook(io.BytesIO(xlsx_engine.create_xlsx(BLOCKS, template=template, template_mode="styles", sheet_name="회의")))
    assert out.sheetnames == ["회의"]
    values = [c.value for row in out["회의"].iter_rows() for c in row if c.value is not None]
    assert "예시 원본 데이터" not in values and "새 회의록" in values
    assert out["회의"].column_dimensions["A"].width == 30


def test_real_example_templates_do_not_leak(tmp_path):
    if not EXAMPLES.exists():
        return
    out = docx.Document(io.BytesIO(docx_engine.create_docx(BLOCKS, template=EXAMPLES / "hd2ai-example-meeting-minutes.docx", template_mode="styles")))
    text = "\n".join(p.text for p in out.paragraphs)
    assert "베타 사용성 평가" not in text and "새 회의록" in text
    assert out.sections[0].header.paragraphs[0].text.startswith("HD2AI 예시 문서")
