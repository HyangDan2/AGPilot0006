import hashlib
import json
import subprocess
import sys

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.documents import router
from app.config import settings
from app.core.database import DocumentRepository
from app.storage.store import DocumentStore

from conftest import TEST_SERVICE_TOKEN


def test_original_is_exact_after_restart_and_fails_closed():
    document_id = "doc_hf01"
    filename = "source.pdf"
    payload = b"%PDF-1.7\r\n\x00\xff" + "한글".encode()
    digest = hashlib.sha256(payload).hexdigest()
    original = DocumentStore(document_id).save_original(filename, payload)
    DocumentRepository.create_document(document_id, filename, digest, "pdf", "application/pdf",
                                       len(payload), owner_id="alice", tenant_id="tenant-a")
    child = '''
import hashlib, json, sys
from pathlib import Path
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.api.v1.documents import router
from app.config import settings
settings.DATABASE_PATH = Path(sys.argv[1])
settings.DOCUMENTS_DIR = Path(sys.argv[2])
settings.SERVICE_TOKEN = "test-only-agtools-service-token-0123456789"
app = FastAPI()
app.include_router(router)
with TestClient(app) as client:
    result = client.get("/documents/doc_hf01/original", headers={
        "Authorization": "Bearer " + settings.SERVICE_TOKEN,
        "X-Owner-Id": "alice", "X-Tenant-Id": "tenant-a",
    })
    print(json.dumps([result.status_code, hashlib.sha256(result.content).hexdigest(),
                      result.headers.get("X-Content-SHA256")]))
'''
    proc = subprocess.run([sys.executable, "-c", child, str(settings.DATABASE_PATH), str(settings.DOCUMENTS_DIR)],
                          capture_output=True, text=True, check=True)
    assert json.loads(proc.stdout) == [200, digest, digest]
    app = FastAPI()
    app.include_router(router)
    headers = {"Authorization": f"Bearer {TEST_SERVICE_TOKEN}", "X-Owner-Id": "alice", "X-Tenant-Id": "tenant-a"}
    url = f"/documents/{document_id}/original"
    with TestClient(app) as client:
        assert client.get(url, headers={**headers, "X-Owner-Id": "bob"}).status_code in (403, 404)
        assert client.get(url, headers={**headers, "X-Tenant-Id": "tenant-b"}).status_code in (403, 404)
        original.write_bytes(b"!" * len(payload))
        assert client.get(url, headers=headers).status_code == 409
        original.unlink()
        assert client.get(url, headers=headers).status_code == 404
