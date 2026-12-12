"""Index identity for AGTools document vector indexes (WO-B01-S03 U3.3, Contract Lock §4/§5).

Same schema as AGCore ``hdai-index-fingerprint/v1``: the canonical document is hashed with SHA-256,
the full fingerprint is stored, and a key is only ever compared together with its full fingerprint
(a truncated-key collision fails closed). Credentials are never part of the fingerprint."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Dict

FINGERPRINT_SCHEMA = "hdai-index-fingerprint/v1"
REVISION_UNKNOWN = "REVISION_UNKNOWN"


class IndexIdentityCollision(RuntimeError):
    pass


def canonical(doc: Dict[str, Any]) -> str:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def fingerprint_sha(doc: Dict[str, Any]) -> str:
    return hashlib.sha256(canonical(doc).encode("utf-8")).hexdigest()


def key_for(prefix: str, sha: str) -> str:
    return f"{prefix}:fp-{sha[:16]}"


def chunking_group(settings: Any, *, max_input_chars: int | None) -> Dict[str, Any]:
    return {
        "parser": f"agtools-{getattr(settings, 'PROJECT_VERSION', '')}",
        "chunker": "agtools-structure-v1",
        "chunk_size": int(getattr(settings, "CHUNK_TARGET_TOKENS", 0)),
        "chunk_max": int(getattr(settings, "CHUNK_MAX_TOKENS", 0)),
        "overlap": 0,
        "chunk_unit": "agtools_tokens",
        "preprocessing": {"embedding_max_input_chars": max_input_chars},
    }


def register(conn: sqlite3.Connection, index_key: str, doc: Dict[str, Any]) -> str:
    """Record ``doc`` behind ``index_key``; a different full fingerprint under the same key fails closed."""

    sha = fingerprint_sha(doc)
    conn.execute("""CREATE TABLE IF NOT EXISTS agtools_index_identity (
        index_key TEXT PRIMARY KEY, fingerprint_sha256 TEXT NOT NULL, canonical TEXT NOT NULL)""")
    row = conn.execute("SELECT fingerprint_sha256 FROM agtools_index_identity WHERE index_key=?", (index_key,)).fetchone()
    if row is None:
        conn.execute("INSERT INTO agtools_index_identity VALUES (?,?,?)", (index_key, sha, canonical(doc)))
    elif row[0] != sha:
        raise IndexIdentityCollision(index_key)
    return sha
