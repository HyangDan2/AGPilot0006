"""Lightweight persistent Vector DB & Hybrid RAG embedding index on SQLite + NumPy."""
import hashlib
import os
import re
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

import httpx
import numpy as np

from app.core.database import get_db_connection
from app.storage.store import DocumentStore

DEFAULT_VECTOR_DIM = 512
EMBEDDING_URL = os.environ.get("AGTOOLS_EMBEDDING_URL", "").strip()
EMBEDDING_MODEL = os.environ.get("AGTOOLS_EMBEDDING_MODEL", "text-embedding-3-small").strip()
EMBEDDING_API_KEY = os.environ.get("AGTOOLS_EMBEDDING_API_KEY", "").strip()
OLLAMA_NUM_GPU = os.getenv("AGTOOLS_EMBEDDING_OLLAMA_NUM_GPU", "").strip()
# WO-B01-S03 U3.3: the semantic index uses the same embedding connection as the workspace —
# the DTA embedding route on Desktop, the AI Gateway on the server — through its embedding profile.
GATEWAY_URL = os.environ.get("AGTOOLS_EMBEDDING_GATEWAY_URL", "").strip().rstrip("/")
GATEWAY_ROUTE = os.environ.get("AGTOOLS_EMBEDDING_GATEWAY_ROUTE", "").strip().strip("/")
GATEWAY_TOKEN = os.environ.get("AGTOOLS_EMBEDDING_GATEWAY_TOKEN", "").strip()
MAX_INPUT_CHARS = 4000  # recorded in the fingerprint (preprocessing) and counted, never silent
HASH_REVISION = "agtools-signed-hash-v1"
stats = {"truncated_inputs": 0}
_profile_cache: Dict[str, Any] = {}


def gateway_profile(refresh: bool = False) -> Optional[Dict[str, Any]]:
    """The embedding profile of the configured DTA/Gateway route (None if not configured/available)."""
    if not (GATEWAY_URL and GATEWAY_ROUTE):
        return None
    if _profile_cache and not refresh:
        return _profile_cache.get("profile")
    try:
        resp = httpx.get(f"{GATEWAY_URL}/internal/{GATEWAY_ROUTE}/embedding-profile",
                         headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"} if GATEWAY_TOKEN else {},
                         timeout=5.0, trust_env=False)
        profile = resp.json() if resp.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        profile = None
    profile = profile if isinstance(profile, dict) and profile.get("available") and profile.get("model") else None
    if profile is not None:
        _profile_cache["profile"] = profile
    return profile


def connection() -> Optional[str]:
    if GATEWAY_URL and GATEWAY_ROUTE:
        return "gateway"
    if EMBEDDING_URL:
        return "legacy_private_endpoint"
    return None


def _bounded(texts: List[str]) -> List[str]:
    over = sum(1 for t in texts if len(t) > MAX_INPUT_CHARS)
    if over:
        stats["truncated_inputs"] += over
    return [t[:MAX_INPUT_CHARS] for t in texts]


def gateway_embed(texts: List[str], timeout: float, role: str) -> Optional[List[np.ndarray]]:
    profile = gateway_profile()
    if profile is None:
        return None
    body: Dict[str, Any] = {"model": profile["model"], "input": _bounded(texts)}
    if role in (profile.get("input_types") or []):
        body["input_type"] = role  # declared by the profile only; a refusal is final (no strip-and-retry)
    try:
        resp = httpx.post(f"{GATEWAY_URL}/internal/{GATEWAY_ROUTE}/embeddings", json=body,
                          headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"} if GATEWAY_TOKEN else {},
                          timeout=timeout, trust_env=False)
        resp.raise_for_status()
        payload = resp.json()
        # HF01: the Gateway normalises to ``embeddings`` (ordered list); the DTA serves ``data[]``
        if isinstance(payload.get("embeddings"), list):
            vectors = payload["embeddings"]
            return _normalized(vectors) if len(vectors) == len(texts) else None
        items = sorted(payload["data"], key=lambda item: item["index"])
    except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError):
        return None
    if [item["index"] for item in items] != list(range(len(texts))):
        return None
    return _normalized([item["embedding"] for item in items])


