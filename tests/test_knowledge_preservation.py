"""R21 FIX-02: Office reader/writer data preservation (AGTools).

Every fixture here is a real DOCX/XLSX/PPTX produced by the same library the engine uses, then
edited through the engine and re-read: the tests assert what actually survives on disk, not what
the engine says it did.
"""

from __future__ import annotations

import base64
import io
import re
import zipfile
from pathlib import Path

import pytest
from docx import Document
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from pptx import Presentation

from app.knowledge.contracts import DocumentRef, OpKind, UpdateOperation
from app.knowledge.engines import docx_engine, pptx_engine, xlsx_engine


def _docx_ref() -> DocumentRef:
    return DocumentRef(document_id="kd_fix02docx", name="preserve.docx", mime_type=docx_engine.DOCX_MIME, revision=1)


def _xlsx_ref() -> DocumentRef:
    return DocumentRef(document_id="kd_fix02xlsx", name="preserve.xlsx", mime_type=xlsx_engine.XLSX_MIME, revision=1)


def _pptx_ref() -> DocumentRef:
    return DocumentRef(document_id="kd_fix02pptx", name="preserve.pptx", mime_type=pptx_engine.PPTX_MIME, revision=1)


# --------------------------------------------------------------------------- DOCX


def make_repeat_docx(path: Path) -> Path:
    document = Document()
    document.sections[0].header.paragraphs[0].text = "정책 문서 — 대외비"
    paragraph = document.add_paragraph("정책 위반은 ")
    bold = paragraph.add_run("정책 위반")
    bold.bold = True
    paragraph.add_run(" 시 즉시 보고하고 정책 위반 이력을 남긴다.")
    table = document.add_table(rows=1, cols=2)
    table.style = "Table Grid"
    table.cell(0, 0).text = "항목"
    table.cell(0, 1).text = "정책 위반 처리"
    document.save(str(path))
    return path


def test_docx_single_occurrence_replace_touches_only_the_first(tmp_path):
    path = make_repeat_docx(tmp_path / "repeat.docx")
    result = docx_engine.apply_docx(
        path, _docx_ref(),
        [UpdateOperation(op=OpKind.REPLACE_TEXT, find="정책 위반", replace="규정 위반", all_occurrences=False)],
    )
    edited = tmp_path / "edited.docx"
    edited.write_bytes(result.data)
    document = Document(str(edited))
    body = "\n".join(paragraph.text for paragraph in document.paragraphs)
    # One occurrence per paragraph: the body paragraph keeps its second mention, so a
    # single-occurrence edit can never rewrite the whole document by accident.
    assert body.count("규정 위반") == 1
    assert "정책 위반 이력" in body
    assert document.tables[0].cell(0, 1).text == "규정 위반 처리"
    paragraph = next(p for p in document.paragraphs if "규정 위반" in p.text)
    assert any(run.bold or "규정 위반" in run.text for run in paragraph.runs)
    assert document.sections[0].header.paragraphs[0].text == "정책 문서 — 대외비"


def test_docx_all_occurrences_covers_body_table_and_header(tmp_path):
    path = make_repeat_docx(tmp_path / "repeat.docx")
    result = docx_engine.apply_docx(
        path, _docx_ref(),
        [UpdateOperation(op=OpKind.REPLACE_TEXT, find="정책 위반", replace="규정 위반", all_occurrences=True)],
    )
    edited = tmp_path / "all.docx"
    edited.write_bytes(result.data)
    document = Document(str(edited))
    body = "\n".join(paragraph.text for paragraph in document.paragraphs)
    assert body.count("정책 위반") == 0 and body.count("규정 위반") == 3
    assert document.tables[0].cell(0, 1).text == "규정 위반 처리"


def test_docx_insert_image_and_table_keep_existing_parts(tmp_path):
    path = make_repeat_docx(tmp_path / "repeat.docx")
    from tests.knowledge_fixtures import png_bytes

    result = docx_engine.apply_docx(
        path, _docx_ref(),
        [
            UpdateOperation(op=OpKind.ADD_TABLE, rows=[["K", "V"], ["a", "1"]]),
            UpdateOperation(op=OpKind.INSERT_IMAGE, image_base64=base64.b64encode(png_bytes()).decode()),
        ],
    )
    edited = tmp_path / "parts.docx"
    edited.write_bytes(result.data)
    document = Document(str(edited))
    assert len(document.tables) == 2
    assert document.tables[0].cell(0, 1).text == "정책 위반 처리"
    assert len(document.inline_shapes) == 1
    assert document.sections[0].header.paragraphs[0].text == "정책 문서 — 대외비"


# --------------------------------------------------------------------------- XLSX


def make_template_xlsx(path: Path) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Report"
    sheet["A1"], sheet["B1"] = "Month", "Units"
    sheet["A1"].font = Font(bold=True)
    sheet["A2"], sheet["B2"] = "Jan", 10
    sheet["A1"].fill = PatternFill("solid", fgColor="DDEBF7")
    workbook.save(str(path))
    return path


def test_xlsx_template_content_survives_generated_blocks(tmp_path):
    from app.knowledge.contracts import ContentBlock

    template = make_template_xlsx(tmp_path / "template.xlsx")
    data = xlsx_engine.create_xlsx(
        [ContentBlock(kind="heading", text="Q4 요약"), ContentBlock(kind="table", rows=[["K", "V"], ["a", 1]])],
        template=template,
    )
    produced = tmp_path / "produced.xlsx"
    produced.write_bytes(data)
    workbook = load_workbook(str(produced))
    sheet = workbook["Report"]
    assert sheet["A1"].value == "Month" and sheet["B1"].value == "Units"
    assert sheet["A2"].value == "Jan" and sheet["B2"].value == 10
    assert sheet["A1"].font.bold is True
    assert sheet["A1"].fill.fgColor.rgb.endswith("DDEBF7")
    assert sheet["A4"].value == "Q4 요약"  # appended below the template's last row
    assert sheet["A5"].value == "K" and sheet["B6"].value == 1


