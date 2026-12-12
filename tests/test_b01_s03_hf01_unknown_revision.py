"""WO-B01-S03-HF01 WP-04 — unknown model revision safety across a restart (AGTools attachments).

A restart is simulated as it happens: a new process epoch and an empty in-memory authorisation set
over the same persistent database."""
import uuid

import pytest

from app.core.database import get_db_connection
from app.services import semantic_index, vector_index
from tests.test_b01_s03_u33_vector_identity import PROFILE, _doc, _gateway

UNKNOWN = {**PROFILE, "model_revision": "REVISION_UNKNOWN", "model": "vendor/embed-8b",
           "input_types": ["query", "passage"], "query_template": None, "capability_source": None,
           "model_config_id": "custom/x"}


@pytest.fixture(autouse=True)
def _schema(monkeypatch):
    with get_db_connection() as conn:
        semantic_index.init_schema(conn)
    semantic_index.set_paused(False)
    monkeypatch.setattr(semantic_index, "read_settings", lambda conn: (True, 0.0))
    monkeypatch.setattr(semantic_index, "quiet_hours", lambda: True)
    monkeypatch.setattr(semantic_index, "_REINDEX_AUTHORIZED", set())


def _drain():
    # the test database is shared: other documents may fail and be deferred; drain until idle
    idle = 0
    for _ in range(300):
        idle = 0 if semantic_index.index_next_batch() else idle + 1
        if idle >= 5:
            return
    raise AssertionError("indexer never became idle")


def _restart(monkeypatch):
    monkeypatch.setattr(semantic_index, "_PROCESS_EPOCH", uuid.uuid4().hex)
    monkeypatch.setattr(semantic_index, "_REINDEX_AUTHORIZED", set())
    vector_index._profile_cache.clear()


def _state(document_id):
    with get_db_connection() as conn:
        return conn.execute("SELECT next_offset, reason FROM semantic_documents WHERE document_id=? AND model_key=?",
                            (document_id, semantic_index.model_key())).fetchone()


def test_unknown_revision_restart_needs_explicit_reindex_and_never_loops(monkeypatch):
    seen = []
    _gateway(monkeypatch, UNKNOWN, seen)
    _doc("doc_hf01_a")
    _drain()
    assert tuple(_state("doc_hf01_a")) == (-1, "")
    assert all(s.get("input_type") == "passage" for s in seen) and seen
    first = semantic_index.model_key()
    assert semantic_index.search("doc_hf01_a", "필터", 3)
    assert seen[-1]["input_type"] == "query"
    assert semantic_index.status()["index_state"] == "active"

    # ---- restart: identity unprovable -> no reuse, no automatic re-embedding, keyword path only
    _restart(monkeypatch)
    seen.clear()
    assert semantic_index.model_key() != first
    st = semantic_index.status()
    assert st["index_state"] == "reindex_required" and st["reindex_reason"] == "revision_unknown_restart"
    for _ in range(3):
        assert semantic_index.index_next_batch() is False
    assert semantic_index.search("doc_hf01_a", "필터", 3) == []      # caller degrades to keyword
    assert seen == []                                                   # 0 provider calls after restart
    with get_db_connection() as conn:                                   # previous index kept, not purged
        assert conn.execute("SELECT 1 FROM semantic_documents WHERE model_key=?", (first,)).fetchone()

    # ---- explicit reindex request rebuilds once
    assert semantic_index.request_reindex()["index_state"] == "active"
    _drain()
    assert seen and tuple(_state("doc_hf01_a")) == (-1, "")
    n = len(seen)
    assert semantic_index.index_next_batch() is False and len(seen) == n
    assert semantic_index.search("doc_hf01_a", "필터", 3)

    # ---- the next restart blocks again (no loop)
    _restart(monkeypatch)
    seen.clear()
    assert semantic_index.status()["index_state"] == "reindex_required"
    assert semantic_index.index_next_batch() is False and seen == []


def test_known_revision_index_is_reused_after_restart(monkeypatch):
    seen = []
    _gateway(monkeypatch, PROFILE, seen)
    _doc("doc_hf01_b")
    _drain()
    key = semantic_index.model_key()
    _restart(monkeypatch)
    seen.clear()
    assert semantic_index.model_key() == key and semantic_index.status()["index_state"] == "active"
    assert semantic_index.index_next_batch() is False and seen == []
    assert semantic_index.search("doc_hf01_b", "필터", 3) and len(seen) == 1     # only the query


def test_reindex_endpoint_is_admin_only_and_explicit(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    _gateway(monkeypatch, UNKNOWN, [])
    from tests.test_search_engine import ADMIN_HEADERS, AUTH_HEADERS
    client = TestClient(app)
    url = "/api/v1/settings/embeddings/reindex"
    assert client.post(url, headers=AUTH_HEADERS).status_code == 403          # not an administrator
    monkeypatch.setattr(semantic_index, "_PROCESS_EPOCH", uuid.uuid4().hex)
    body = client.post(url, headers=ADMIN_HEADERS)
    assert body.status_code == 200 and body.json()["index_state"] == "active"
    assert semantic_index.model_key() in semantic_index._REINDEX_AUTHORIZED


def test_gateway_embeddings_shape_is_accepted(monkeypatch):
    """The shared Gateway answers {"embeddings": [...]} (its normalised shape); the DTA answers data[]."""
    import httpx
    _gateway(monkeypatch, UNKNOWN, [])
    sent = []

    def post(url, json=None, **kw):
        sent.append(json)
        return httpx.Response(200, json={"embeddings": [[3.0, 4.0] for _ in json["input"]], "dimension": 2},
                              request=httpx.Request("POST", url))
    monkeypatch.setattr(vector_index.httpx, "post", post)
    out = vector_index.remote_embed_batch(["a", "b"], timeout=5)
    assert out is not None and len(out) == 2 and abs(float(out[0][0]) - 0.6) < 1e-6
    assert sent[-1]["input_type"] == "passage"
    monkeypatch.setattr(vector_index.httpx, "post", lambda url, json=None, **kw: httpx.Response(
        200, json={"embeddings": [[1.0, 0.0]]}, request=httpx.Request("POST", url)))
    assert vector_index.remote_embed_batch(["a", "b"], timeout=5) is None      # count mismatch -> failure
