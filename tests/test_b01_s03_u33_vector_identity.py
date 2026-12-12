"""WO-B01-S03 U3.3 — AGTools D1: vector identity, no hash fallback into a semantic space,
query in the same space, DTA/Gateway connection, truncation recorded."""
import json

import httpx
import numpy as np
import pytest

from app.core.database import DocumentRepository, get_db_connection
from app.services import index_identity as ii
from app.services import semantic_index, vector_index
from app.services.vector_index import VectorIndexService
from app.storage.store import DocumentStore

DIGEST = "ac6da0dfba84a81fdbfbaf330198c33cd77c4cdfc53e8bc50eb581914a15621d"
TEMPLATE = "Instruct: Given a question, retrieve passages from the documents that answer it\nQuery:{query}"


def _doc(document_id, text="열 회수 환기 장치의 필터는 여섯 달에 한 번 교체한다."):
    DocumentRepository.create_document(document_id, "t.pdf", "hash-" + document_id, "pdf", "application/pdf", 10)
    DocumentStore(document_id).save_parsed_data({}, "", [{"chunk_id": f"{document_id}_c1", "content": text,
                                                         "source": {"type": "pdf", "page": 1}}])
    DocumentRepository.update_status(document_id, "completed")


def test_document_vectors_carry_identity_and_legacy_rows_are_not_adopted(monkeypatch):
    calls = []
    monkeypatch.setattr(vector_index, "remote_embed_batch", lambda *a, **k: calls.append(a) or None)
    monkeypatch.setattr(vector_index, "EMBEDDING_URL", "http://private/v1/embeddings")  # must not be used here
    _doc("doc_u33a")
    key, doc = vector_index.local_identity()
    with get_db_connection() as conn:
        vector_index._ensure_vector_table(conn)
        conn.execute("INSERT OR REPLACE INTO document_chunk_vectors(document_id, chunk_id, dim, vector, index_key) "
                     "VALUES (?,?,?,?,?)", ("doc_u33a", "doc_u33a_c1", 512, np.zeros(512, np.float32).tobytes(), ""))
    hits = VectorIndexService.search_vectors("doc_u33a", "환기 장치의 필터는 교체한다", limit=3)
    assert hits and hits[0][0] == "doc_u33a_c1"                        # rebuilt under the active key
    with get_db_connection() as conn:
        keys = {r[0] for r in conn.execute("SELECT index_key FROM document_chunk_vectors WHERE document_id='doc_u33a'")}
        row = conn.execute("SELECT fingerprint_sha256, canonical FROM agtools_index_identity WHERE index_key=?", (key,)).fetchone()
    assert keys == {key} and key.startswith("agtools-hash-512:512:fp-")
    assert row[0] == ii.fingerprint_sha(doc) and json.loads(row[1])["provider"]["semantic"] is False
    assert calls == []                                                 # no remote call, no space mixing


def test_hash_space_never_mixes_with_remote(monkeypatch):
    monkeypatch.setattr(vector_index, "EMBEDDING_URL", "http://private/v1/embeddings")
    monkeypatch.setattr(vector_index, "remote_embed_batch",
                        lambda *a, **k: [np.ones(512, np.float32) / np.sqrt(512)])
    q = vector_index.embed_query("필터")
    assert np.allclose(q, vector_index._signed_hash_embed("필터"))
    assert all(np.allclose(v, vector_index._signed_hash_embed(t)) for v, t in
               zip(vector_index.embed_texts(["a b", "c d"]), ["a b", "c d"]))


@pytest.fixture(autouse=True)
def _semantic_schema():
    with get_db_connection() as conn:
        semantic_index.init_schema(conn)


