"""Model-backed document search and incremental indexing."""

import asyncio
import logging
import os
import sqlite3
import time
import threading
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import numpy as np

from app.core.database import get_db_connection
from app.services import vector_index
from app.storage.store import DocumentStore

logger = logging.getLogger(__name__)
MODEL_REVISION = os.getenv("AGTOOLS_EMBEDDING_REVISION", "").strip()
# WO-B01-S03-HF01 WP-04: an identity with an unknown provider revision is process-local. After a
# restart its key changes; the previous vectors are never reused and never re-embedded
# automatically: the index waits in ``reindex_required`` until an explicit reindex request.
_PROCESS_EPOCH = uuid.uuid4().hex
_REINDEX_AUTHORIZED: set = set()
REINDEX_REASON = "revision_unknown_restart"
BATCH_SIZE = 2
RETRY_SECONDS = 120
MAX_ATTEMPTS = 3
LEASE_SECONDS = 130
SEARCH_SECONDS = 7
DAY_BATCH_UNITS = max(1, int(os.getenv("AGTOOLS_INDEX_DAY_BATCH_UNITS", "550")))
DAY_BATCH_SECONDS = 4
_day_limit = DAY_BATCH_UNITS
QUIET_FROM = int(os.getenv("AGTOOLS_INDEX_QUIET_FROM", "1"))
QUIET_UNTIL = int(os.getenv("AGTOOLS_INDEX_QUIET_UNTIL", "6"))
KST = ZoneInfo("Asia/Seoul")
_gate = threading.Condition()
_searches = 0
_indexing = False

