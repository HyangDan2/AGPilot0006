"""WO-B01-S02 FIX-01 / FIX-02: physical delete of a legacy document and its races with parsing."""

import io
import os
import stat

import pymupdf as fitz
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.core.database import DocumentRepository, JobRepository, get_db_connection
from app.core.job_manager import JobManager
from app.main import app
from app.services.parser_service import DocumentService
from app.storage.store import DocumentStore


def _client(tenant: str = "s02_tenant", owner: str = "s02_owner") -> TestClient:
    return TestClient(app, headers={
        "Authorization": f"Bearer {settings.SERVICE_TOKEN}", "X-Tenant-Id": tenant, "X-Owner-Id": owner,
    })


def _pdf(text: str) -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((50, 72), text)
    buf = io.BytesIO()
    doc.save(buf)
    doc.close()
    return buf.getvalue()


def _upload(client: TestClient, text: str = "S02 physical delete fixture", data: bytes = None) -> str:
    res = client.post("/api/v1/documents", files={"file": ("fixture.pdf", data or _pdf(text), "application/pdf")})
    assert res.status_code == 202, res.text
    doc_id = res.json()["document_id"]
    assert client.get(f"/api/v1/documents/{doc_id}/status").json()["status"] == "completed"
    return doc_id


def _counts(doc_id: str) -> dict:
    return DocumentRepository.owned_row_counts(doc_id)


def test_delete_completed_document_removes_every_owned_item():
    client = _client()
    doc_id = _upload(client)
    assert DocumentStore(doc_id).doc_dir.exists()
    assert _counts(doc_id)["document_chunks_fts"] > 0

    res = client.delete(f"/api/v1/documents/{doc_id}")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "deleted"
    assert body["verification"]["complete"] is True
    assert body["verification"]["directory_removed"] is True
    assert all(value == 0 for value in body["verification"]["rows"].values())
    # verified independently of the response
    assert not DocumentStore(doc_id).doc_dir.exists()
    assert all(value == 0 for value in _counts(doc_id).values())
    tombstone = DocumentRepository.get_document(doc_id)
    assert tombstone["status"] == "deleted" and tombstone["filename"] == "" and tombstone["file_hash"] == ""
    for view in ("", "/status", "/outline", "/text", "/chunks"):
        assert client.get(f"/api/v1/documents/{doc_id}{view}").status_code == 404
    assert client.post(f"/api/v1/documents/{doc_id}/search", json={"query": "fixture"}).status_code == 404


def test_repeated_delete_reverifies_and_stays_deleted():
    client = _client()
    doc_id = _upload(client)
    assert client.delete(f"/api/v1/documents/{doc_id}").status_code == 200
    again = client.delete(f"/api/v1/documents/{doc_id}")
    assert again.status_code == 200 and again.json()["verification"]["complete"] is True
    assert DocumentRepository.get_document(doc_id)["status"] == "deleted"


def test_delete_requires_same_tenant_and_owner():
    owner = _client()
    doc_id = _upload(owner)
    assert _client(tenant="other_tenant").delete(f"/api/v1/documents/{doc_id}").status_code == 404
    assert _client(owner="other_owner").delete(f"/api/v1/documents/{doc_id}").status_code == 404
    assert owner.get(f"/api/v1/documents/{doc_id}/status").status_code == 200
    assert DocumentStore(doc_id).doc_dir.exists()


def test_failed_storage_keeps_tombstone_and_retry_completes(monkeypatch):
    client = _client()
    doc_id = _upload(client)
    real_purge = DocumentStore.purge
    calls = {"n": 0}

    def flaky_purge(self):
        calls["n"] += 1
        if calls["n"] == 1:
            # partial delete: the parsed tree goes, then storage refuses
            (self.parsed_dir / "document.json").unlink()
            raise PermissionError("simulated storage refusal")
        return real_purge(self)

    monkeypatch.setattr(DocumentStore, "purge", flaky_purge)
    first = client.delete(f"/api/v1/documents/{doc_id}")
    assert first.status_code == 500
    assert first.json()["status"] == "delete_failed" and first.json()["retryable"] is True
    assert first.json()["verification"]["complete"] is False
    assert DocumentRepository.get_document(doc_id)["status"] == "deleting"
    assert client.get(f"/api/v1/documents/{doc_id}/text").status_code == 404  # access already revoked

    second = client.delete(f"/api/v1/documents/{doc_id}")
    assert second.status_code == 200 and second.json()["verification"]["complete"] is True
    assert not DocumentStore(doc_id).doc_dir.exists()


def test_read_only_files_are_still_removed():
    client = _client()
    doc_id = _upload(client)
    original = DocumentStore(doc_id).get_original_path()
    os.chmod(original, stat.S_IREAD)
    assert client.delete(f"/api/v1/documents/{doc_id}").status_code == 200
    assert not DocumentStore(doc_id).doc_dir.exists()


def test_cache_clone_and_source_are_deleted_independently():
    client = _client()
    data = _pdf("Same bytes for the cache")
    source = _upload(client, data=data)
    clone_res = client.post("/api/v1/documents", files={"file": ("again.pdf", data, "application/pdf")})
    clone = clone_res.json()["document_id"]
    assert "cache" in clone_res.json()["message"].lower() and clone != source

    assert client.delete(f"/api/v1/documents/{clone}").status_code == 200
    assert DocumentStore(source).doc_dir.exists() and _counts(source)["document_chunks_fts"] > 0
    assert client.get(f"/api/v1/documents/{source}/text").status_code == 200

    third_res = client.post("/api/v1/documents", files={"file": ("third.pdf", data, "application/pdf")})
    assert "cache" in third_res.json()["message"].lower()  # cloned from the still-live source
    third = third_res.json()["document_id"]
    assert client.delete(f"/api/v1/documents/{source}").status_code == 200
    assert DocumentStore(third).doc_dir.exists() and client.get(f"/api/v1/documents/{third}/text").status_code == 200