def _normalized(embeddings: List[Any]) -> Optional[List[np.ndarray]]:
    vectors: List[np.ndarray] = []
    for embedding in embeddings:
        arr = np.asarray(embedding, dtype=np.float32)
        norm = float(np.linalg.norm(arr))
        if arr.ndim != 1 or not np.isfinite(norm) or norm <= 0.0:
            return None
        vectors.append(arr / norm)
    return vectors


def _signed_hash_embed(text: str, dim: int = DEFAULT_VECTOR_DIM) -> np.ndarray:
    """Multilingual word + character n-gram signed feature hashing (L2-normalized float32)."""
    vec = np.zeros(dim, dtype=np.float32)
    cleaned = re.sub(r"\s+", " ", (text or "").casefold()).strip()
    if not cleaned:
        return vec

    tokens = re.findall(r"[0-9a-z가-힣_.-]{2,}", cleaned)
    for tok in tokens:
        digest = hashlib.blake2b(f"w:{tok}".encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign * 2.0

        # Character 2-gram and 3-gram subwords capture Korean particles/conjugations & technical stems
        if len(tok) >= 3:
            for n in (2, 3):
                for i in range(len(tok) - n + 1):
                    gram = tok[i : i + n]
                    gd = hashlib.blake2b(f"g{n}:{gram}".encode("utf-8"), digest_size=8).digest()
                    gidx = int.from_bytes(gd[:4], "little") % dim
                    gsign = 1.0 if (gd[4] & 1) == 0 else -1.0
                    vec[gidx] += gsign

    norm = float(np.linalg.norm(vec))
    if norm > 0.0:
        vec /= norm
    return vec


def remote_embed_batch(texts: List[str], timeout: float = 10.0, role: str = "passage") -> Optional[List[np.ndarray]]:
    """Embed through the DTA/Gateway route, else the legacy private endpoint. None on any failure
    (callers never substitute hash vectors for a semantic index)."""
    if not texts:
        return None
    if connection() == "gateway":
        return gateway_embed(texts, timeout, role)
    if not EMBEDDING_URL:
        return None
    headers = {"Content-Type": "application/json"}
    if EMBEDDING_API_KEY:
        headers["Authorization"] = f"Bearer {EMBEDDING_API_KEY}"
    payload = {"model": EMBEDDING_MODEL, "input": _bounded(texts)}
    ollama = EMBEDDING_URL.endswith("/api/embed")
    if ollama:
        payload.update(keep_alive="5m", truncate=True)
        if OLLAMA_NUM_GPU:
            payload["options"] = {"num_gpu": int(OLLAMA_NUM_GPU)}
    try:
        resp = httpx.post(
            EMBEDDING_URL,
            json=payload,
            headers=headers,
            timeout=timeout,
            trust_env=False,
        )
        resp.raise_for_status()
        data = resp.json()
        if ollama:
            embeddings = data["embeddings"]
        else:
            items = sorted(data["data"], key=lambda item: item["index"])
            if [item["index"] for item in items] != list(range(len(texts))):
                return None
            embeddings = [item["embedding"] for item in items]
        if len(embeddings) != len(texts):
            return None
        vectors: List[np.ndarray] = []
        for embedding in embeddings:
            arr = np.asarray(embedding, dtype=np.float32)
            norm = float(np.linalg.norm(arr))
            if arr.ndim != 1 or not np.isfinite(norm) or norm <= 0.0:
                return None
            arr /= norm
            vectors.append(arr)
        return vectors
    except Exception:
        return None


def embed_texts(texts: List[str]) -> List[np.ndarray]:
    """Local Hash space only (U3.3 D1): the document vector index never mixes spaces. Semantic
    vectors live in the managed semantic index under their own fingerprint."""
    return [_signed_hash_embed(t) for t in texts]


def embed_query(query: str) -> np.ndarray:
    return _signed_hash_embed(query)


def local_identity() -> Tuple[str, Dict[str, Any]]:
    from app.config import settings
    from app.services import index_identity as ii

    doc = {
        "schema": ii.FINGERPRINT_SCHEMA,
        "provider": {"provider_kind": "local_hash", "route_identity": "agtools_local_hash", "endpoint_identity": None,
                     "model_id": f"agtools-hash-{DEFAULT_VECTOR_DIM}", "model_revision": HASH_REVISION,
                     "dimension": DEFAULT_VECTOR_DIM, "provider_config": {}, "semantic": False},
        "chunking": ii.chunking_group(settings, max_input_chars=None),
        "vector_space": {"normalization": "l2", "storage": "float32", "distance_metric": "cosine",
                         "query_input_type": None, "passage_input_type": None, "query_prefix": None,
                         "passage_prefix": None},
    }
    sha = ii.fingerprint_sha(doc)
    return ii.key_for(f"agtools-hash-{DEFAULT_VECTOR_DIM}:{DEFAULT_VECTOR_DIM}", sha), doc


def _ensure_vector_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS document_chunk_vectors (
            document_id TEXT NOT NULL,
            chunk_id TEXT NOT NULL,
            dim INTEGER NOT NULL,
            vector BLOB NOT NULL,
            PRIMARY KEY (document_id, chunk_id)
        );
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_vec_doc ON document_chunk_vectors(document_id);")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(document_chunk_vectors)")}
    if "index_key" not in columns:  # legacy rows keep '' and are never adopted
        conn.execute("ALTER TABLE document_chunk_vectors ADD COLUMN index_key TEXT NOT NULL DEFAULT ''")


