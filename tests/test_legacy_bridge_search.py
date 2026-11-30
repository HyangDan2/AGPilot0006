"""WO-INT-03 FIX-01 / QP-15: uploads in the legacy store are found by dk/v1 search, per owner."""

from __future__ import annotations

import io

import pymupdf as fitz
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.services.parser_service import DocumentService

TOKEN = {"Authorization": f"Bearer {settings.SERVICE_TOKEN}"}


def _caller(owner: str, tenant: str) -> dict:
    return {**TOKEN, "X-Owner-Id": owner, "X-Tenant-Id": tenant, "X-Access-Scope": "private"}


def _pdf(text: str) -> bytes:
    doc = fitz.open()
    doc.new_page().insert_text((50, 72), text)
    buf = io.BytesIO()
    doc.save(buf)
    doc.close()
    return buf.getvalue()


def _upload_and_parse(client: TestClient, headers: dict, name: str, text: str) -> str:
    response = client.post("/api/v1/documents", headers=headers, files={"file": (name, _pdf(text), "application/pdf")})
    assert response.status_code == 202, response.text
    document_id = response.json()["document_id"]
    if response.json()["status"] != "completed":
        DocumentService.process_document(document_id)  # TestClient runs background tasks, this is idempotent
    status = client.get(f"/api/v1/documents/{document_id}/status", headers=headers).json()["status"]
    assert status == "completed"
    return document_id


def _search(client: TestClient, headers: dict, query: str) -> dict:
    response = client.post("/api/v1/knowledge/search", headers=headers, json={"query": query, "mode": "keyword"})
    assert response.status_code == 200, response.text
    return response.json()


def test_own_upload_is_found_with_page_locator_and_citation():
    client = TestClient(app)
    owner = _caller("alice", "conv-tenant-a")
    document_id = _upload_and_parse(client, owner, "attach.pdf", "session_searchable_token_77 appears here")

    body = _search(client, owner, "session_searchable_token_77")

    assert body["total_matches"] >= 1
    hit = body["results"][0]
    assert hit["document"]["document_id"] == document_id
    assert hit["document"]["metadata"]["source"] == "documents"
    assert hit["document"]["metadata"]["tenant_id"] == "conv-tenant-a"
    assert hit["locator"]["page"] == 1
    assert hit["citation"]["citation_id"].startswith("cit_")


def test_other_owner_and_other_tenant_see_nothing():
    client = TestClient(app)
    _upload_and_parse(client, _caller("alice", "conv-tenant-b"), "private.pdf", "private_token_q15_isolation")

    assert _search(client, _caller("mallory", "conv-tenant-b"), "private_token_q15_isolation")["total_matches"] == 0
    assert _search(client, _caller("alice", "conv-tenant-other"), "private_token_q15_isolation")["total_matches"] == 0


def test_document_id_filter_limits_the_bridge():
    client = TestClient(app)
    owner = _caller("bob", "conv-tenant-c")
    first = _upload_and_parse(client, owner, "one.pdf", "shared_term_filter one")
    _upload_and_parse(client, owner, "two.pdf", "shared_term_filter two")

    response = client.post(
        "/api/v1/knowledge/search",
        headers=owner,
        json={"query": "shared_term_filter", "mode": "keyword", "filters": {"document_ids": [first]}},
    )
    ids = {hit["document"]["document_id"] for hit in response.json()["results"]}
    assert ids == {first}
