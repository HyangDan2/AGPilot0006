"""R21 FIX-06: AGTools answers the three R3 office capabilities in the R3 envelope.

The bodies here are exactly what ``RuntimeOfficeAdapter._call`` sends, and the responses are
read the way the adapter reads them (``capability`` echo, ``ok``, ``data``), with ownership
enforced from the caller identity rather than the body.
"""

from __future__ import annotations

import io

import pytest
from docx import Document
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import Workbook
from pptx import Presentation

from app.api.v1.r3_office import router as r3_office_router
from app.api.v1.tool_manifest import router as tool_manifest_router
from app.knowledge.contracts import CreateRequest, format_family
from app.knowledge.engines import docx_engine, pptx_engine, xlsx_engine
from app.knowledge.service import KnowledgeService

OWNER = "owner_r3"


@pytest.fixture()
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("HD2_KNOWLEDGE_DIR", str(tmp_path / "knowledge"))
    import importlib

    from app import config as app_config

    importlib.reload(app_config)
    from app.knowledge import service as service_module

    app_config.settings.KNOWLEDGE_DIR = tmp_path / "knowledge"
    (tmp_path / "knowledge").mkdir(parents=True, exist_ok=True)
    return KnowledgeService()


@pytest.fixture()
def client(service):
    app = FastAPI()
    app.include_router(r3_office_router, prefix="/api/v1")
    app.include_router(tool_manifest_router, prefix="/api/v1")
    from app.api.v1 import knowledge as knowledge_api

    knowledge_api._SERVICES.clear()
    knowledge_api._SERVICES[str(service.store.root)] = service
    return TestClient(
        app,
        headers={
            "Authorization": "Bearer test-only-agtools-service-token-0123456789",
            "X-HD2Lab-User": OWNER,
            "X-HD2Lab-Tenant": "default_tenant",
        },
    )


def _create(service, blocks, mime, name, metadata=None):
    return service.create(
        CreateRequest(name=name, mime_type=mime, blocks=blocks, metadata=metadata or {"owner_id": OWNER, "tenant_id": "default_tenant"})
    )


def test_manifest_lists_the_three_office_capabilities(client):
    body = client.get("/api/v1/tools/manifest").json()
    assert body["provider"] == "agtools"
    tools_by_name = {item["name"]: item for item in body["tools"]}
    assert {"office.xlsx.analyze", "office.docx.compare", "office.pptx.generate"} <= set(tools_by_name)
    assert tools_by_name["office.xlsx.analyze"]["endpoint"]["path"] == "/api/v1/xlsx/analyze"
    assert client.get("/api/v1/r3/office/capabilities").status_code == 404


def test_xlsx_analyze_returns_real_statistics(client, service):
    from app.knowledge.contracts import ContentBlock

    created = _create(
        service,
        [ContentBlock(kind="table", rows=[["Region", "Sales"], ["KR", 1200], ["JP", 900], ["US", 1500]])],
        xlsx_engine.XLSX_MIME,
        "sales.xlsx",
        metadata={"owner_id": OWNER, "tenant_id": "default_tenant", "title": "sales"},
    )
    response = client.post("/api/v1/xlsx/analyze", json={
        "capability": "office.xlsx.analyze",
        "params": {"file_ref": created.document.document_id, "operations": ["summary"]},
    })
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["capability"] == "office.xlsx.analyze" and payload["ok"] is True
    data = payload["data"]
    assert data["row_count"] == 3
    assert data["columns"][:2] == ["Region", "Sales"]
    assert data["stats"]["Sales"]["sum"] == 3600.0
    assert data["stats"]["Sales"]["count"] == 3
    assert data["stats"]["Sales"]["max"] == 1500.0
    assert data["empty"] is False


def test_xlsx_analyze_rejects_another_owners_document(client, service):
    from app.knowledge.contracts import ContentBlock

    created = _create(
        service, [ContentBlock(kind="table", rows=[["a"], [1]])], xlsx_engine.XLSX_MIME, "mine.xlsx",
        metadata={"owner_id": "someone_else", "tenant_id": "default_tenant"},
    )
    response = client.post("/api/v1/xlsx/analyze", json={"file_ref": created.document.document_id})
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "document_not_found"


def test_docx_compare_reports_added_and_removed(client, service):
    from app.knowledge.contracts import ContentBlock

    base = _create(service, [ContentBlock(kind="paragraph", text="정책 A 조항"), ContentBlock(kind="paragraph", text="공통 조항")],
                   docx_engine.DOCX_MIME, "base.docx")
    target = _create(service, [ContentBlock(kind="paragraph", text="정책 A 개정 조항"), ContentBlock(kind="paragraph", text="공통 조항")],
                     docx_engine.DOCX_MIME, "target.docx")
    response = client.post("/api/v1/docx/compare", json={
        "capability": "office.docx.compare",
        "params": {"base_ref": base.document.document_id, "target_ref": target.document.document_id, "granularity": "paragraph"},
    })
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["added"] == ["정책 A 개정 조항"]
    assert data["removed"] == ["정책 A 조항"]
    assert data["changed"] is True
    assert 0 <= data["similarity"] <= 1


def test_pptx_generate_creates_a_real_deck(client, service):
    response = client.post("/api/v1/pptx/generate", json={
        "capability": "office.pptx.generate",
        "params": {
            "title": "분기 보고",
            "slides": [
                {"title": "요약", "bullets": ["매출 증가", "비용 안정"]},
                {"title": "표", "table": [["항목", "값"], ["매출", "1200"]]},
            ],
        },
    })
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["slide_count"] == 2 and data["title"] == "분기 보고"
    assert data["document_id"].startswith("kd_")
    stored, ref = service.store.read_bytes(data["document_id"])
    assert format_family(ref.mime_type) is format_family(pptx_engine.PPTX_MIME)
    presentation = Presentation(io.BytesIO(stored))
    assert len(presentation.slides) >= 2


def test_capability_echo_mismatch_and_missing_parameters_are_rejected(client):
    mismatch = client.post("/api/v1/docx/compare", json={
        "capability": "office.xlsx.analyze", "params": {"base_ref": "a", "target_ref": "b"},
    })
    assert mismatch.status_code == 422
    assert mismatch.json()["detail"]["code"] == "unknown_capability"
    missing = client.post("/api/v1/xlsx/analyze", json={"capability": "office.xlsx.analyze", "params": {}})
    assert missing.status_code == 422
    assert missing.json()["detail"]["code"] == "missing_parameter"