# Use the same bounded text sent to the provider. This is a scheduling estimate.
def batch_units(text: str) -> int:
    text = text[:4000]
    return max((len(text) + 1) // 2, (len(text.encode("utf-8")) + 2) // 3)


def quiet_hours() -> bool:
    hour = datetime.now(KST).hour
    return hour in (range(QUIET_FROM, QUIET_UNTIL) if QUIET_FROM <= QUIET_UNTIL
                    else (*range(QUIET_FROM, 24), *range(QUIET_UNTIL)))


LEGACY_QWEN_QUERY = "Instruct: Given a question, retrieve relevant passages from the document\nQuery: {query}"


def managed() -> bool:
    return vector_index.connection() is not None


def _model_and_revision() -> tuple[str, str]:
    if vector_index.connection() == "gateway":
        profile = vector_index.gateway_profile() or {}
        return str(profile.get("model") or ""), str(profile.get("model_revision") or "REVISION_UNKNOWN")
    return vector_index.EMBEDDING_MODEL, MODEL_REVISION or "REVISION_UNKNOWN"


def configured() -> bool:
    # C-3 + HF01 WP-04: an unknown revision never proves identity; such an index is process-local
    # (epoch in its fingerprint) and is never reused or rebuilt automatically after a restart.
    # (legacy private endpoints keep the C-3 rule: no persistent index without a known revision)
    model, revision = _model_and_revision()
    return managed() and bool(model) and (revision != "REVISION_UNKNOWN" or vector_index.connection() == "gateway")


def query_template() -> str | None:
    if vector_index.connection() == "gateway":
        profile = vector_index.gateway_profile() or {}
        if "query" in (profile.get("input_types") or []):
            return None
        template = profile.get("query_template") or None
        return template if template and template.count("{query}") == 1 else None
    return LEGACY_QWEN_QUERY if vector_index.EMBEDDING_MODEL.startswith("qwen3-embedding") else None


def apply_query_template(query: str) -> str:
    template = query_template()
    if not template:
        return query
    head, tail = template.split("{query}")
    if query.startswith(head) and query.endswith(tail):
        return query
    return head + query + tail


def identity_document() -> dict:
    from app.config import settings
    from app.services import index_identity as ii
    from urllib.parse import urlsplit

    conn_kind = vector_index.connection()
    model, revision = _model_and_revision()
    profile = (vector_index.gateway_profile() or {}) if conn_kind == "gateway" else {}
    if conn_kind == "gateway":
        route = f"{'dta' if profile.get('capability_source') == 'dta_embedding_route' else 'gateway'}:" \
                f"{vector_index.GATEWAY_ROUTE}/embedding->{profile.get('model_config_id') or profile.get('profile_id')}"
        endpoint = None
    else:
        parts = urlsplit(vector_index.EMBEDDING_URL)
        route, endpoint = f"legacy_private:{parts.path}", f"{parts.scheme}://{parts.hostname}:{parts.port}"
    types = set(profile.get("input_types") or [])
    doc = {
        "schema": ii.FINGERPRINT_SCHEMA,
        "provider": {"provider_kind": conn_kind, "route_identity": route, "endpoint_identity": endpoint,
                     "model_id": model, "model_revision": revision, "dimension": profile.get("dimensions"),
                     "provider_config": {"ollama_num_gpu": vector_index.OLLAMA_NUM_GPU or None}, "semantic": True},
        "chunking": ii.chunking_group(settings, max_input_chars=vector_index.MAX_INPUT_CHARS),
        "vector_space": {"normalization": "l2", "storage": "float32", "distance_metric": "cosine",
                         "query_input_type": "query" if "query" in types else None,
                         "passage_input_type": "passage" if "passage" in types else None,
                         "query_prefix": query_template(), "passage_prefix": None},
    }
    if revision == "REVISION_UNKNOWN":
        doc["unverified_epoch"] = _PROCESS_EPOCH
    return doc


def _without_epoch(doc: dict) -> str:
    from app.services import index_identity as ii

    return ii.canonical({k: v for k, v in doc.items() if k != "unverified_epoch"})


def reindex_required() -> bool:
    """True when the active identity is unprovable (unknown revision) and the stored index belongs to
    the same identity from an earlier process; no automatic re-embedding until an explicit request."""
    if not managed():
        return False
    doc = identity_document()
    if "unverified_epoch" not in doc:
        return False
    key = model_key()
    if key in _REINDEX_AUTHORIZED:
        return False
    mine = _without_epoch(doc)
    with get_db_connection() as conn:
        if conn.execute("SELECT 1 FROM semantic_documents WHERE model_key=? LIMIT 1", (key,)).fetchone():
            return False
        try:
            priors = conn.execute("""SELECT i.canonical FROM agtools_index_identity i
                WHERE i.index_key != ? AND EXISTS (SELECT 1 FROM semantic_documents s WHERE s.model_key=i.index_key)""",
                                  (key,)).fetchall()
        except sqlite3.OperationalError:
            return False
    import json
    for (canonical,) in priors:
        try:
            prior = json.loads(canonical)
        except ValueError:
            continue
        if "unverified_epoch" in prior and _without_epoch(prior) == mine:
            return True
    return False


def request_reindex() -> dict:
    """Explicit rebuild authorisation for the current (process-local) identity."""
    key = model_key() if managed() else None
    if key:
        _REINDEX_AUTHORIZED.add(key)
    return status()


def model_key() -> str:
    from app.services import index_identity as ii

    model, revision = _model_and_revision()
    return ii.key_for(f"{model}:{revision}:retrieval-v1", ii.fingerprint_sha(identity_document()))


def _identity_ok(conn: sqlite3.Connection) -> bool:
    """Register the full fingerprint behind the key; a collision fails closed."""
    from app.services import index_identity as ii

    try:
        ii.register(conn, model_key(), identity_document())
        return True
    except ii.IndexIdentityCollision:
        logger.error("Semantic index identity collision; semantic search disabled")
        return False


def revision_matches() -> bool:
    if vector_index.connection() == "gateway":
        # the route still serves the identity the key was built for (an unknown revision is handled by
        # the process-local epoch + reindex_required, not by refusing the route)
        profile = vector_index.gateway_profile(refresh=True) or {}
        return bool(profile) and bool(profile.get("available", True)) and \
            str(profile.get("model") or "") == _model_and_revision()[0]
    endpoint = vector_index.EMBEDDING_URL
    if not endpoint.endswith("/api/embed"):
        return True
    try:
        response = httpx.get(endpoint.removesuffix("/embed") + "/tags", timeout=1,
                             trust_env=False)
        response.raise_for_status()
        return any(item["name"] == vector_index.EMBEDDING_MODEL and item["digest"] == MODEL_REVISION
                   for item in response.json()["models"])
    except (httpx.HTTPError, KeyError, ValueError, TypeError):
        return False


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS semantic_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            enabled INTEGER NOT NULL,
            min_similarity REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS semantic_documents (
            document_id TEXT PRIMARY KEY,
            document_version TEXT NOT NULL,
            model_key TEXT NOT NULL,
            dimension INTEGER NOT NULL,
            retry_after INTEGER NOT NULL DEFAULT 0,
            next_offset INTEGER NOT NULL DEFAULT -1
        );
        CREATE TABLE IF NOT EXISTS semantic_vectors (
            document_id TEXT NOT NULL,
            chunk_id TEXT NOT NULL,
            vector BLOB NOT NULL,
            PRIMARY KEY (document_id, chunk_id)
        );
    """)
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(semantic_documents)")}
    migrations = {
        "next_offset": "INTEGER NOT NULL DEFAULT -1",
        "state": "TEXT NOT NULL DEFAULT ''",
        "claim": "TEXT NOT NULL DEFAULT ''",
        "lease_until": "INTEGER NOT NULL DEFAULT 0",
        "attempts": "INTEGER NOT NULL DEFAULT 0",
        "total_chunks": "INTEGER",
        "started_at": "INTEGER",
        "last_activity": "INTEGER",
        "reason": "TEXT NOT NULL DEFAULT ''",
    }
    for name, ddl in migrations.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE semantic_documents ADD COLUMN {name} {ddl}")
    _init_exclusions(conn)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS semantic_queue_control (
            id INTEGER PRIMARY KEY CHECK (id = 1), paused INTEGER NOT NULL
        )
    """)
    # Preserve the effective worker state once, then manage it independently.
    conn.execute("""
        INSERT OR IGNORE INTO semantic_queue_control VALUES
        (1, 1 - COALESCE((SELECT enabled FROM semantic_settings WHERE id=1),0))
    """)


