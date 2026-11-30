"""Federate the legacy document store into dk/v1 search (WO-INT-03 FIX-01, QP-15).

Session attachments (and any upload through ``POST /api/v1/documents``) are parsed into the
legacy ``DocumentStore`` and indexed by ``DocumentSearchService`` (FTS5 + vector, RRF).  They were
never visible to ``/api/v1/knowledge/search``, so a conversation could not find its own upload.

This bridge searches those already-indexed chunks in place instead of copying the bytes into the
knowledge store (no duplicate storage, no second index to keep consistent on delete/expiry):

* only documents whose ``tenant_id`` *and* ``owner_id`` equal the caller's are considered — the
  isolation key is applied before ranking, never as a post-filter on a truncated list;
* only ``completed`` documents are searched; others are reported as ``index_not_ready`` warnings;
* hits keep page/slide locators and a deterministic citation.
"""

from __future__ import annotations

import logging
from typing import Dict, List, Optional, Tuple

from app.core.auth import CallerContext
from app.core.database import get_db_connection
from app.knowledge.contracts import (
    DocumentNamespace,
    DocumentRef,
    IndexState,
    Locator,
    LocatorKind,
    SearchHit,
    SearchRequest,
    make_citation,
    normalize_mime,
)
from app.services.document_search import DocumentSearchService

logger = logging.getLogger(__name__)

#: Upper bound on documents searched per request (a conversation rarely holds more).
MAX_DOCUMENTS = 25
LEGACY_SOURCE = "documents"


def _candidate_documents(
    caller: CallerContext, document_ids: Optional[List[str]]
) -> Tuple[List[Dict], List[str]]:
    """Caller-owned legacy documents, newest first, plus ids that are not searchable yet."""
    sql = (
        "SELECT * FROM documents WHERE tenant_id = ? AND owner_id = ? "
        "ORDER BY created_at DESC LIMIT ?"
    )
    with get_db_connection() as conn:
        rows = [dict(row) for row in conn.execute(sql, (caller.tenant_id, caller.owner_id, MAX_DOCUMENTS * 4))]
    if document_ids:
        wanted = set(document_ids)
        rows = [row for row in rows if row["document_id"] in wanted]
    ready = [row for row in rows if row.get("status") == "completed"][:MAX_DOCUMENTS]
    pending = [row["document_id"] for row in rows if row.get("status") in ("queued", "processing")]
    return ready, pending


def _ref(row: Dict) -> DocumentRef:
    file_hash = str(row.get("file_hash") or "")
    return DocumentRef(
        namespace=DocumentNamespace.AGTOOLS,
        document_id=row["document_id"],
        name=row.get("filename") or "",
        mime_type=normalize_mime(row.get("mime_type") or "application/octet-stream"),
        revision=1,
        content_hash=f"sha256:{file_hash}" if len(file_hash) == 64 else "",
        size_bytes=int(row.get("file_size") or 0),
        index_state=IndexState.READY,
        metadata={
            "owner_id": row.get("owner_id"),
            "tenant_id": row.get("tenant_id"),
            "source": LEGACY_SOURCE,
            "page_count": int(row.get("page_count") or 0),
        },
    )


def _locator(source) -> Locator:
    page = getattr(source, "page", None)
    slide = getattr(source, "slide", None)
    if page:
        return Locator(kind=LocatorKind.PAGE, page=int(page))
    if slide:
        return Locator(kind=LocatorKind.SLIDE, slide=int(slide))
    return Locator()


def search_legacy(request: SearchRequest, caller: CallerContext) -> Tuple[List[SearchHit], List[str]]:
    """Return (hits ranked best-first, warnings) from the caller's own legacy documents."""
    document_ids = list(request.filters.document_ids) or list(request.document_ids) or None
    rows, pending = _candidate_documents(caller, document_ids)
    warnings = [f"index_not_ready:{doc_id}" for doc_id in pending]
    scored: List[Tuple[float, SearchHit]] = []
    for row in rows:
        ref = _ref(row)
        try:
            response = DocumentSearchService.search(row["document_id"], request.query, limit=request.top_k)
        except Exception as exc:  # one broken document must not sink the whole search
            logger.warning("legacy search failed for %s: %s", row["document_id"], exc)
            warnings.append(f"parser_failed:{row['document_id']}")
            continue
        for rank, item in enumerate(response.results):
            locator = _locator(item.source)
            excerpt = item.snippet
            citation = make_citation(ref, locator, excerpt)
            hit = SearchHit(
                hit_id=f"legacy:{row['document_id']}:{item.chunk_id}",
                document=ref,
                locator=locator,
                excerpt=excerpt,
                score=float(item.score or 0.0),
                matched_by=["legacy_hybrid"],
                citation=citation,
                chunk_id=item.chunk_id,
            )
            # Per-document rank feeds the global RRF merge; raw scores are not comparable.
            scored.append((1.0 / (60.0 + rank + 1), hit))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [hit for _, hit in scored], warnings


def merge_ranked(primary: List[SearchHit], secondary: List[SearchHit], top_k: int) -> List[SearchHit]:
    """Reciprocal-rank merge of two already-ranked lists, de-duplicated by hit id."""
    scores: Dict[str, float] = {}
    by_id: Dict[str, SearchHit] = {}
    for hits in (primary, secondary):
        for rank, hit in enumerate(hits):
            scores[hit.hit_id] = scores.get(hit.hit_id, 0.0) + 1.0 / (60.0 + rank + 1)
            by_id.setdefault(hit.hit_id, hit)
    ordered = sorted(scores, key=lambda key: scores[key], reverse=True)
    return [by_id[key] for key in ordered[:top_k]]
