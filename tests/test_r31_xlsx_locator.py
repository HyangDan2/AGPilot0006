"""WO-R3.1 WO-01: spreadsheet chunks carry a sheet/row locator, and uncached formulas stay formulas."""

from __future__ import annotations

from openpyxl import Workbook

from app.parsers.sheet_image_parsers import XLSXParser


def test_sheet_row_locator_and_formula_text(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.title = "분기매출"
    ws.append(["분기", "매출", "목표", "달성률"])
    for r, row in enumerate((["Q1", 120, 100], ["Q4", 180, 250]), start=2):
        ws.append([*row, f"=B{r}/C{r}"])  # never opened in Excel: no cached value
    second = wb.create_sheet("메모")
    second.append(["항목", "내용"])
    second.append(["결정", "Beta 배포"])
    path = tmp_path / "sales.xlsx"
    wb.save(path)

    result = XLSXParser().parse("doc_1", path, store=None)
    first = [c for c in result.chunks if c.source.sheet == "분기매출"][0]
    assert first.source.type == "xlsx" and first.source.page == 1
    assert (first.source.row_start, first.source.row_end) == (2, 3)
    assert "=B2/C2" in first.content and "=B3/C3" in first.content
    memo = [c for c in result.chunks if c.source.sheet == "메모"][0]
    assert memo.source.page == 2 and "Beta 배포" in memo.content