def test_xlsx_set_cell_keeps_number_format_and_skips_merged_targets(tmp_path):
    path = tmp_path / "merged.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Data"
    sheet["A2"] = 1234.5
    sheet["A2"].number_format = "#,##0.00"
    sheet.merge_cells("C2:D2")
    sheet["C2"] = "merged value"
    workbook.save(str(path))

    result = xlsx_engine.apply_xlsx(
        path, _xlsx_ref(),
        [
            UpdateOperation(op=OpKind.SET_CELL, sheet="Data", cell="A2", value=9999.5),
            UpdateOperation(op=OpKind.SET_CELL, sheet="Data", cell="D2", value="nope"),
            UpdateOperation(op=OpKind.SET_CELL, sheet="Data", cell="A3", value="after"),
        ],
    )
    assert len(result.applied) == 2
    assert any("merged_cell" in item for item in result.skipped)
    edited = tmp_path / "merged-edited.xlsx"
    edited.write_bytes(result.data)
    saved = load_workbook(str(edited))["Data"]
    assert saved["A2"].value == 9999.5
    assert saved["A2"].number_format == "#,##0.00"
    assert saved["C2"].value == "merged value"
    assert saved["A3"].value == "after"  # the batch continued after the skipped operation


def _add_cached_formula_value(path: Path, cell: str = "D3") -> None:
    """Give a formula cell a cached ``<v>`` the way Excel stores it (openpyxl cannot write it)."""

    with zipfile.ZipFile(path) as archive:
        items = {name: archive.read(name) for name in archive.namelist()}
    target = next(name for name in items if re.match(r"xl/worksheets/sheet\d+\.xml$", name))
    xml = items[target].decode("utf-8")
    pattern = re.compile(rf'(<c r="{cell}"[^>]*?)(/>|>(.*?)</c>)', re.S)

    def patch(match: re.Match) -> str:
        opening, body = match.group(1), match.group(3) or ""
        formula = re.search(r"<f>(.*?)</f>", body, re.S)
        if not formula:
            return match.group(0)
        opening = opening.replace(' t="str"', "")
        return f'{opening}><f>{formula.group(1)}</f><v>20</v></c>'

    items[target] = pattern.sub(patch, xml, count=1).encode("utf-8")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in items.items():
            archive.writestr(name, payload)


def test_xlsx_edit_reports_dropped_cached_formula_values(tmp_path):
    path = tmp_path / "formulas.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Data"
    sheet["D2"] = 10
    sheet["D3"] = "=D2*2"
    workbook.save(str(path))
    _add_cached_formula_value(path, "D3")
    assert load_workbook(str(path), data_only=True)["Data"]["D3"].value == 20

    result = xlsx_engine.apply_xlsx(
        path, _xlsx_ref(), [UpdateOperation(op=OpKind.SET_CELL, sheet="Data", cell="A1", value="note")]
    )
    assert any(item.startswith("cached_values_dropped:1") for item in result.warnings)
    edited = tmp_path / "formulas-edited.xlsx"
    edited.write_bytes(result.data)
    assert load_workbook(str(edited))["Data"]["D3"].value == "=D2*2"  # the formula itself survives


# --------------------------------------------------------------------------- PPTX


def make_deck(path: Path) -> Path:
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[1])
    slide.shapes.title.text = "정책 위반 보고"
    body = slide.placeholders[1].text_frame
    body.text = "정책 위반은 즉시 보고한다."
    run = body.paragraphs[0].runs[0]
    run.font.bold = True
    table_slide = presentation.slides.add_slide(presentation.slide_layouts[5])
    table_slide.shapes.title.text = "표"
    shape = table_slide.shapes.add_table(1, 2, 0, 0, 0, 0)
    shape.table.cell(0, 0).text = "구분"
    shape.table.cell(0, 1).text = "정책 위반 건수"
    notes = slide.notes_slide.notes_text_frame
    notes.text = "발표자 메모: 정책 위반 사례 강조"
    presentation.save(str(path))
    return path


def test_pptx_replace_covers_table_cells_and_notes_and_keeps_formatting(tmp_path):
    path = make_deck(tmp_path / "deck.pptx")
    result = pptx_engine.apply_pptx(
        path, _pptx_ref(),
        [UpdateOperation(op=OpKind.REPLACE_TEXT, find="정책 위반", replace="규정 위반", all_occurrences=True)],
    )
    edited = tmp_path / "deck-edited.pptx"
    edited.write_bytes(result.data)
    presentation = Presentation(str(edited))
    body = presentation.slides[0].placeholders[1].text_frame.paragraphs[0]
    assert body.text == "규정 위반은 즉시 보고한다."
    assert body.runs[0].font.bold is True
    table = next(shape for shape in presentation.slides[1].shapes if getattr(shape, "has_table", False))
    assert table.table.cell(0, 1).text == "규정 위반 건수"
    assert "규정 위반" in presentation.slides[0].notes_slide.notes_text_frame.text


def test_pptx_insert_image_rejects_out_of_range_slide(tmp_path):
    path = make_deck(tmp_path / "deck.pptx")
    from tests.knowledge_fixtures import png_bytes

    result = pptx_engine.apply_pptx(
        path, _pptx_ref(),
        [UpdateOperation(op=OpKind.INSERT_IMAGE, slide=9,
                         image_base64=base64.b64encode(png_bytes()).decode())],
    )
    assert not result.applied
    assert any("slide_out_of_range" in item for item in result.skipped)