def test_semantic_rows_of_the_document_are_removed():
    client = _client()
    doc_id = _upload(client)
    other = _upload(client, "Another document keeps its rows")
    from app.services import semantic_index
    with get_db_connection() as conn:
        semantic_index.init_schema(conn)
        for target in (doc_id, other):
            conn.execute("INSERT INTO semantic_vectors VALUES (?, ?, ?)", (target, "c1", b"\x00"))
            conn.execute("INSERT INTO semantic_documents (document_id, document_version, model_key, dimension) VALUES (?, 'v', 'm', 1)", (target,))
        conn.commit()
    assert client.delete(f"/api/v1/documents/{doc_id}").status_code == 200
    assert _counts(doc_id)["semantic_vectors"] == 0 and _counts(doc_id)["semantic_documents"] == 0
    assert _counts(other)["semantic_vectors"] == 1 and _counts(other)["semantic_documents"] == 1


# ------------------------------------------------------------------ FIX-02 concurrency

def _queued_document(doc_id: str, text: str = "Queued document") -> None:
    data = _pdf(text)
    DocumentStore(doc_id).save_original("queued.pdf", data)
    DocumentRepository.create_document(
        document_id=doc_id, filename="queued.pdf", file_hash="h-" + doc_id, doc_type="pdf",
        mime_type="application/pdf", file_size=len(data), owner_id="s02_owner", tenant_id="s02_tenant",
    )


def test_delete_while_job_active_is_pending_until_the_worker_ends():
    client = _client()
    doc_id = "doc_s02active01"
    _queued_document(doc_id)
    JobRepository.create_job("job_s02active01", doc_id)
    JobRepository.mark_started("job_s02active01")

    pending = client.delete(f"/api/v1/documents/{doc_id}")
    assert pending.status_code == 202
    assert pending.json()["status"] == "delete_pending" and pending.json()["reason"] == "parse_in_progress"
    assert client.get(f"/api/v1/documents/{doc_id}/status").status_code == 404

    # the worker ends: it sees the tombstone and writes nothing
    DocumentService.process_document(doc_id)
    JobRepository.mark_completed("job_s02active01")
    assert DocumentRepository.get_document(doc_id)["status"] == "deleting"

    done = client.delete(f"/api/v1/documents/{doc_id}")
    assert done.status_code == 200 and done.json()["verification"]["complete"] is True
    assert not DocumentStore(doc_id).doc_dir.exists()


def test_delete_during_parse_is_purged_by_the_worker(monkeypatch):
    client = _client()
    doc_id = "doc_s02midparse"
    _queued_document(doc_id, "Deleted while parsing")
    from app.parsers.dispatcher import ParserDispatcher

    real_get_parser = ParserDispatcher.get_parser

    class DeletingParser:
        def __init__(self, inner):
            self.inner = inner

        def parse(self, document_id, path, store):
            result = self.inner.parse(document_id, path, store)
            DocumentRepository.mark_deleting(document_id)  # the delete lands mid-parse
            return result

    monkeypatch.setattr(ParserDispatcher, "get_parser", staticmethod(lambda doc_type: DeletingParser(real_get_parser(doc_type))))
    DocumentService.process_document(doc_id)
    # the worker lost the race: nothing it wrote survives and the tombstone is untouched
    assert DocumentRepository.get_document(doc_id)["status"] == "deleting"
    assert not DocumentStore(doc_id).doc_dir.exists()
    assert all(value == 0 for value in _counts(doc_id).values())
    assert client.delete(f"/api/v1/documents/{doc_id}").status_code == 200


def test_delete_before_job_starts_prevents_any_regeneration():
    client = _client()
    doc_id = "doc_s02beforejob"
    _queued_document(doc_id)
    assert client.delete(f"/api/v1/documents/{doc_id}").status_code == 200
    JobManager.run_job(doc_id, DocumentService.process_document)
    assert not DocumentStore(doc_id).doc_dir.exists()
    assert all(value == 0 for value in _counts(doc_id).values())  # no job row left behind
    assert DocumentRepository.get_document(doc_id)["status"] == "deleted"


def test_failure_and_timeout_paths_never_overwrite_a_tombstone():
    doc_id = "doc_s02tomb"
    _queued_document(doc_id)
    DocumentRepository.mark_deleting(doc_id)
    assert DocumentRepository.update_status(doc_id, status="failed", error_message="timeout") is False
    assert DocumentRepository.update_status(doc_id, status="completed") is False
    assert DocumentRepository.get_document(doc_id)["status"] == "deleting"


def test_cache_source_deleted_during_clone_forces_a_fresh_parse(monkeypatch):
    client = _client()
    data = _pdf("Clone race source")
    source = _upload(client, data=data)
    real_clone = DocumentStore.clone_from
    calls = []

    def clone_then_lose_source(self, source_store):
        ok = real_clone(self, source_store)
        calls.append(source_store.document_id)
        DocumentRepository.mark_deleting(source_store.document_id)
        return ok

    monkeypatch.setattr(DocumentStore, "clone_from", clone_then_lose_source)
    res = client.post("/api/v1/documents", files={"file": ("race.pdf", data, "application/pdf")})
    assert res.status_code == 202
    assert calls == [source]  # the cache path was really taken
    assert "cache" not in res.json()["message"].lower()  # not served from the vanished source
    new_id = res.json()["document_id"]
    assert client.get(f"/api/v1/documents/{new_id}/status").json()["status"] == "completed"