def _init_exclusions(conn: sqlite3.Connection) -> None:
    # B01-S05 HF03 CLOSE-02 U03-c (additive): documents a client uploads only for parsing (AGCore Workspace
    # indexing embeds its own chunks) are not queued for AGTools semantic indexing.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS semantic_exclusions (
            document_id TEXT PRIMARY KEY, reason TEXT NOT NULL, created_at INTEGER NOT NULL
        )
    """)


def set_semantic_exclusion(document_id: str, excluded: bool, reason: str = "client_parse_only") -> None:
    """Exclude (or re-include) one document from the semantic queue; existing vectors are untouched."""
    with get_db_connection() as conn:
        _init_exclusions(conn)
        if excluded:
            conn.execute("INSERT OR IGNORE INTO semantic_exclusions VALUES (?,?,?)",
                         (document_id, reason, int(time.time())))
        else:
            conn.execute("DELETE FROM semantic_exclusions WHERE document_id=?", (document_id,))


def is_semantic_excluded(document_id: str) -> bool:
    with get_db_connection() as conn:
        _init_exclusions(conn)
        return conn.execute("SELECT 1 FROM semantic_exclusions WHERE document_id=?", (document_id,)).fetchone() is not None


def read_settings(conn: sqlite3.Connection) -> tuple[bool, float]:
    row = conn.execute("SELECT enabled, min_similarity FROM semantic_settings WHERE id = 1").fetchone()
    return (bool(row["enabled"]), row["min_similarity"]) if row else (False, 0.40)


def save_settings(enabled: bool, min_similarity: float) -> None:
    with get_db_connection() as conn:
        conn.execute("""
            INSERT INTO semantic_settings VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET enabled = excluded.enabled,
                min_similarity = excluded.min_similarity
        """, (enabled, min_similarity))


QUEUE_ROWS = """
    SELECT d.document_id, d.filename, d.tenant_id, d.created_at,
           s.started_at, s.last_activity, s.reason, s.attempts, s.retry_after,
           CASE WHEN s.lease_until > ? THEN 'running'
                WHEN s.state IN ('failed', 'cancelled') THEN s.state
                WHEN s.reason = 'quiet_hours' AND NOT ? THEN 'scheduled'
                WHEN s.retry_after > 0 AND s.reason != 'quiet_hours' THEN 'retry'
                WHEN s.next_offset = -1 THEN 'done'
                ELSE 'waiting' END AS state,
           COALESCE(s.total_chunks, CASE WHEN s.next_offset = -1 THEN (
              SELECT COUNT(*) FROM semantic_vectors v WHERE v.document_id = d.document_id
           ) END) AS total_chunks,
           s.next_offset
    FROM documents d LEFT JOIN semantic_documents s
        ON s.document_id = d.document_id AND s.document_version = d.updated_at AND s.model_key = ?
    WHERE d.status = 'completed'
      AND d.document_id NOT IN (SELECT document_id FROM semantic_exclusions)