def _gateway(monkeypatch, profile, seen):
    monkeypatch.setattr(vector_index, "GATEWAY_URL", "http://127.0.0.1:18867")
    monkeypatch.setattr(vector_index, "GATEWAY_ROUTE", "provider-adapter")
    monkeypatch.setattr(vector_index, "GATEWAY_TOKEN", "tok-SECRET")
    monkeypatch.setattr(vector_index, "EMBEDDING_URL", "")
    vector_index._profile_cache.clear()

    def get(url, **kw):
        assert url.endswith("/internal/provider-adapter/embedding-profile")
        return httpx.Response(200, json=profile)

    def post(url, json=None, **kw):
        seen.append(json)
        return httpx.Response(200, json={"data": [{"index": i, "embedding": [0.6, 0.8]} for i in range(len(json["input"]))]},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(vector_index.httpx, "get", get)
    monkeypatch.setattr(vector_index.httpx, "post", post)


PROFILE = {"available": True, "state": "granted", "profile_id": "qwen-embedding", "model": "qwen3-embedding:0.6b",
           "dimensions": 1024, "semantic": True, "capability_source": "dta_embedding_route",
           "model_config_id": "qwen-embedding", "model_revision": DIGEST, "input_types": [], "query_template": TEMPLATE}


def test_gateway_connection_role_encoding_and_truncation(monkeypatch):
    seen = []
    _gateway(monkeypatch, PROFILE, seen)
    assert vector_index.connection() == "gateway" and semantic_index.managed() and semantic_index.configured()
    before = vector_index.stats["truncated_inputs"]
    vector_index.remote_embed_batch(["x" * 5000, "short"], timeout=5)
    assert seen[-1] == {"model": "qwen3-embedding:0.6b", "input": ["x" * 4000, "short"]}   # no input_type
    assert vector_index.stats["truncated_inputs"] == before + 1                             # recorded
    q = semantic_index.apply_query_template("필터 주기")
    assert q == TEMPLATE.replace("{query}", "필터 주기") and semantic_index.apply_query_template(q) == q
    vector_index.gateway_embed([q], timeout=5, role="query")
    assert "input_type" not in seen[-1]
    doc = semantic_index.identity_document()
    assert doc["provider"]["model_revision"] == DIGEST and doc["vector_space"]["query_prefix"] == TEMPLATE
    assert doc["chunking"]["preprocessing"]["embedding_max_input_chars"] == 4000
    assert "tok-SECRET" not in json.dumps(doc)
    status = semantic_index.status()
    assert status["connection"] == "gateway" and status["index_key"] == semantic_index.model_key()


def test_declared_roles_are_sent_and_template_is_not(monkeypatch):
    seen = []
    _gateway(monkeypatch, {**PROFILE, "input_types": ["query", "passage"], "query_template": None}, seen)
    assert semantic_index.apply_query_template("q") == "q"
    vector_index.remote_embed_batch(["p"], timeout=5)
    vector_index.gateway_embed(["q"], timeout=5, role="query")
    assert seen[0]["input_type"] == "passage" and seen[1]["input_type"] == "query"


def test_unknown_revision_is_not_a_persistent_semantic_index(monkeypatch):
    # HF01 WP-04: an unknown revision makes the identity process-local (epoch in the fingerprint):
    # the index is usable in this process but never proven, so never reused after a restart
    # (tests/test_b01_s03_hf01_unknown_revision.py). Legacy private endpoints keep "not configured".
    _gateway(monkeypatch, {**PROFILE, "model_revision": "REVISION_UNKNOWN"}, [])
    assert semantic_index.managed() and semantic_index.configured()
    assert "unverified_epoch" in semantic_index.identity_document()
    assert semantic_index.search("doc_any", "q", 5) == []
    monkeypatch.setattr(vector_index, "GATEWAY_URL", "")
    monkeypatch.setattr(vector_index, "EMBEDDING_URL", "http://private/v1/embeddings")
    monkeypatch.setattr(semantic_index, "MODEL_REVISION", "")
    assert semantic_index.managed() and not semantic_index.configured()


def test_semantic_key_follows_full_fingerprint_and_collision_fails_closed(monkeypatch):
    _gateway(monkeypatch, PROFILE, [])
    k1 = semantic_index.model_key()
    vector_index._profile_cache.clear()
    _gateway(monkeypatch, {**PROFILE, "query_template": None}, [])
    assert semantic_index.model_key() != k1                       # vector space change -> new key
    with get_db_connection() as conn:
        assert semantic_index._identity_ok(conn)
        conn.execute("UPDATE agtools_index_identity SET fingerprint_sha256=? WHERE index_key=?",
                     ("f" * 64, semantic_index.model_key()))
        assert not semantic_index._identity_ok(conn)
    monkeypatch.setattr(semantic_index, "read_settings", lambda conn: (True, 0.0))
    assert semantic_index.search("doc_any", "q", 5) == []


def test_failed_semantic_batch_writes_no_vectors(monkeypatch):
    _gateway(monkeypatch, PROFILE, [])
    monkeypatch.setattr(vector_index.httpx, "post", lambda *a, **k: httpx.Response(503, request=httpx.Request("POST", "http://x")))
    assert vector_index.remote_embed_batch(["a"], timeout=1) is None   # caller records failure; never hash
