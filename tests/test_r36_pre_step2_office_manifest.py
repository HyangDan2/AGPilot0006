"""WO-R36-PRE STEP 2 — AGTools Unified Manifest & Workspace-Backed Office Capability Tests."""
from __future__ import annotations

import base64
import io
import zipfile

from docx import Document
from openpyxl import Workbook

from app.api.v1.r3_office import docx_compare, pptx_generate, xlsx_analyze
from app.api.v1.tool_manifest import build_manifest
from app.core.auth import CallerContext


def _caller() -> CallerContext:
    return CallerContext(
        caller_id="test-agcore",
        owner_id="user-step2",
        tenant_id="tenant-step2",
        access_scope="user",
    )


def _make_xlsx_b64() -> str:
    wb = Workbook()
    ws = wb.active
    ws.title = "Q4"
    ws.append(["Region", "Revenue", "Units"])
    ws.append(["APAC", 120, 10])
    ws.append(["EMEA", 180, 15])
    ws.append(["AMER", 300, 25])
    buf = io.BytesIO()
    wb.save(buf)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _make_docx_b64(paragraphs: list[str]) -> str:
    doc = Document()
    for p in paragraphs:
        doc.add_paragraph(p)
    buf = io.BytesIO()
    doc.save(buf)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_unified_manifest_includes_r3_office_capabilities() -> None:
    manifest = build_manifest(include_disabled=False)
    names = {t["name"] for t in manifest["tools"]}
    assert "office.xlsx.analyze" in names
    assert "office.docx.compare" in names
    assert "office.pptx.generate" in names
    pptx = next(t for t in manifest["tools"] if t["name"] == "office.pptx.generate")
    assert pptx["side_effect"] == "write"
    assert pptx["endpoint"]["path"] == "/api/v1/pptx/generate"
    assert "output_path" in pptx["input_schema"]["properties"]


def test_xlsx_analyze_inline_workspace_bytes() -> None:
    res = xlsx_analyze(
        payload={
            "capability": "office.xlsx.analyze",
            "params": {
                "file_ref": "data/q4.xlsx",
                "file_content_base64": _make_xlsx_b64(),
                "operations": ["summary"],
            },
        },
        caller=_caller(),
    )
    assert res["ok"] is True
    assert res["capability"] == "office.xlsx.analyze"
    stats = res["data"]["stats"]
    assert stats["Revenue"]["sum"] == 600.0
    assert stats["Revenue"]["avg"] == 200.0
    assert stats["Units"]["count"] == 3


def test_docx_compare_inline_workspace_bytes() -> None:
    res = docx_compare(
        payload={
            "capability": "office.docx.compare",
            "params": {
                "base_ref": "docs/v1.docx",
                "target_ref": "docs/v2.docx",
                "base_content_base64": _make_docx_b64(["Intro paragraph", "Old clause A"]),
                "target_content_base64": _make_docx_b64(["Intro paragraph", "New clause B"]),
            },
        },
        caller=_caller(),
    )
    assert res["ok"] is True
    assert res["capability"] == "office.docx.compare"
    assert res["data"]["changed"] is True
    assert "New clause B" in res["data"]["added"]
    assert "Old clause A" in res["data"]["removed"]


def test_pptx_generate_returns_ooxml_base64_and_output_path() -> None:
    res = pptx_generate(
        payload={
            "capability": "office.pptx.generate",
            "params": {
                "title": "Q4 Roadmap",
                "output_path": "decks/roadmap.pptx",
                "slides": [
                    {"title": "Overview", "bullets": ["Milestone 1", "Milestone 2"]},
                    {"title": "Next Steps", "bullets": ["Ship Step 2"]},
                ],
            },
        },
        caller=_caller(),
    )
    assert res["ok"] is True
    data = res["data"]
    assert data["output_path"] == "decks/roadmap.pptx"
    assert data["bytes"] > 0
    raw = base64.b64decode(data["content_base64"])
    with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
        names = set(zf.namelist())
        assert "[Content_Types].xml" in names
        assert "ppt/presentation.xml" in names