"""


def is_paused(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT paused FROM semantic_queue_control WHERE id=1").fetchone()
    return bool(row and row["paused"])


def set_paused(paused: bool) -> None:
    with get_db_connection() as conn:
        conn.execute("INSERT OR REPLACE INTO semantic_queue_control VALUES (1, ?)", (paused,))


def status() -> dict:
    with get_db_connection() as conn:
        enabled, min_similarity = read_settings(conn)
        counts = _counts(conn)
    return {
        "enabled": enabled and configured(),
        "configured": configured(),
        "model": _model_and_revision()[0] if managed() else None,
        "model_revision": (_model_and_revision()[1] if managed() else MODEL_REVISION) or None,
        "connection": vector_index.connection(),
        "index_key": model_key() if managed() else None,
        "index_state": ("reindex_required" if managed() and reindex_required() else ("active" if configured() else "unconfigured")),
        "reindex_reason": REINDEX_REASON if managed() and reindex_required() else None,
        "max_input_chars": vector_index.MAX_INPUT_CHARS,
        "truncated_inputs": vector_index.stats["truncated_inputs"],
        "min_similarity": min_similarity,
        "indexed_documents": counts.get("done", 0),
        "pending_documents": sum(counts.get(key, 0) for key in ("waiting", "scheduled", "running")),
        "retrying_documents": counts.get("retry", 0),
    }


def _counts(conn: sqlite3.Connection) -> dict:
    return dict(conn.execute(
        f"SELECT state, COUNT(*) FROM ({QUEUE_ROWS}) GROUP BY state",
        (int(time.time()), quiet_hours(), model_key()),
    ).fetchall())


def queue_status(state: str, limit: int, offset: int) -> dict:
    with get_db_connection() as conn:
        parameters = [int(time.time()), quiet_hours(), model_key()]
        clause = {"all": "", "issues": "WHERE state IN ('retry','failed')",
                  "waiting": "WHERE state IN ('waiting','scheduled')"}.get(state, "WHERE state = ?")
        if clause == "WHERE state = ?":
            parameters.append(state)
        totals = _counts(conn)
        states = {"all": totals, "issues": ("retry", "failed"), "waiting": ("waiting", "scheduled")}
        total = sum(totals.get(key, 0) for key in states.get(state, (state,)))
        rows = conn.execute(
            f"""SELECT * FROM ({QUEUE_ROWS}) {clause}
                ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'waiting' THEN 1 WHEN 'scheduled' THEN 2
                    WHEN 'retry' THEN 3 WHEN 'failed' THEN 4 WHEN 'done' THEN 5 ELSE 6 END,
                    CASE WHEN state IN ('waiting', 'scheduled') THEN created_at END,
                    created_at DESC, document_id
                LIMIT ? OFFSET ?""", (*parameters, limit, offset),
        ).fetchall()
        jobs = []
        for row in rows:
            job = dict(row)
            offset_value = job.pop("next_offset")
            job["processed_chunks"] = job["total_chunks"] if offset_value == -1 else offset_value or 0
            jobs.append(job)
        return {
            "paused": is_paused(conn), "configured": configured(), "model": vector_index.EMBEDDING_MODEL if managed() else None,
            "counts": totals, "jobs": jobs, "total": total, "quiet_from": QUIET_FROM, "quiet_until": QUIET_UNTIL,
        }


def update_job(document_id: str, action: str) -> str:
    now = int(time.time())
    with get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        doc = conn.execute("SELECT updated_at FROM documents WHERE document_id=? AND status='completed'",
                           (document_id,)).fetchone()
        if not doc:
            return "not_found"
        row = conn.execute(
            "SELECT * FROM semantic_documents WHERE document_id=? AND document_version=? AND model_key=?",
            (document_id, doc["updated_at"], model_key()),
        ).fetchone()
        if row and row["lease_until"] > now:
            return "conflict"
        if action == "retry":
            if not row or not (row["retry_after"] or row["state"] in ("failed", "cancelled")):
                return "conflict"
            conn.execute("""
                UPDATE semantic_documents SET state='', retry_after=0, reason='', attempts=0,
                    next_offset=MAX(next_offset,0), claim='', lease_until=0, last_activity=? WHERE document_id=?
            """, (now, document_id))
        elif row and (row["next_offset"] < 0 or row["state"] in ("failed", "cancelled") or
                      (row["retry_after"] and row["reason"] != "quiet_hours")):
            return "conflict"
        elif row:
            conn.execute("""
                UPDATE semantic_documents SET state='cancelled', retry_after=0, reason='', claim='',
                    lease_until=0, last_activity=? WHERE document_id=?
            """, (now, document_id))
        else:
            conn.execute("""
                INSERT OR REPLACE INTO semantic_documents
                  (document_id, document_version, model_key, dimension, next_offset, state, last_activity)
                  VALUES (?,?,?,0,0,'cancelled',?)
            """, (document_id, doc["updated_at"], model_key(), now))
        return "ok"


def _claim_batch():
    now = int(time.time())
    quiet = quiet_hours()
    if reindex_required():
        return None   # HF01 WP-04: no automatic re-embedding after a restart
    with get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if is_paused(conn):
            return None
        if conn.execute("SELECT 1 FROM semantic_documents WHERE lease_until > ? LIMIT 1", (now,)).fetchone():
            return None
        doc = conn.execute("""
            SELECT d.document_id, d.updated_at, COALESCE(s.dimension,0), COALESCE(MAX(s.next_offset,0),0),
                   COALESCE(s.attempts,0), s.started_at, s.total_chunks
            FROM documents d LEFT JOIN semantic_documents s
                ON s.document_id=d.document_id AND s.document_version=d.updated_at AND s.model_key=?
            WHERE d.status='completed'
              AND d.document_id NOT IN (SELECT document_id FROM semantic_exclusions)
              AND (
                s.document_id IS NULL OR (s.state NOT IN ('failed','cancelled')
                  AND (s.next_offset >= 0 OR s.retry_after > 0)
                  AND (s.retry_after <= ? OR (s.reason='quiet_hours' AND ?)))
            )
            ORDER BY d.created_at, d.document_id LIMIT 1
        """, (model_key(), now, quiet)).fetchone()
        if not doc:
            return None
        document_id, version, dimension, offset, attempts, started, total = doc
        claim = uuid.uuid4().hex
        conn.execute("""
            INSERT OR REPLACE INTO semantic_documents (document_id, document_version, model_key, dimension,
                next_offset, claim, lease_until, attempts, started_at, last_activity, total_chunks)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """, (document_id, version, model_key(), dimension, offset, claim, now + LEASE_SECONDS,
              attempts, started or now, now, total))
    return document_id, version, dimension, offset, attempts, claim, quiet


def index_next_batch() -> bool:
    global _indexing
    with _gate:
        if _indexing or _searches:
            return False
        _indexing = True
    try:
        return _index_batch()
    finally:
        with _gate:
            _indexing = False
            _gate.notify_all()


def _index_batch() -> bool:
    task = _claim_batch()
    if not task:
        return False
    global _day_limit
    document_id, version, dimension, offset, attempts, claim, quiet = task
    next_offset, retry_after, reason, state, rows, total = offset, 0, "", "", [], None
    try:
        chunks = [c for c in DocumentStore(document_id).load_chunks() if c["content"].strip()]
        total = len(chunks)
        batch = chunks[offset:offset + BATCH_SIZE]
        if not quiet and batch and batch_units(batch[0]["content"]) > _day_limit:
            reason = "quiet_hours"
            # Avoid repeatedly selecting deferred work. Quiet hours bypass this timestamp.
            retry_after = int(time.time()) + 86400
        elif batch:
            if not quiet and sum(batch_units(c["content"]) for c in batch) > _day_limit:
                batch = batch[:1]
            if not revision_matches():
                raise ValueError("model_revision")
            with get_db_connection() as conn:
                if not _identity_ok(conn):
                    raise ValueError("index_identity_collision")
            started = time.monotonic()
            vectors = vector_index.remote_embed_batch([c["content"] for c in batch], timeout=90)
            elapsed = time.monotonic() - started
            if not quiet and elapsed > 0 and vectors:
                units = sum(batch_units(c["content"]) for c in batch)
                measured_limit = max(1, int(units * DAY_BATCH_SECONDS / elapsed))
                # Reduce immediately after a slow batch, restore capacity gradually.
                _day_limit = min(DAY_BATCH_UNITS, measured_limit, (_day_limit * 3 + measured_limit) // 4)
            if not vectors or len(vectors) != len(batch):
                raise ValueError("embedding_unavailable")
            dimension = dimension or vectors[0].size
            if any(vector.size != dimension for vector in vectors):
                raise ValueError("embedding_dimension")
            rows = [(document_id, chunk["chunk_id"], vector.tobytes())
                    for chunk, vector in zip(batch, vectors)]
            next_offset += len(batch)
        if not reason:
            attempts = 0
            if next_offset >= total:
                next_offset = -1
    except (OSError, ValueError, KeyError) as exc:
        logger.warning("Semantic index could not process an embedding batch")
        code = str(exc)
        reason = code if code in ("model_revision", "embedding_unavailable", "embedding_dimension",
                                 "index_identity_collision") else "chunk_read_failed"
        attempts += 1
        retry_after = int(time.time()) + RETRY_SECONDS
        if attempts >= MAX_ATTEMPTS:
            state, retry_after = "failed", 0

    with get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        changed = conn.execute("""
            UPDATE semantic_documents SET dimension=?, retry_after=?, next_offset=?, state=?, claim='',
                lease_until=0, attempts=?, last_activity=?, total_chunks=COALESCE(?,total_chunks), reason=?
            WHERE document_id=? AND claim=? AND model_key=?
              AND EXISTS (SELECT 1 FROM documents d WHERE d.document_id=? AND d.status='completed' AND d.updated_at=?)
        """, (dimension, retry_after, next_offset, state, attempts, int(time.time()), total, reason,
              document_id, claim, model_key(), document_id, version)).rowcount
        if not changed:
            conn.execute("UPDATE semantic_documents SET claim='',lease_until=0 WHERE document_id=? AND claim=?",
                         (document_id, claim))
            return False
        if not reason:
            if offset == 0:
                conn.execute("DELETE FROM semantic_vectors WHERE document_id=?", (document_id,))
            conn.executemany("INSERT OR REPLACE INTO semantic_vectors VALUES (?,?,?)", rows)
    return not reason


async def run_worker() -> None:
    while True:
        try:
            indexed = await asyncio.to_thread(index_next_batch)
        except sqlite3.Error:
            logger.exception("Could not update semantic index")
            indexed = False
        await asyncio.sleep(0.3 if indexed else 5)


def search(document_id: str, query: str, limit: int) -> list[tuple[str, float]]:
    if not configured() or reindex_required():
        return []
    with get_db_connection() as conn:
        enabled, min_similarity = read_settings(conn)
        if not enabled:
            return []
        rows = conn.execute("""
            SELECT v.chunk_id, v.vector, s.dimension
            FROM semantic_vectors v JOIN semantic_documents s USING (document_id)
            JOIN documents d USING (document_id)
            WHERE v.document_id = ? AND s.model_key = ? AND s.retry_after = 0 AND s.next_offset = -1
                AND d.status = 'completed' AND d.updated_at = s.document_version
        """, (document_id, model_key())).fetchall()
    if not rows:
        return []

    with get_db_connection() as conn:
        if not _identity_ok(conn):
            return []
    vectors = search_embedding(apply_query_template(query))
    dimension = rows[0]["dimension"]
    if not vectors or vectors[0].size != dimension:
        return []
    valid = [row for row in rows if len(row["vector"]) == dimension * 4]
    if not valid:
        return []
    matrix = np.vstack([np.frombuffer(row["vector"], dtype=np.float32) for row in valid])
    scores = matrix @ vectors[0]
    return [(valid[i]["chunk_id"], float(scores[i]))
            for i in np.argsort(scores)[::-1][:limit] if scores[i] >= min_similarity]


def search_embedding(query: str):
    global _searches
    deadline = time.monotonic() + SEARCH_SECONDS
    with _gate:
        _searches += 1
    try:
        with _gate:
            if not _gate.wait_for(lambda: not _indexing, timeout=max(0, deadline - time.monotonic())):
                return None
        if not revision_matches():
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        if vector_index.connection() == "gateway":
            return vector_index.gateway_embed([query], timeout=remaining, role="query")
        return vector_index.remote_embed_batch([query], timeout=remaining)
    finally:
        with _gate:
            _searches -= 1
