"""WO-R3.1 WO-02: each top-level heading gets its own slide; nothing is overwritten."""

import io

from pptx import Presentation

from app.knowledge.contracts import ContentBlock
from app.knowledge.engines.pptx_engine import create_pptx


def _titles_and_text(data):
    prs = Presentation(io.BytesIO(data))
    out = []
    for slide in prs.slides:
        title = slide.shapes.title.text if slide.shapes.title is not None else ""
        body = [s.text_frame.text for s in slide.shapes if s.has_text_frame and s != slide.shapes.title]
        out.append((title, [t for t in body if t]))
    return out


def test_two_headings_make_two_slides_without_overwriting():
    blocks = [ContentBlock(kind="heading", text="R3.1 개요"), ContentBlock(kind="paragraph", text="요약"),
              ContentBlock(kind="heading", text="다음 단계"), ContentBlock(kind="paragraph", text="R4")]
    assert _titles_and_text(create_pptx(blocks)) == [("R3.1 개요", ["요약"]), ("다음 단계", ["R4"])]


def test_subheadings_stay_on_the_slide_and_page_break_still_splits():
    blocks = [ContentBlock(kind="heading", text="결과"), ContentBlock(kind="heading", text="세부", level=2),
              ContentBlock(kind="paragraph", text="본문"), ContentBlock(kind="page_break"),
              ContentBlock(kind="paragraph", text="부록")]
    slides = _titles_and_text(create_pptx(blocks))
    assert slides[0] == ("결과", ["세부", "본문"]) and slides[1][1] == ["부록"] and len(slides) == 2


def test_xlsx_create_uses_the_requested_sheet_name():
    from openpyxl import load_workbook

    from app.knowledge.engines.xlsx_engine import create_xlsx

    data = create_xlsx([ContentBlock(kind="table", rows=[["분기", "매출"], ["Q1", 120]])], sheet_name="분기매출")
    sheet = load_workbook(io.BytesIO(data))["분기매출"]
    assert sheet["B2"].value == 120