class VectorIndexService:
    """Stores, lazily backfills, and queries chunk vectors in SQLite."""

    @classmethod
    def index_document_chunks(cls, document_id: str, chunks: List[Dict[str, Any]]) -> int:
        if not chunks:
            return 0
        from app.services import index_identity as ii

        texts = [c.get("content", "") for c in chunks]
        vectors = embed_texts(texts)
        key, doc = local_identity()
        with get_db_connection() as conn:
            _ensure_vector_table(conn)
            ii.register(conn, key, doc)
            conn.execute("DELETE FROM document_chunk_vectors WHERE document_id = ?", (document_id,))
            rows = [
                (document_id, c["chunk_id"], int(v.shape[0]), v.astype(np.float32).tobytes(), key)
                for c, v in zip(chunks, vectors)
                if c.get("chunk_id")
            ]
            conn.executemany(
                """
                INSERT INTO document_chunk_vectors (document_id, chunk_id, dim, vector, index_key)
                VALUES (?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.commit()
            return len(rows)

    @classmethod
    def _ensure_indexed(cls, document_id: str) -> List[Tuple[str, np.ndarray]]:
        key, _doc = local_identity()
        with get_db_connection() as conn:
            _ensure_vector_table(conn)
            rows = conn.execute(
                "SELECT chunk_id, dim, vector FROM document_chunk_vectors WHERE document_id = ? AND index_key = ?",
                (document_id, key),
            ).fetchall()

        if rows:
            parsed: List[Tuple[str, np.ndarray]] = []
            for row in rows:
                arr = np.frombuffer(row["vector"], dtype=np.float32)
                if arr.shape[0] == row["dim"]:
                    parsed.append((row["chunk_id"], arr))
            if parsed:
                return parsed

        # Lazy backfill for documents parsed before Vector DB deployment
        chunks = DocumentStore(document_id).load_chunks()
        if not chunks:
            return []
        cls.index_document_chunks(document_id, chunks)
        with get_db_connection() as conn:
            rows = conn.execute(
                "SELECT chunk_id, dim, vector FROM document_chunk_vectors WHERE document_id = ? AND index_key = ?",
                (document_id, key),
            ).fetchall()
            return [
                (row["chunk_id"], np.frombuffer(row["vector"], dtype=np.float32))
                for row in rows
                if len(row["vector"]) == row["dim"] * 4
            ]

    @classmethod
    def search_vectors(cls, document_id: str, query: str, limit: int = 10) -> List[Tuple[str, float]]:
        entries = cls._ensure_indexed(document_id)
        if not entries:
            return []
        q_vec = embed_query(query)
        q_dim = int(q_vec.shape[0])
        compatible = [(cid, vec) for cid, vec in entries if int(vec.shape[0]) == q_dim]
        if not compatible:
            return []
        matrix = np.vstack([vec for _, vec in compatible])
        scores = matrix @ q_vec
        top_indices = np.argsort(scores)[::-1][:limit]
        results: List[Tuple[str, float]] = []
        for idx in top_indices:
            score = float(scores[int(idx)])
            if score > 0.0:
                results.append((compatible[int(idx)][0], score))
        return results
