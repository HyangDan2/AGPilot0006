"""WO-R3.1 WO-02: an edit changes what was asked and preserves everything else.

Each test builds a real Office file with the elements WO-02 lists, applies one operation through
the engine, saves, re-opens the bytes independently and compares the untouched elements.
"""

from __future__ import annotations

import io
from pathlib import Path

from app.knowledge.contracts import DocumentRef, UpdateOperation
from app.knowledge.engines.docx_engine import apply_docx
from app.knowledge.engines.pptx_engine import apply_pptx
from app.knowledge.engines.xlsx_engine import apply_xlsx

def _png() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 60, 40)).save(buf, format="PNG")
    return buf.getvalue()


PNG = _png()


def _ref(name, mime):
    return DocumentRef(document_id="kd_fidelity01", name=name, mime_type=mime, revision=1)


def test_docx_edit_keeps_header_footer_table_image_sections_and_styles(tmp_path):
    from docx import Document
    from docx.enum.section import WD_SECTION
    from docx.shared import Cm

    doc = Document()
    doc.sections[0].header.paragraphs[0].text = "머리글 HD2Lab"
    doc.sections[0].footer.paragraphs[0].text = "바닥글 대외비"
    doc.add_heading("보고서", 1)
    body = doc.add_paragraph("처리량은 1,250건/분입니다.")
    body.style = doc.styles["Quote"]
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text, table.cell(1, 1).text = "항목", "180ms"
    doc.add_picture(io.BytesIO(PNG), width=Cm(1))
    doc.add_section(WD_SECTION.NEW_PAGE)
    doc.add_paragraph("부록")
    path = tmp_path / "r.docx"
    doc.save(path)

    result = apply_docx(path, _ref("r.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
                        [UpdateOperation(op="replace_text", find="1,250", replace="1,300")])
    assert result.applied and not result.skipped
    out = Document(io.BytesIO(result.data))
    texts = [p.text for p in out.paragraphs]
    assert "처리량은 1,300건/분입니다." in texts and "부록" in texts
    assert out.sections[0].header.paragraphs[0].text == "머리글 HD2Lab"
    assert out.sections[0].footer.paragraphs[0].text == "바닥글 대외비"
    assert len(out.sections) == 2
    assert out.tables[0].cell(0, 0).text == "항목" and out.tables[0].cell(1, 1).text == "180ms"
    assert len(out.inline_shapes) == 1
    assert [p.style.name for p in out.paragraphs if p.text.startswith("처리량")] == ["Quote"]


def test_xlsx_edit_keeps_formulas_merged_cells_names_charts_and_formats(tmp_path):
    from openpyxl import Workbook, load_workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.workbook.defined_name import DefinedName

    wb = Workbook()
    ws = wb.active
    ws.title = "분기매출"
    ws.append(["분기", "매출", "목표", "달성률"])
    for r, row in enumerate((["Q1", 120, 100], ["Q4", 180, 250]), start=2):
        ws.append([*row, f"=B{r}/C{r}"])
    ws["D2"].number_format = "0.0%"
    ws.merge_cells("F1:G1")
    ws["F1"] = "비고"
    wb.defined_names["매출범위"] = DefinedName("매출범위", attr_text="'분기매출'!$B$2:$B$3")
    chart = BarChart()
    chart.add_data(Reference(ws, min_col=2, min_row=1, max_row=3), titles_from_data=True)
    ws.add_chart(chart, "I2")
    wb.create_sheet("메모")["A1"] = "유지"
    path = tmp_path / "s.xlsx"
    wb.save(path)

    result = apply_xlsx(path, _ref("s.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
                        [UpdateOperation(op="set_cell", sheet="분기매출", cell="C3", value=200)])
    assert result.applied and not result.skipped
    out = load_workbook(io.BytesIO(result.data))
    sheet = out["분기매출"]
    assert out.sheetnames == ["분기매출", "메모"] and out["메모"]["A1"].value == "유지"
    assert sheet["C3"].value == 200 and sheet["B3"].value == 180
    assert sheet["D2"].value == "=B2/C2" and sheet["D3"].value == "=B3/C3"  # formulas stored, not values
    assert sheet["D2"].number_format == "0.0%"
    assert "F1:G1" in {str(r) for r in sheet.merged_cells.ranges}
    assert "매출범위" in out.defined_names
    assert len(sheet._charts) == 1


def test_pptx_edit_keeps_notes_tables_images_and_other_slides(tmp_path):
    from pptx import Presentation
    from pptx.util import Inches

    prs = Presentation()
    first = prs.slides.add_slide(prs.slide_layouts[1])
    first.shapes.title.text = "R3.1 개요"
    first.placeholders[1].text = "엔진 안정화"
    first.notes_slide.notes_text_frame.text = "발표자 노트 유지"
    table = first.shapes.add_table(2, 2, Inches(1), Inches(4), Inches(4), Inches(1)).table
    table.cell(0, 0).text = "항목"
    first.shapes.add_picture(io.BytesIO(PNG), Inches(6), Inches(4), width=Inches(0.5))
    second = prs.slides.add_slide(prs.slide_layouts[5])
    second.shapes.title.text = "다음 단계"
    path = tmp_path / "d.pptx"
    prs.save(path)
    layout_names = [s.slide_layout.name for s in prs.slides]

    result = apply_pptx(path, _ref("d.pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
                        [UpdateOperation(op="replace_text", find="다음 단계", replace="결론")])
    assert result.applied
    out = Presentation(io.BytesIO(result.data))
    slides = list(out.slides)
    assert [s.shapes.title.text for s in slides] == ["R3.1 개요", "결론"]
    assert slides[0].notes_slide.notes_text_frame.text == "발표자 노트 유지"
    assert any(s.has_table and s.table.cell(0, 0).text == "항목" for s in slides[0].shapes)
    assert sum(1 for s in slides[0].shapes if s.shape_type == 13) == 1  # picture
    assert [s.slide_layout.name for s in slides] == layout_names
