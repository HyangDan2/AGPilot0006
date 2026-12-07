"""R3 capability manifest for AGTools (AGPilot0006) — read-only.

WO-R3-PREDEV §1: describe the AGTools HTTP surface that already exists in this
service in the AGCore R3 *WP-07 Unified Tool Registry* vocabulary
(``UnifiedToolSpec``), so that the R3 planner / execution engines can see what
AGTools can actually do without importing a single line of R2.1 code.

The spec is aligned with the WP-07 implementation that owns it —
``AGPilot0005 app/workflow/registry.py`` (``UnifiedToolSpec``, ``extra="forbid"``):

* exactly the keys listed in :data:`UNIFIED_TOOL_SPEC_FIELDS`,
* ``permission`` ∈ ``read | write | admin``,
* ``side_effect`` ∈ ``none | read | write | external | destructive``,
* ``write``/``external``/``destructive`` require a non-``read`` permission,
* ``error_contract`` is a mapping, not an id,
* one live implementation per ``capability`` (a second tool for the same
  capability raises ``DuplicateCapabilityError`` in the registry).

Design constraints (do not relax):

* **Read-only.** The module only reads the route table of this service. It
  never creates a document, never writes a file, never touches storage, the
  database or the network.
* **No coupling to R2.1.** Nothing here imports ``app.parsers``,
  ``app.services``, ``app.storage`` or ``app.core``. The parser / writer / RAG
  code is inventoried as *routes*, not imported as modules, so an R3 change can
  never alter parser behaviour.
* **Route-true.** Every claimed endpoint is verified against the decorators
  actually present in ``app/api/v1/*.py`` (:func:`check_route_coverage`), so the
  manifest cannot silently drift from the running service.

Vocabulary used here is defined in ``docs/r3/AGTOOLS_R3_CAPABILITY_CONTRACT.md``.
"""
from __future__ import annotations

import ast
import copy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "R3_CAPABILITY_CONTRACT",
    "MANIFEST_SCHEMA",
    "PROVIDER",
    "SERVICE_ID",
    "SERVICE_VERSION",
    "UNIFIED_TOOL_SPEC_FIELDS",
    "SIDE_EFFECTS",
    "PERMISSIONS",
    "ERROR_CONTRACTS",
    "SHARED_CAPABILITY_INTERFACE",
    "RouteCoverage",
    "list_r3_capabilities",
    "list_r3_capability_bindings",
    "capability_manifest",
    "get_r3_capability",
    "find_capabilities",
    "capability_coverage",
    "collect_api_prefix",
    "collect_declared_routes",
    "check_route_coverage",
]

# --------------------------------------------------------------------------- #
# Contract identity
# --------------------------------------------------------------------------- #

R3_CAPABILITY_CONTRACT = "r3-capability/v1"
MANIFEST_SCHEMA = 1
PROVIDER = "agtools"
SERVICE_ID = "AGPilot0006"
SERVICE_VERSION = "2.0.0"

#: The AGCore R3 WP-07 ``UnifiedToolSpec`` field set (``AGPilot0005
#: app/workflow/registry.py``). A capability entry carries exactly these keys and
#: nothing else, so a WP-07 consumer may build the spec directly
#: (``UnifiedToolSpec(**entry)``) without tolerating unknown fields.
UNIFIED_TOOL_SPEC_FIELDS: Tuple[str, ...] = (
    "name",
    "namespace",
    "version",
    "description",
    "input_schema",
    "output_schema",
    "capability",
    "permission",
    "side_effect",
    "timeout_seconds",
    "error_contract",
    "approval_required",
    "source",
)

#: WP-07 ``permission`` vocabulary. The AGTools *authentication* requirement
#: (service token, per-document owner isolation) is a transport fact and lives on
#: the binding, not here.
PERMISSIONS: Mapping[str, str] = {
    "read": "Reads service state only; no persistence.",
    "write": "May create or overwrite service state (documents, generated files) or reach an external system.",
    "admin": "Administrator console action. No AGTools capability uses this; admin surfaces are excluded.",
}

#: WP-07 ``side_effect`` vocabulary and how AGTools uses each value.
SIDE_EFFECTS: Mapping[str, str] = {
    "none": "No interaction beyond the request itself.",
    "read": "Reads AGTools state (documents, chunks, figures, manifests).",
    "write": "Persists a document or a generated file inside AGTools storage.",
    "external": "Leaves the AGTools boundary and calls a third-party endpoint (web search / web fetch, vision model).",
    "destructive": (
        "Deletes stored state with no revision to roll back to. The only such capability is "
        "``knowledge.delete`` (``DELETE dk/v1 documents``), which is approval-gated."
    ),
}

#: ``UnifiedToolSpec.error_contract`` payloads (a mapping in WP-07, not an id).
ERROR_CONTRACTS: Mapping[str, Dict[str, Any]] = {
    "agtools.http_error/v1": {
        "id": "agtools.http_error/v1",
        "shape": {"detail": "string"},
        "codes": {
            "400": "invalid or empty request payload",
            "401": "missing or invalid service token",
            "403": "caller is not allowed to touch this document",
            "404": "document / section / chunk / figure / generated file not found",
            "409": "document snapshot changed, parsing incomplete, or cursor invalid",
            "413": "upload or request body above the size ceiling",
            "422": "document could not be parsed or query parameters are out of range",
            "429": "rate limited (web search)",
            "502": "upstream provider failure (web search / web fetch)",
            "503": "upstream provider unavailable",
        },
        "retryable": ["429", "502", "503"],
        "non_retryable": ["400", "401", "403", "404", "409", "413", "422"],
    },
    "agtools.parse_job/v1": {
        "id": "agtools.parse_job/v1",
        "inherits": "agtools.http_error/v1",
        "shape": {"detail": "string"},
        "job_surface": {
            "endpoint": "document.status",
            "failed": {"status": "failed", "error_message": "string"},
        },
        "note": "POST /api/v1/documents answers 202; parse failures surface on the document status, not on the upload response.",
        "retryable": ["429", "502", "503"],
    },
    "agtools.dk_error/v1": {
        "id": "agtools.dk_error/v1",
        "shape": {
            "error": {
                "code": "string",
                "message": "string",
                "detail": "object",
                "retryable": "boolean",
            }
        },
        "codes": {
            "invalid_request": 400,
            "document_not_found": 404,
            "revision_not_found": 404,
            "revision_conflict": 409,
            "document_locked": 423,
            "encrypted_document": 422,
            "corrupt_content": 422,
            "unsupported_format": 415,
            "size_limit_exceeded": 413,
            "page_limit_exceeded": 422,
            "index_not_ready": 409,
            "provider_unavailable": 503,
            "read_not_supported": 405,
            "write_not_supported": 405,
            "integrity_mismatch": 422,
            "permission_denied": 403,
            "rate_limited": 429,
            "contract_mismatch": 409,
        },
        "retryable": ["rate_limited", "provider_unavailable"],
        "non_retryable": [
            "invalid_request",
            "document_not_found",
            "revision_not_found",
            "revision_conflict",
            "unsupported_format",
            "size_limit_exceeded",
            "permission_denied",
        ],
        "note": "dk/v1 (`/api/v1/knowledge/*`): the failure body is always {\"error\": {...}}. A degraded search is a 200 with degraded=true and degradation_reason, never an error.",
    },
}

#: R3 shared capability interface (AGCore R3 ``OFFICE_CAPABILITIES`` in
#: ``app/workflow/office_adapter.py``) and how far AGTools satisfies it. Anything
#: marked ``not_provided`` must be served by the R3 Mock adapter until a runtime
#: provider exists.
#:
#: INT-01 revision: every one of the five capabilities now has a live route, so all
#: five report ``provided``. Four are served by this service (``service == "agtools"``,
#: ``provider`` names the catalog tool and ``method``/``endpoint`` the binding the R3
#: runtime adapter calls). ``workspace.file.write`` is served by AGCore's R2.1
#: ``r3-office/v1`` bridge (AGPilot0005 ``8fbc0fd``, ``POST /api/v1/workspace/files``);
#: it stays ``provided`` here because the platform provides it, with
#: ``service == "agcore"`` so a consumer points at the right service instead of this one.
SHARED_CAPABILITY_INTERFACE: Tuple[Dict[str, Any], ...] = (
    {
        "capability": "workspace.rag.search",
        "status": "provided",
        "service": "agtools",
        "provider": "document.search",
        "method": "POST",
        "endpoint": "/api/v1/documents/{id}/search",
        "runtime": "R2.1 hybrid retrieval (SQLite FTS5/BM25 + vector index, reciprocal-rank fusion)",
        "note": "Scoped to a single parsed document. Workspace-wide retrieval is AGCore's (POST /api/v1/knowledge/search).",
    },
    {
        "capability": "office.docx.compare",
        "status": "provided",
        "service": "agtools",
        "provider": "office.docx.compare",
        "method": "POST",
        "endpoint": "/api/v1/docx/compare",
        "runtime": "R2.1 r3-office/v1 bridge over the DOCX engine (paragraph- or run-level text comparison)",
        "note": "Compares two stored DOCX revisions the caller owns; returns added/removed lines and a similarity ratio.",
    },
    {
        "capability": "office.xlsx.analyze",
        "status": "provided",
        "service": "agtools",
        "provider": "office.xlsx.analyze",
        "method": "POST",
        "endpoint": "/api/v1/xlsx/analyze",
        "runtime": "R2.1 r3-office/v1 bridge over the XLSX engine (row/column counts, per-column summary statistics)",
        "note": "Reads cached cell values; formulas are not recalculated. XLSX is an accepted dk/v1 upload type from R2.1 on.",
    },
    {
        "capability": "office.pptx.generate",
        "status": "provided",
        "service": "agtools",
        "provider": "office.pptx.generate",
        "method": "POST",
        "endpoint": "/api/v1/pptx/generate",
        "runtime": "R2.1 r3-office/v1 bridge (slide blocks to a stored PPTX document; template masters kept)",
        "note": "Creates a new deck document in AGTools storage; a template's layouts and theme are preserved.",
    },
    {
        "capability": "workspace.file.write",
        "status": "provided",
        "service": "agcore",
        "provider": "knowledge.r3_bridge.write_workspace_file",
        "method": "POST",
        "endpoint": "/api/v1/workspace/files",
        "runtime": "AGCore R2.1 r3-office/v1 bridge (AGPilot0005 8fbc0fd) over the managed workspace runtime",
        "note": "AGTools cannot write into a managed workspace; AGCore's bridge does, into a workspace the caller owns (overwrite defaults to false). Point the R3 adapter at AGCore for this capability.",
    },
)

#: Admin console surfaces are deliberately excluded from the R3 capability
#: manifest: they hold embedding/search configuration, are bound to the
#: administrator SSO and are not executable by an R3 planner. Any declared
#: route containing this marker is classified as an admin surface.
ADMIN_PATH_MARKER = "/settings/"

_DEFAULT_API_PREFIX = "/api/v1"
_API_V1_DIR = Path(__file__).resolve().parent / "api" / "v1"
_CONFIG_PATH = Path(__file__).resolve().parent / "config.py"

# --------------------------------------------------------------------------- #
# Catalog (route-true; verified against app/api/v1/*.py by check_route_coverage)
# --------------------------------------------------------------------------- #

_DOC_ID_IN = {"doc_id": {"type": "string", "description": "Parsed document id returned by document.parse."}}

_SOURCE_LOCATION_OUT = {
    "type": "object",
    "properties": {
        "type": {"type": "string", "enum": ["pdf", "docx", "pptx", "unknown"]},
        "page": {"type": ["integer", "null"]},
        "slide": {"type": ["integer", "null"]},
        "slide_start": {"type": ["integer", "null"]},
        "slide_end": {"type": ["integer", "null"]},
    },
    "required": ["type"],
}

_STATUS_OUT = {
    "type": "object",
    "properties": {
        "document_id": {"type": "string"},
        "status": {"type": "string", "enum": ["queued", "processing", "completed", "failed"]},
        "page_count": {"type": "integer"},
        "section_count": {"type": "integer"},
        "figure_count": {"type": "integer"},
        "error_message": {"type": ["string", "null"]},
        "created_at": {"type": "string"},
        "updated_at": {"type": "string"},
    },
    "required": ["document_id", "status"],
}

_HTTP_ERROR = "agtools.http_error/v1"
_PARSE_JOB_ERROR = "agtools.parse_job/v1"
_DK_ERROR = "agtools.dk_error/v1"


# --- dk/v1 and r3-office/v1 shapes (R2.1 `ec158fe`) ----------------------- #

_DK_DOC_ID_IN = {
    "document_id": {
        "type": "string",
        "minLength": 3,
        "maxLength": 96,
        "description": "Document id returned by POST /api/v1/knowledge/documents.",
    }
}

_DK_REF_OUT = {
    "type": "object",
    "properties": {
        "namespace": {
            "type": "string",
            "enum": ["agtools", "workspace", "session_attachment", "artifact", "external"],
        },
        "document_id": {"type": "string"},
        "name": {"type": "string"},
        "mime_type": {"type": "string"},
        "revision": {"type": "integer"},
        "content_hash": {"type": "string"},
        "size_bytes": {"type": "integer"},
        "status": {"type": "string", "enum": ["current", "superseded", "deleted"]},
        "index_state": {"type": ["string", "null"], "enum": ["PENDING", "INDEXING", "READY", "STALE", "FAILED", None]},
        "metadata": {"type": "object"},
    },
    "required": ["document_id", "name", "mime_type", "revision"],
}

_DK_BLOCK_IN = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["heading", "paragraph", "bullets", "table", "image", "page_break"]},
        "text": {"type": "string"},
        "level": {"type": "integer", "minimum": 1, "maximum": 9},
        "bullets": {"type": "array", "items": {"type": "string"}},
        "rows": {"type": "array", "items": {"type": "array"}},
        "header_rows": {"type": "integer", "minimum": 0, "maximum": 5},
        "image_base64": {"type": "string"},
        "asset_id": {"type": "string"},
        "width_cm": {"type": "number"},
        "caption": {"type": "string"},
    },
    "required": ["kind"],
}

_DK_CREATE_OUT = {
    "type": "object",
    "properties": {
        "contract_version": {"type": "string"},
        "document": _DK_REF_OUT,
        "created": {"type": "boolean"},
        "warnings": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["document"],
}

_DK_READ_OUT = {
    "type": "object",
    "properties": {
        "contract_version": {"type": "string"},
        "document": _DK_REF_OUT,
        "mode": {"type": "string"},
        "nodes": {"type": "array", "items": {"type": "object"}},
        "citations": {"type": "array", "items": {"type": "object"}},
        "truncated": {"type": "boolean"},
        "next_cursor": {"type": ["string", "null"]},
        "warnings": {"type": "array", "items": {"type": "string"}},
        "stats": {"type": "object"},
    },
    "required": ["document", "nodes"],
}

_R3_OFFICE_OUT = {
    "type": "object",
    "properties": {
        "capability": {"type": "string"},
        "ok": {"type": "boolean", "const": True},
        "adapter": {"type": "string", "const": "runtime"},
        "untrusted": {"type": "boolean"},
        "data": {"type": "object"},
    },
    "required": ["capability", "ok", "data"],
}


def _spec(
    *,
    name: str,
    namespace: str,
    capability: str,
    permission: str,
    side_effect: str,
    timeout_seconds: float,
    error_contract: str,
    approval_required: bool,
    description: str,
    input_schema: Dict[str, Any],
    output_schema: Dict[str, Any],
    method: str,
    path: str,
    request_body: str,
    response_body: str,
    auth: str = "caller",
    document_scoped: bool = True,
    response_content_type: str = "application/json",
    aliases: Sequence[Tuple[str, str]] = (),
    path_params: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Build one catalog entry (the unified spec plus AGTools transport details)."""
    return {
        "spec": {
            "name": name,
            "namespace": namespace,
            "version": "1.0.0",
            "description": description,
            "input_schema": input_schema,
            "output_schema": output_schema,
            "capability": capability,
            "permission": permission,
            "side_effect": side_effect,
            "timeout_seconds": timeout_seconds,
            "error_contract": copy.deepcopy(dict(ERROR_CONTRACTS[error_contract])),
            "approval_required": approval_required,
            "source": PROVIDER,
        },
        "binding": {
            "name": name,
            "method": method,
            "path": path,
            "request_body": request_body,
            "response_body": response_body,
            "response_content_type": response_content_type,
            "auth": auth,
            "document_scoped": document_scoped,
            "aliases": [{"method": m, "path": p} for m, p in aliases],
            "path_params": dict(path_params or {}),
            "description": description,
        },
    }


_CATALOG: Tuple[Dict[str, Any], ...] = (
    _spec(
        name="document.parse",
        namespace="agtools",
        capability="document.ingest.parse",
        permission="write",
        side_effect="write",
        timeout_seconds=120,
        error_contract=_PARSE_JOB_ERROR,
        approval_required=False,
        description=(
            "Upload a PDF, DOCX or PPTX (max 100MB, 500 pages) and start asynchronous parsing. "
            "Returns 202 with a document_id; parsing progress is read through document.status."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "file": {"type": "string", "format": "binary", "description": "Document bytes (multipart/form-data)."},
            },
            "required": ["file"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "document_id": {"type": "string"},
                "filename": {"type": "string"},
                "status": {"type": "string", "enum": ["queued", "processing", "completed", "failed"]},
                "message": {"type": "string"},
            },
            "required": ["document_id", "filename", "status"],
        },
        method="POST",
        path="/api/v1/documents",
        request_body="multipart/form-data",
        response_body="json",
        document_scoped=False,
    ),
    _spec(
        name="document.get",
        namespace="agtools",
        capability="document.metadata.read",
        permission="read",
        side_effect="read",
        timeout_seconds=10,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description="Read parsed document metadata, status and page/section/figure counts.",
        input_schema={"type": "object", "properties": dict(_DOC_ID_IN), "required": ["doc_id"]},
        output_schema=_STATUS_OUT,
        method="GET",
        path="/api/v1/documents/{id}",
        request_body="none",
        response_body="json",
        path_params={"doc_id": "id"},
    ),
    _spec(
        name="document.status",
        namespace="agtools",
        capability="document.job.status",
        permission="read",
        side_effect="read",
        timeout_seconds=10,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description="Poll the asynchronous parse job of a document (queued, processing, completed, failed).",
        input_schema={"type": "object", "properties": dict(_DOC_ID_IN), "required": ["doc_id"]},
        output_schema=_STATUS_OUT,
        method="GET",
        path="/api/v1/documents/{id}/status",
        request_body="none",
        response_body="json",
        path_params={"doc_id": "id"},
    ),
    _spec(
        name="document.get_outline",
        namespace="agtools",
        capability="document.structure.outline",
        permission="read",
        side_effect="read",
        timeout_seconds=10,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description="Read the hierarchical section outline (chapter to subsection) of a parsed document.",
        input_schema={
            "type": "object",
            "properties": {
                **_DOC_ID_IN,
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
            "required": ["doc_id"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "document_id": {"type": "string"},
                "status": {"type": "string"},
                "sections": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "section_id": {"type": "string"},
                            "parent_id": {"type": ["string", "null"]},
                            "title": {"type": "string"},
                            "level": {"type": "integer"},
                            "source": _SOURCE_LOCATION_OUT,
                        },
                        "required": ["section_id", "title"],
                    },
                },
            },
            "required": ["document_id", "sections"],
        },
        method="GET",
        path="/api/v1/documents/{id}/outline",
        request_body="none",
        response_body="json",
        path_params={"doc_id": "id"},
    ),
    _spec(
        name="document.get_text",
        namespace="agtools",
        capability="document.text.read",
        permission="read",
        side_effect="read",
        timeout_seconds=20,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description="Read the complete parsed body of a document as Markdown. Prefer outline/chunk reads for large documents.",
        input_schema={"type": "object", "properties": dict(_DOC_ID_IN), "required": ["doc_id"]},
        output_schema={
            "type": "object",
            "properties": {"document_id": {"type": "string"}, "text": {"type": "string"}},
            "required": ["document_id", "text"],
        },
        method="GET",
        path="/api/v1/documents/{id}/text",
        request_body="none",
        response_body="json",
        path_params={"doc_id": "id"},
    ),
    _spec(
        name="document.read_section",
        namespace="agtools",
        capability="document.structure.section",
        permission="read",
        side_effect="read",
        timeout_seconds=10,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description="Read one section body together with its linked figure ids and source page/slide.",
        input_schema={
            "type": "object",
            "properties": {**_DOC_ID_IN, "section_id": {"type": "string"}},
            "required": ["doc_id", "section_id"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "section_id": {"type": "string"},
                "parent_id": {"type": ["string", "null"]},
                "title": {"type": "string"},
                "level": {"type": "integer"},
                "content": {"type": "string"},
                "figure_ids": {"type": "array", "items": {"type": "string"}},
                "table_count": {"type": "integer"},
                "source": _SOURCE_LOCATION_OUT,
            },
            "required": ["section_id", "title", "content"],
        },
        method="GET",
        path="/api/v1/documents/{id}/sections/{section_id}",
        request_body="none",
        response_body="json",
        path_params={"doc_id": "id"},
    ),
    _spec(
        name="document.list_chunks",
        namespace="agtools",
        capability="document.chunk.list",
        permission="read",
        side_effect="read",
        timeout_seconds=15,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description="Enumerate the token-bounded chunks of a document in parser order, with a stable snapshot cursor.",
        input_schema={
            "type": "object",
            "properties": {
                **_DOC_ID_IN,
                "cursor": {"type": "string", "description": "next_cursor from the previous page."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
            "required": ["doc_id"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "document_id": {"type": "string"},
                "snapshot_id": {"type": "string"},
                "parser_version": {"type": "string"},
                "total_chunks": {"type": "integer"},
                "chunks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "chunk_id": {"type": "string"},
                            "section_id": {"type": ["string", "null"]},
                            "source": _SOURCE_LOCATION_OUT,
                            "token_count": {"type": "integer"},
                            "prompt_units": {"type": "integer"},
                            "content_hash": {"type": "string"},
                        },
                        "required": ["chunk_id", "token_count"],
                    },
                },
                "next_cursor": {"type": ["string", "null"]},
            },
            "required": ["document_id", "snapshot_id", "total_chunks", "chunks"],
        },
        method="GET",
        path="/api/v1/documents/{id}/chunks",
        request_body="none",
        response_body="json",
        path_params={"doc_id": "id"},
    ),
    _spec(
        name="document.read_chunk",
        namespace="agtools",
        capability="document.chunk.read",
        permission="read",
        side_effect="read",
        timeout_seconds=10,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description="Read the full text of one chunk, with its section, figure ids and source location.",
        input_schema={
            "type": "object",
            "properties": {**_DOC_ID_IN, "chunk_id": {"type": "string"}},
            "required": ["doc_id", "chunk_id"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "chunk_id": {"type": "string"},
                "document_id": {"type": "string"},
                "parent_section_id": {"type": ["string", "null"]},
                "content": {"type": "string"},
                "figure_ids": {"type": "array", "items": {"type": "string"}},
                "source": _SOURCE_LOCATION_OUT,
                "token_count": {"type": "integer"},
            },
            "required": ["chunk_id", "content"],
        },
        method="GET",
        path="/api/v1/documents/{id}/chunks/{chunk_id}",
        request_body="none",
        response_body="json",
        path_params={"doc_id": "id"},
    ),
    _spec(
        name="document.get_figure",
        namespace="agtools",
        capability="document.figure.read",
        permission="read",
        side_effect="read",
        timeout_seconds=10,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description="Read metadata, caption and page/slide reference of one figure, chart or rendered slide.",
        input_schema={
            "type": "object",
            "properties": {**_DOC_ID_IN, "figure_id": {"type": "string"}},
            "required": ["doc_id", "figure_id"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "figure_id": {"type": "string"},
                "document_id": {"type": "string"},
                "page_or_slide": {"type": "integer"},
                "asset_id": {"type": "string"},
                "caption": {"type": ["string", "null"]},
                "visual_description": {"type": ["string", "null"]},
                "analysis_status": {
                    "type": "string",
                    "enum": ["not_requested", "processing", "completed", "failed"],
                },
                "source_type": {
                    "type": "string",
                    "enum": ["embedded_image", "slide_render", "page_render", "chart"],
                },
            },
            "required": ["figure_id", "asset_id", "page_or_slide"],
        },
        method="GET",
        path="/api/v1/documents/{id}/figures/{figure_id}",
        request_body="none",
        response_body="json",
        path_params={"doc_id": "id"},
    ),
    _spec(
        name="document.get_figure_asset",
        namespace="agtools",
        capability="document.asset.read",
        permission="read",
        side_effect="read",
        timeout_seconds=30,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description="Stream the original binary of a figure or the high-resolution render of a page/slide.",
        input_schema={
            "type": "object",
            "properties": {**_DOC_ID_IN, "figure_id": {"type": "string"}},
            "required": ["doc_id", "figure_id"],
        },
        output_schema={"type": "string", "format": "binary", "description": "Image bytes (image/png, image/jpeg, ...)."},
        method="GET",
        path="/api/v1/documents/{id}/figures/{figure_id}/asset",
        request_body="none",
        response_body="binary",
        response_content_type="image/*",
        aliases=(("GET", "/api/v1/documents/{id}/assets/{asset_id}"),),
        path_params={"doc_id": "id", "figure_id": "figure_id"},
    ),
    _spec(
        name="document.get_manifest",
        namespace="agtools",
        capability="document.manifest.read",
        permission="read",
        side_effect="read",
        timeout_seconds=15,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description="Read the document manifest: asset catalogue with checksums and parser metadata.",
        input_schema={"type": "object", "properties": dict(_DOC_ID_IN), "required": ["doc_id"]},
        output_schema={"type": "object", "description": "Manifest document; keys are parser-version specific."},
        method="GET",
        path="/api/v1/documents/{id}/manifest",
        request_body="none",
        response_body="json",
        path_params={"doc_id": "id"},
    ),
    _spec(
        name="document.search",
        namespace="agtools",
        capability="workspace.rag.search",
        permission="read",
        side_effect="read",
        timeout_seconds=30,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description=(
            "Hybrid retrieval inside one parsed document: SQLite FTS5/BM25 keyword search fused with a "
            "vector index by reciprocal rank, returning snippets with source page/slide and figure ids."
        ),
        input_schema={
            "type": "object",
            "properties": {
                **_DOC_ID_IN,
                "query": {"type": "string", "minLength": 1, "maxLength": 4000},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
                "token_budget": {
                    "type": "integer",
                    "minimum": 64,
                    "maximum": 262144,
                    "description": "Optional context budget; snippet length is allocated from it.",
                },
            },
            "required": ["doc_id", "query"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "document_id": {"type": "string"},
                "query": {"type": "string"},
                "total_matches": {"type": "integer"},
                "results": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "chunk_id": {"type": "string"},
                            "section_id": {"type": ["string", "null"]},
                            "snippet": {"type": "string"},
                            "score": {"type": "number"},
                            "source": _SOURCE_LOCATION_OUT,
                            "figure_ids": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["chunk_id", "snippet"],
                    },
                },
            },
            "required": ["document_id", "query", "results"],
        },
        method="POST",
        path="/api/v1/documents/{id}/search",
        request_body="json",
        response_body="json",
        path_params={"doc_id": "id"},
    ),
    _spec(
        name="docx.to_markdown",
        namespace="agtools",
        capability="document.convert.docx_to_markdown",
        permission="read",
        side_effect="read",
        timeout_seconds=25,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description=(
            "Convert an already uploaded DOCX document into clean Markdown, preserving headings, tables "
            "and figure references. Read-only: it writes nothing."
        ),
        input_schema={
            "type": "object",
            "properties": {
                **_DOC_ID_IN,
                "table_mode": {"type": "string", "enum": ["auto", "gfm", "html"], "default": "auto"},
                "image_mode": {"type": "string", "enum": ["assets", "base64", "none"], "default": "none"},
                "max_chars": {"type": "integer", "minimum": 500, "maximum": 100000, "default": 20000},
            },
            "required": ["doc_id"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "doc_id": {"type": "string"},
                "filename": {"type": "string"},
                "markdown": {"type": "string"},
                "chars": {"type": "integer"},
                "total_chars": {"type": "integer"},
                "truncated": {"type": "boolean"},
                "stats": {"type": "object"},
                "sections": {"type": "array", "items": {"type": "object"}},
                "meta": {"type": "object"},
            },
            "required": ["doc_id", "markdown", "truncated"],
        },
        method="POST",
        path="/api/v1/tools/docx-to-md/by-doc",
        request_body="json",
        response_body="json",
        path_params={"doc_id": "doc_id (body field)"},
    ),
    _spec(
        name="docx.to_markdown_upload",
        namespace="agtools",
        capability="document.convert.docx_to_markdown_inline",
        permission="read",
        side_effect="read",
        timeout_seconds=60,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description=(
            "Convert an uploaded DOCX file straight to Markdown in one call, without storing a document. "
            "Separate capability from docx.to_markdown because the result has no document id, so its "
            "figures and chunks cannot be referenced later."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "file": {"type": "string", "format": "binary"},
                "table_mode": {"type": "string", "enum": ["auto", "gfm", "html"], "default": "auto"},
                "image_mode": {"type": "string", "enum": ["assets", "base64", "none"], "default": "assets"},
                "response_format": {"type": "string", "enum": ["json", "zip"], "default": "json"},
                "include_previews": {"type": "boolean", "default": False},
            },
            "required": ["file"],
        },
        output_schema={
            "description": "Markdown conversion report (json) or a zip archive of Markdown plus extracted assets.",
            "oneOf": [
                {
                    "type": "object",
                    "properties": {
                        "filename": {"type": "string"},
                        "markdown": {"type": "string"},
                        "stats": {"type": "object"},
                        "sections": {"type": "array", "items": {"type": "object"}},
                        "figures": {"type": "array", "items": {"type": "object"}},
                    },
                },
                {"type": "string", "format": "binary"},
            ],
        },
        method="POST",
        path="/api/v1/tools/docx-to-md",
        request_body="multipart/form-data",
        response_body="json_or_zip",
        document_scoped=False,
    ),
    _spec(
        name="docx.from_markdown",
        namespace="agtools",
        capability="document.convert.markdown_to_docx",
        permission="write",
        side_effect="write",
        timeout_seconds=30,
        error_contract=_HTTP_ERROR,
        approval_required=True,
        description=(
            "Render Markdown (headings, tables, lists, code blocks) into a Word .docx. When return_format is "
            "'json' the file is kept for download for 24h and a markdown_link is returned. This is the only "
            "AGTools capability that persists a file, so an R3 workflow must obtain human approval first."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "markdown": {"type": "string", "minLength": 1, "maxLength": 400000},
                "filename": {"type": "string", "maxLength": 160, "default": "document.docx"},
                "title": {"type": ["string", "null"], "maxLength": 200},
                "return_format": {"type": "string", "enum": ["json", "docx"], "default": "json"},
            },
            "required": ["markdown"],
        },
        output_schema={
            "description": "JSON descriptor (return_format=json) or the .docx binary (return_format=docx).",
            "oneOf": [
                {
                    "type": "object",
                    "properties": {
                        "file_id": {"type": "string"},
                        "filename": {"type": "string"},
                        "size_bytes": {"type": "integer"},
                        "download_path": {"type": "string"},
                        "download_url": {"type": "string"},
                        "markdown_link": {"type": "string"},
                        "stats": {"type": "object"},
                        "meta": {"type": "object"},
                    },
                    "required": ["file_id", "filename", "download_path"],
                },
                {"type": "string", "format": "binary"},
            ],
        },
        method="POST",
        path="/api/v1/tools/md-to-docx",
        request_body="json",
        response_body="json_or_docx",
        document_scoped=False,
    ),
    _spec(
        name="docx.download",
        namespace="agtools",
        capability="document.generated_file.read",
        permission="read",
        side_effect="read",
        timeout_seconds=15,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description="Download a generated .docx produced by docx.from_markdown while it is still retained (24h TTL).",
        input_schema={
            "type": "object",
            "properties": {"file_id": {"type": "string"}},
            "required": ["file_id"],
        },
        output_schema={"type": "string", "format": "binary", "description": ".docx bytes"},
        method="GET",
        path="/api/v1/tools/md-to-docx/{file_id}",
        request_body="none",
        response_body="binary",
        response_content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        document_scoped=False,
    ),
    _spec(
        name="web.search",
        namespace="agtools",
        capability="web.search",
        permission="write",
        side_effect="external",
        timeout_seconds=20,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description=(
            "Search the live web (SearXNG and fallbacks) for current facts, news and external references. "
            "Results are cached per tenant/owner; the snippet size follows the context budget when given."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": 200},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
                "lang": {"type": "string", "maxLength": 16, "default": "auto"},
                "category": {"type": "string", "enum": ["general", "news"], "default": "general"},
                "time_range": {"type": "string", "enum": ["all", "day", "week", "month"], "default": "all"},
                "max_snippet_chars": {"type": "integer", "minimum": 100, "maximum": 3000, "default": 800},
                "bypass_cache": {"type": "boolean", "default": False},
                "token_budget": {"type": "integer", "minimum": 64, "maximum": 131072},
            },
            "required": ["query"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "provider": {"type": "string"},
                "total_results": {"type": "integer"},
                "results": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "url": {"type": "string"},
                            "snippet": {"type": "string"},
                        },
                        "required": ["title", "url"],
                    },
                },
                "cached": {"type": "boolean"},
            },
            "required": ["results"],
        },
        method="POST",
        path="/api/v1/web/search",
        request_body="json",
        response_body="json",
        document_scoped=False,
    ),
    _spec(
        name="web.fetch",
        namespace="agtools",
        capability="web.fetch",
        permission="write",
        side_effect="external",
        timeout_seconds=30,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description=(
            "Fetch one public URL (SSRF-guarded, 1MB ceiling) and return its readable text. Short client-side "
            "rendered pages fall back to a bounded headless Chromium render."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "url": {"type": "string", "minLength": 3, "maxLength": 500},
                "max_chars": {"type": "integer", "minimum": 500, "maximum": 100000, "default": 8000},
            },
            "required": ["url"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "status_code": {"type": "integer"},
                "title": {"type": "string"},
                "content": {"type": "string"},
                "truncated": {"type": "boolean"},
                "rendered_js": {"type": "boolean"},
                "meta": {"type": "object"},
            },
            "required": ["url", "content"],
        },
        method="POST",
        path="/api/v1/web/fetch",
        request_body="json",
        response_body="json",
        document_scoped=False,
    ),
    _spec(
        name="tools.manifest",
        namespace="agtools",
        capability="registry.tool_manifest.read",
        permission="read",
        side_effect="read",
        timeout_seconds=10,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description=(
            "Read the AGCore v1 declarative tool manifest published by AGTools (per-tool ON/OFF state). "
            "Use it to cross-check which AGTools tools the platform currently advertises."
        ),
        input_schema={"type": "object", "properties": {}},
        output_schema={
            "type": "object",
            "properties": {
                "schema": {"type": "integer"},
                "provider": {"type": "string"},
                "version": {"type": "string"},
                "tools": {"type": "array", "items": {"type": "object"}},
            },
            "required": ["schema", "provider", "tools"],
        },
        method="GET",
        path="/api/v1/tools/manifest",
        request_body="none",
        response_body="json",
        document_scoped=False,
    ),
    # --------------------------------------------------------------------- #
    # R2.1 `dk/v1` document knowledge surface and `r3-office/v1` office
    # surface. Both arrived with `feat/r21-document-knowledge-engine`
    # (`ec158fe`) and are described here by INT-01 so the R3 manifest stays
    # route-true: every public route a planner can call is in this catalog.
    # --------------------------------------------------------------------- #
    _spec(
        name="knowledge.manifest",
        namespace="agtools",
        capability="knowledge.contract.manifest",
        permission="read",
        side_effect="read",
        timeout_seconds=10,
        error_contract=_DK_ERROR,
        approval_required=False,
        description=(
            "Read the dk/v1 knowledge manifest: accepted formats and their read/write depth, search modes, "
            "vision availability and the enforced limits. Check it before planning a conversion or a search mode."
        ),
        input_schema={"type": "object", "properties": {}},
        output_schema={
            "type": "object",
            "properties": {
                "contract_version": {"type": "string"},
                "contracts_accepted": {"type": "array", "items": {"type": "string"}},
                "extensions": {"type": "array", "items": {"type": "string"}},
                "service": {"type": "string"},
                "build": {"type": "string"},
                "generated_at": {"type": "string"},
                "formats": {"type": "array", "items": {"type": "object"}},
                "search": {"type": "object"},
                "vision": {"type": "object"},
                "limits": {"type": "object"},
            },
            "required": ["contract_version", "formats", "search", "vision", "limits"],
        },
        method="GET",
        path="/api/v1/knowledge/manifest",
        request_body="none",
        response_body="json",
        document_scoped=False,
    ),
    _spec(
        name="knowledge.upload",
        namespace="agtools",
        capability="knowledge.document.store",
        permission="write",
        side_effect="write",
        timeout_seconds=180,
        error_contract=_DK_ERROR,
        approval_required=False,
        description=(
            "Upload PDF, DOCX, XLSX, PPTX, TXT, CSV or an image (one file) into the dk/v1 store, index it and "
            "return the revision-pinned document reference. The bytes stay in this service; the owner is taken from the caller."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "file": {"type": "string", "format": "binary", "description": "Document bytes (multipart/form-data)."},
            },
            "required": ["file"],
        },
        output_schema=_DK_CREATE_OUT,
        method="POST",
        path="/api/v1/knowledge/documents",
        request_body="multipart/form-data",
        response_body="json",
        document_scoped=False,
    ),
    _spec(
        name="knowledge.create_from_blocks",
        namespace="agtools",
        capability="knowledge.document.compose",
        permission="write",
        side_effect="write",
        timeout_seconds=60,
        error_contract=_DK_ERROR,
        approval_required=False,
        description=(
            "Create a document from structured blocks (heading, paragraph, bullets, table, image, page_break) in a "
            "chosen format instead of uploading bytes. An optional template_document_id keeps a template's styles."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "minLength": 1, "maxLength": 256},
                "mime_type": {"type": "string", "description": "Target mime type (docx, pptx, xlsx, ...)."},
                "blocks": {"type": "array", "items": _DK_BLOCK_IN},
                "template_document_id": {"type": ["string", "null"]},
                "metadata": {"type": "object"},
                "overwrite_document_id": {"type": ["string", "null"]},
            },
            "required": ["name", "mime_type"],
        },
        output_schema=_DK_CREATE_OUT,
        method="POST",
        path="/api/v1/knowledge/documents/from-blocks",
        request_body="json",
        response_body="json",
        document_scoped=False,
    ),
    _spec(
        name="knowledge.list",
        namespace="agtools",
        capability="knowledge.document.list",
        permission="read",
        side_effect="read",
        timeout_seconds=10,
        error_contract=_DK_ERROR,
        approval_required=False,
        description=(
            "List the documents visible to the caller (own tenant/owner only; an admin scope sees all) with their "
            "current revision reference."
        ),
        input_schema={
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100}},
        },
        output_schema={
            "type": "object",
            "properties": {
                "contract_version": {"type": "string"},
                "documents": {"type": "array", "items": _DK_REF_OUT},
            },
            "required": ["contract_version", "documents"],
        },
        method="GET",
        path="/api/v1/knowledge/documents",
        request_body="none",
        response_body="json",
        document_scoped=False,
    ),
    _spec(
        name="knowledge.get",
        namespace="agtools",
        capability="knowledge.document.metadata.read",
        permission="read",
        side_effect="read",
        timeout_seconds=10,
        error_contract=_DK_ERROR,
        approval_required=False,
        description="Read one document reference (metadata, revision, content hash, index state) at the current or a pinned revision.",
        input_schema={
            "type": "object",
            "properties": {
                **_DK_DOC_ID_IN,
                "revision": {"type": ["integer", "null"], "minimum": 0},
            },
            "required": ["document_id"],
        },
        output_schema={
            "type": "object",
            "properties": {"contract_version": {"type": "string"}, "document": _DK_REF_OUT},
            "required": ["document", "document_id"],
        },
        method="GET",
        path="/api/v1/knowledge/documents/{document_id}",
        request_body="none",
        response_body="json",
        path_params={"document_id": "document_id"},
    ),
    _spec(
        name="knowledge.download",
        namespace="agtools",
        capability="knowledge.document.download",
        permission="read",
        side_effect="read",
        timeout_seconds=30,
        error_contract=_DK_ERROR,
        approval_required=False,
        description="Download the stored bytes of a document revision (inline, with its own mime type).",
        input_schema={
            "type": "object",
            "properties": {
                **_DK_DOC_ID_IN,
                "revision": {"type": ["integer", "null"], "minimum": 0},
            },
            "required": ["document_id"],
        },
        output_schema={"type": "string", "format": "binary", "description": "Document bytes in the revision's mime type."},
        method="GET",
        path="/api/v1/knowledge/documents/{document_id}/content",
        request_body="none",
        response_body="binary",
        path_params={"document_id": "document_id"},
    ),
    _spec(
        name="knowledge.read",
        namespace="agtools",
        capability="knowledge.document.read",
        permission="read",
        side_effect="read",
        timeout_seconds=45,
        error_contract=_DK_ERROR,
        approval_required=False,
        description=(
            "Read a stored document through one of the read modes (full, outline, pages, section, sheet, slide, "
            "excerpt) with citations and a bounded character/row budget instead of fetching the raw bytes."
        ),
        input_schema={
            "type": "object",
            "properties": {
                **_DK_DOC_ID_IN,
                "revision": {"type": ["integer", "null"], "minimum": 0},
                "mode": {"type": "string", "enum": ["outline", "full", "pages", "section", "sheet", "slide", "excerpt"], "default": "full"},
                "pages": {"type": "array", "items": {"type": "integer"}},
                "slide": {"type": ["integer", "null"]},
                "sheet": {"type": ["string", "null"]},
                "range": {"type": ["string", "null"], "description": "Cell range for sheet mode."},
                "section": {"type": ["string", "null"]},
                "max_chars": {"type": "integer", "minimum": 256, "maximum": 400000, "default": 40000},
                "max_rows": {"type": "integer", "minimum": 1, "maximum": 20000, "default": 500},
                "include_tables": {"type": "boolean", "default": True},
                "include_images": {"type": "boolean", "default": False},
                "include_notes": {"type": "boolean", "default": True},
                "cursor": {"type": ["string", "null"]},
            },
            "required": ["document_id"],
        },
        output_schema=_DK_READ_OUT,
        method="POST",
        path="/api/v1/knowledge/read",
        request_body="json",
        response_body="json",
    ),
    _spec(
        name="knowledge.read_inline",
        namespace="agtools",
        capability="knowledge.document.read_inline",
        permission="read",
        side_effect="read",
        timeout_seconds=45,
        error_contract=_DK_ERROR,
        approval_required=False,
        description=(
            "Read caller-supplied bytes (base64 workspace blob or session attachment) with the same read modes and "
            "citations, without storing a second copy in AGTools."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "content_base64": {"type": "string"},
                "name": {"type": "string", "minLength": 1, "maxLength": 512},
                "mime_type": {"type": "string"},
                "request": {"type": "object", "description": "A ReadRequest without an id: mode, pages, max_chars, ..."},
            },
            "required": ["content_base64", "name", "mime_type", "request"],
        },
        output_schema=_DK_READ_OUT,
        method="POST",
        path="/api/v1/knowledge/read-inline",
        request_body="json",
        response_body="json",
        document_scoped=False,
    ),
    _spec(
        name="knowledge.search",
        namespace="agtools",
        capability="knowledge.retrieval.search",
        permission="read",
        side_effect="read",
        timeout_seconds=45,
        error_contract=_DK_ERROR,
        approval_required=False,
        description=(
            "Federated retrieval over the caller's dk/v1 store: keyword, vector or hybrid mode with metadata filters, "
            "returning cited excerpts. A degraded mode is reported (degraded/degradation_reason), never faked."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": 4000},
                "mode": {"type": "string", "enum": ["keyword", "vector", "hybrid"], "default": "hybrid"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 50, "default": 8},
                "filters": {"type": "object"},
                "document_ids": {"type": "array", "items": {"type": "string"}},
                "allow_degraded": {"type": "boolean", "default": True},
                "rerank": {"type": "boolean", "default": True},
            },
            "required": ["query"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "contract_version": {"type": "string"},
                "query": {"type": "string"},
                "mode_requested": {"type": "string"},
                "mode_effective": {"type": "string"},
                "degraded": {"type": "boolean"},
                "degradation_reason": {"type": ["string", "null"]},
                "provider_status": {"type": "object"},
                "total_matches": {"type": "integer"},
                "results": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "hit_id": {"type": "string"},
                            "document": _DK_REF_OUT,
                            "excerpt": {"type": "string"},
                            "score": {"type": "number"},
                            "matched_by": {"type": "array", "items": {"type": "string"}},
                            "citation": {"type": ["object", "null"]},
                        },
                        "required": ["hit_id", "excerpt"],
                    },
                },
            },
            "required": ["query", "mode_effective", "degraded", "results"],
        },
        method="POST",
        path="/api/v1/knowledge/search",
        request_body="json",
        response_body="json",
        document_scoped=False,
    ),
    _spec(
        name="knowledge.update",
        namespace="agtools",
        capability="knowledge.document.update",
        permission="write",
        side_effect="write",
        timeout_seconds=60,
        error_contract=_DK_ERROR,
        approval_required=False,
        description=(
            "Apply structured edit operations (replace_text, insert/delete paragraph, set_cell, add_slide, ...) to a "
            "document and store the result as a new revision. expected_revision makes the write optimistic-concurrency safe."
        ),
        input_schema={
            "type": "object",
            "properties": {
                **_DK_DOC_ID_IN,
                "expected_revision": {"type": ["integer", "null"], "minimum": 0},
                "operations": {"type": "array", "items": {"type": "object"}, "minItems": 1, "maxItems": 200},
                "dry_run": {"type": "boolean", "default": False},
                "output_name": {"type": ["string", "null"], "maxLength": 256},
            },
            "required": ["document_id", "operations"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "contract_version": {"type": "string"},
                "document": _DK_REF_OUT,
                "previous_revision": {"type": "integer"},
                "applied": {"type": "array", "items": {"type": "string"}},
                "skipped": {"type": "array", "items": {"type": "string"}},
                "dry_run": {"type": "boolean"},
                "warnings": {"type": "array", "items": {"type": "string"}},
                "diff_summary": {"type": "string"},
            },
            "required": ["document", "applied"],
        },
        method="POST",
        path="/api/v1/knowledge/documents/{document_id}/update",
        request_body="json",
        response_body="json",
        path_params={"document_id": "document_id"},
    ),
    _spec(
        name="knowledge.revisions",
        namespace="agtools",
        capability="knowledge.document.revisions",
        permission="read",
        side_effect="read",
        timeout_seconds=10,
        error_contract=_DK_ERROR,
        approval_required=False,
        description="List the revision history of a document (current revision plus every stored revision with its hash and size).",
        input_schema={"type": "object", "properties": dict(_DK_DOC_ID_IN), "required": ["document_id"]},
        output_schema={
            "type": "object",
            "properties": {
                "contract_version": {"type": "string"},
                "document_id": {"type": "string"},
                "current_revision": {"type": "integer"},
                "revisions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "revision": {"type": "integer"},
                            "name": {"type": "string"},
                            "content_hash": {"type": "string"},
                            "size_bytes": {"type": "integer"},
                            "created_at": {"type": "string"},
                        },
                        "required": ["revision", "content_hash"],
                    },
                },
            },
            "required": ["document_id", "current_revision", "revisions"],
        },
        method="GET",
        path="/api/v1/knowledge/documents/{document_id}/revisions",
        request_body="none",
        response_body="json",
        path_params={"document_id": "document_id"},
    ),
    _spec(
        name="knowledge.rollback",
        namespace="agtools",
        capability="knowledge.document.rollback",
        permission="write",
        side_effect="write",
        timeout_seconds=30,
        error_contract=_DK_ERROR,
        approval_required=False,
        description=(
            "Restore a stored revision as the new current revision. History is kept, so the revision that was current "
            "before the rollback can be restored again; expected_revision guards against a concurrent edit."
        ),
        input_schema={
            "type": "object",
            "properties": {
                **_DK_DOC_ID_IN,
                "to_revision": {"type": "integer", "minimum": 1},
                "expected_revision": {"type": ["integer", "null"], "minimum": 1},
            },
            "required": ["document_id", "to_revision"],
        },
        output_schema=_DK_CREATE_OUT,
        method="POST",
        path="/api/v1/knowledge/documents/{document_id}/rollback",
        request_body="none",
        response_body="json",
        path_params={"document_id": "document_id"},
    ),
    _spec(
        name="knowledge.validate",
        namespace="agtools",
        capability="knowledge.document.validate",
        permission="read",
        side_effect="read",
        timeout_seconds=60,
        error_contract=_DK_ERROR,
        approval_required=False,
        description=(
            "Run the integrity checks on a stored revision (hash, container parts, structure) and report each check. "
            "deep=false skips the expensive content pass."
        ),
        input_schema={
            "type": "object",
            "properties": {
                **_DK_DOC_ID_IN,
                "revision": {"type": ["integer", "null"], "minimum": 0},
                "deep": {"type": "boolean", "default": True},
            },
            "required": ["document_id"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "contract_version": {"type": "string"},
                "document": _DK_REF_OUT,
                "ok": {"type": "boolean"},
                "checks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "ok": {"type": "boolean"},
                            "detail": {"type": "string"},
                        },
                        "required": ["name", "ok"],
                    },
                },
                "errors": {"type": "array", "items": {"type": "object"}},
            },
            "required": ["document", "ok", "checks"],
        },
        method="POST",
        path="/api/v1/knowledge/documents/{document_id}/validate",
        request_body="json",
        response_body="json",
        path_params={"document_id": "document_id"},
    ),
    _spec(
        name="knowledge.delete",
        namespace="agtools",
        capability="knowledge.document.delete",
        permission="write",
        side_effect="destructive",
        timeout_seconds=30,
        error_contract=_DK_ERROR,
        approval_required=True,
        description=(
            "Delete a stored document and its revisions and index entries. There is no revision to roll back to "
            "afterwards, so an R3 workflow must obtain human approval before calling this."
        ),
        input_schema={"type": "object", "properties": dict(_DK_DOC_ID_IN), "required": ["document_id"]},
        output_schema={"type": "object", "properties": {}, "description": "204 No Content; the body is empty."},
        method="DELETE",
        path="/api/v1/knowledge/documents/{document_id}",
        request_body="none",
        response_body="none",
        path_params={"document_id": "document_id"},
    ),
    _spec(
        name="knowledge.vision_analyze",
        namespace="agtools",
        capability="knowledge.vision.analyze",
        permission="write",
        side_effect="external",
        timeout_seconds=60,
        error_contract=_DK_ERROR,
        approval_required=False,
        description=(
            "Describe one image through the capability-driven vision engine (image_base64 plus an optional prompt). "
            "When no vision provider is configured the answer is available=false with the reason, never an invented description."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "image_base64": {"type": "string"},
                "mime_type": {"type": "string", "default": "image/png"},
                "prompt": {"type": "string", "maxLength": 4000},
            },
            "required": ["image_base64"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "contract_version": {"type": "string"},
                "available": {"type": "boolean"},
                "text": {"type": "string"},
                "engine": {"type": "string"},
                "model": {"type": ["string", "null"]},
                "capability_source": {"type": ["string", "null"]},
                "error": {"type": ["string", "null"]},
            },
            "required": ["available", "engine"],
        },
        method="POST",
        path="/api/v1/knowledge/vision/analyze",
        request_body="json",
        response_body="json",
        document_scoped=False,
    ),
    _spec(
        name="knowledge.vision_analyze_page",
        namespace="agtools",
        capability="knowledge.vision.analyze_page",
        permission="write",
        side_effect="external",
        timeout_seconds=60,
        error_contract=_DK_ERROR,
        approval_required=False,
        description=(
            "Render one PDF page (or take one image), optionally crop a fractional region, and describe it through the "
            "capability-driven vision engine. Returns the page identity; analysed=false with the reason when vision is "
            "unavailable, never an invented description. Nothing is stored (WO-UAT-01 WP-06)."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "content_base64": {"type": "string"},
                "mime_type": {"type": "string"},
                "page": {"type": ["integer", "null"], "minimum": 1},
                "region": {"type": ["array", "null"], "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
                "prompt": {"type": "string", "maxLength": 4000},
            },
            "required": ["content_base64", "mime_type"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "contract_version": {"type": "string"},
                "available": {"type": "boolean"},
                "analysed": {"type": "boolean"},
                "text": {"type": "string"},
                "engine": {"type": "string"},
                "model": {"type": ["string", "null"]},
                "capability_source": {"type": ["string", "null"]},
                "error": {"type": ["string", "null"]},
                "source": {"type": "object"},
            },
            "required": ["available", "analysed", "engine"],
        },
        method="POST",
        path="/api/v1/knowledge/vision/analyze-page",
        request_body="json",
        response_body="json",
        document_scoped=False,
    ),
    _spec(
        name="office.capabilities",
        namespace="agtools",
        capability="r3.office.surface.read",
        permission="read",
        side_effect="read",
        timeout_seconds=10,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description=(
            "Read the r3-office/v1 surface: which of the three Office capabilities this service serves, with the "
            "method and route of each, and which capabilities AGCore serves instead."
        ),
        input_schema={"type": "object", "properties": {}},
        output_schema={
            "type": "object",
            "properties": {
                "contract": {"type": "string"},
                "service": {"type": "string"},
                "capabilities": {"type": "array", "items": {"type": "object"}},
                "elsewhere": {"type": "array", "items": {"type": "object"}},
            },
            "required": ["contract", "capabilities", "elsewhere"],
        },
        method="GET",
        path="/api/v1/r3/office/capabilities",
        request_body="none",
        response_body="json",
        document_scoped=False,
    ),
    _spec(
        name="office.xlsx.analyze",
        namespace="agtools",
        capability="office.xlsx.analyze",
        permission="read",
        side_effect="read",
        timeout_seconds=30,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description=(
            "Analyze a stored workbook the caller owns: row/column counts and per-column summary statistics for one "
            "sheet. Cached cell values are read; formulas are not recalculated. Answers in the r3-office/v1 envelope."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "capability": {"type": "string", "const": "office.xlsx.analyze"},
                "params": {
                    "type": "object",
                    "properties": {
                        "file_ref": {
                            **_DK_DOC_ID_IN["document_id"],
                            "description": "Workspace relative file path or AGTools document ID.",
                            "x-workspace-ref": {"content_field": "file_content_base64"},
                        },
                        "sheet": {"type": "string", "description": "Sheet name; defaults to the first sheet."},
                        "operations": {"type": "array", "items": {"type": "string", "enum": ["summary"]}},
                    },
                    "required": ["file_ref"],
                },
            },
            "required": ["params"],
        },
        output_schema=_R3_OFFICE_OUT,
        method="POST",
        path="/api/v1/xlsx/analyze",
        request_body="json",
        response_body="json",
        document_scoped=True,
    ),
    _spec(
        name="office.docx.compare",
        namespace="agtools",
        capability="office.docx.compare",
        permission="read",
        side_effect="read",
        timeout_seconds=45,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description=(
            "Compare two stored DOCX revisions the caller owns at paragraph or run granularity: added and removed "
            "lines plus a similarity ratio. Answers in the r3-office/v1 envelope."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "capability": {"type": "string", "const": "office.docx.compare"},
                "params": {
                    "type": "object",
                    "properties": {
                        "base_ref": {
                            **_DK_DOC_ID_IN["document_id"],
                            "description": "Workspace relative path or AGTools document ID of older/base revision.",
                            "x-workspace-ref": {"content_field": "base_content_base64"},
                        },
                        "target_ref": {
                            **_DK_DOC_ID_IN["document_id"],
                            "description": "Workspace relative path or AGTools document ID of newer/target revision.",
                            "x-workspace-ref": {"content_field": "target_content_base64"},
                        },
                        "granularity": {"type": "string", "enum": ["paragraph", "run"], "default": "paragraph"},
                    },
                    "required": ["base_ref", "target_ref"],
                },
            },
            "required": ["params"],
        },
        output_schema=_R3_OFFICE_OUT,
        method="POST",
        path="/api/v1/docx/compare",
        request_body="json",
        response_body="json",
        document_scoped=True,
    ),
    _spec(
        name="office.pptx.generate",
        namespace="agtools",
        capability="office.pptx.generate",
        permission="write",
        side_effect="write",
        timeout_seconds=60,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description=(
            "Build a PPTX deck from slide blocks (title, bullets, body, table, image per slide) and store it as a "
            "document. A template_ref keeps that deck's masters, layouts and theme. Answers in the r3-office/v1 envelope."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "capability": {"type": "string", "const": "office.pptx.generate"},
                "params": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "minLength": 1},
                        "name": {"type": "string", "maxLength": 200},
                        "slides": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "title": {"type": "string"},
                                    "bullets": {"type": "array", "items": {"type": "string"}},
                                    "body": {"type": "string"},
                                    "table": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
                                    "image_base64": {"type": "string"},
                                },
                            },
                        },
                        "template_ref": _DK_DOC_ID_IN["document_id"],
                        "output_path": {
                            "type": "string",
                            "description": "Optional target workspace file path (e.g. decks/roadmap.pptx).",
                        },
                    },
                    "required": ["title"],
                },
            },
            "required": ["params"],
        },
        output_schema={
            **_R3_OFFICE_OUT,
            "x-workspace-artifact": {
                "content_field": "content_base64",
                "path_field": "output_path",
                "fallback_name_field": "name",
                "mime_type_field": "mime_type",
            },
        },
        method="POST",
        path="/api/v1/pptx/generate",
        request_body="json",
        response_body="json",
        document_scoped=False,
    ),
    # WO-PRERELEASE-01 WP-09: Artifact Viewer previews and PDF export (read-only conversions).
    _spec(
        name="render.capabilities",
        namespace="agtools",
        capability="render.capabilities",
        permission="read",
        side_effect="read",
        timeout_seconds=5,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description="Which previews and PDF exports this deployment can produce (PDF needs a Korean-capable font).",
        input_schema={"type": "object", "properties": {}},
        output_schema={"type": "object"},
        method="GET",
        path="/api/v1/render/capabilities",
        request_body="none",
        response_body="json",
        document_scoped=False,
    ),
    _spec(
        name="render.preview",
        namespace="agtools",
        capability="render.preview",
        permission="read",
        side_effect="read",
        timeout_seconds=60,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description=(
            "Structured preview of an uploaded DOCX, XLSX or PPTX: headings, paragraphs, tables, sheet cells with "
            "formulas, slide titles and text. Structured content, not a page-faithful layout rendering."
        ),
        input_schema={"type": "object", "properties": {"file": {"type": "string", "format": "binary"}}, "required": ["file"]},
        output_schema={"type": "object"},
        method="POST",
        path="/api/v1/render/preview",
        request_body="multipart/form-data",
        response_body="json",
        document_scoped=False,
    ),
    _spec(
        name="render.pdf",
        namespace="agtools",
        capability="render.pdf",
        permission="read",
        side_effect="read",
        timeout_seconds=120,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description="Render Markdown, HTML (scripts removed), plain text, code or JSON to a real, verified PDF.",
        input_schema={
            "type": "object",
            "properties": {
                "format": {"type": "string", "enum": ["markdown", "html", "text", "code", "json"]},
                "content": {"type": "string"},
                "title": {"type": "string", "maxLength": 200},
            },
            "required": ["format", "content"],
        },
        output_schema={"type": "string", "format": "binary"},
        method="POST",
        path="/api/v1/render/pdf",
        request_body="json",
        response_body="binary",
        response_content_type="application/pdf",
        document_scoped=False,
    ),
    _spec(
        name="render.pdf_file",
        namespace="agtools",
        capability="render.pdf_file",
        permission="read",
        side_effect="read",
        timeout_seconds=120,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description=(
            "Export an uploaded DOCX, XLSX or PPTX to PDF in full: LibreOffice page layout when installed "
            "(X-PDF-Fidelity: layout), otherwise the complete structured content; never truncated to the preview "
            "limits (export_too_large, or an explicit sheet/row_limit range stated in X-PDF-Range)."
        ),
        input_schema={"type": "object", "properties": {
            "file": {"type": "string", "format": "binary"}, "title": {"type": "string"},
            "fidelity": {"type": "string", "enum": ["auto", "layout", "structured"]},
            "sheet": {"type": "string"}, "row_limit": {"type": "integer", "minimum": 1}}, "required": ["file"]},
        output_schema={"type": "string", "format": "binary"},
        method="POST",
        path="/api/v1/render/pdf/file",
        request_body="multipart/form-data",
        response_body="binary",
        response_content_type="application/pdf",
        document_scoped=False,
    ),
    # WO-R33 WP-06/WP-08: layout render, render & capture, deterministic checks, vision judge.
    _spec(
        name="render.layout",
        namespace="agtools",
        capability="render.layout",
        permission="read",
        side_effect="read",
        timeout_seconds=180,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description='Layout-faithful page images of a DOCX/XLSX/PPTX/PDF (LibreOffice or the PDF itself); reports render mode, renderer and fidelity, never a structured stand-in.',
        input_schema={'type': 'object', 'properties': {'file': {'type': 'string', 'format': 'binary'}, 'max_pages': {'type': 'integer'}}, 'required': ['file']},
        output_schema={"type": "object"},
        method="POST",
        path="/api/v1/render/layout",
        request_body="multipart/form-data",
        response_body="json",
        document_scoped=False,
    ),
    _spec(
        name="verification.capabilities",
        namespace="agtools",
        capability="verification.capabilities",
        permission="read",
        side_effect="read",
        timeout_seconds=10,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description='Renderers (LibreOffice, Chromium, PyMuPDF), the Gateway-declared vision binding and capture limits.',
        input_schema={'type': 'object', 'properties': {}},
        output_schema={"type": "object"},
        method="GET",
        path="/api/v1/verification/capabilities",
        request_body="none",
        response_body="json",
        document_scoped=False,
    ),
    _spec(
        name="verification.capture",
        namespace="agtools",
        capability="verification.capture",
        permission="read",
        side_effect="read",
        timeout_seconds=180,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description='Render one artifact (PDF, Office, HTML, Markdown, image) to page images with provenance (render mode, renderer version, fidelity, page hashes) plus deterministic file checks.',
        input_schema={'type': 'object', 'properties': {'file': {'type': 'string', 'format': 'binary'}, 'max_pages': {'type': 'integer'}, 'max_px': {'type': 'integer'}}, 'required': ['file']},
        output_schema={"type": "object"},
        method="POST",
        path="/api/v1/verification/capture",
        request_body="multipart/form-data",
        response_body="json",
        document_scoped=False,
    ),
    _spec(
        name="verification.capture_url",
        namespace="agtools",
        capability="verification.capture_url",
        permission="read",
        side_effect="read",
        timeout_seconds=90,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description='One viewport screenshot of a web UI on a loopback or allow-listed host.',
        input_schema={'type': 'object', 'properties': {'url': {'type': 'string'}}, 'required': ['url']},
        output_schema={"type": "object"},
        method="POST",
        path="/api/v1/verification/capture/url",
        request_body="json",
        response_body="json",
        document_scoped=False,
    ),
    _spec(
        name="verification.judge",
        namespace="agtools",
        capability="verification.judge",
        permission="read",
        side_effect="read",
        timeout_seconds=600,
        error_contract=_HTTP_ERROR,
        approval_required=False,
        description='Per-page visual verdicts for frozen criteria from the Gateway-selected vision model; unavailable (never OCR) when no vision model is declared.',
        input_schema={'type': 'object', 'properties': {'pages': {'type': 'array'}, 'criteria': {'type': 'array'}, 'total_pages': {'type': 'integer'}}, 'required': ['pages', 'criteria']},
        output_schema={"type": "object"},
        method="POST",
        path="/api/v1/verification/judge",
        request_body="json",
        response_body="json",
        document_scoped=False,
    ),
)


# --------------------------------------------------------------------------- #
# Public manifest
# --------------------------------------------------------------------------- #


def list_r3_capabilities() -> List[Dict[str, Any]]:
    """Return the WP-07 ``UnifiedToolSpec`` entries for AGTools.

    Each call returns fresh deep copies; mutating the result never changes the
    catalog, so a caller cannot corrupt the manifest of another request.
    """
    return [copy.deepcopy(entry["spec"]) for entry in _CATALOG]


def list_r3_capability_bindings() -> List[Dict[str, Any]]:
    """Return the AGTools transport binding of every capability."""
    return [copy.deepcopy(entry["binding"]) for entry in _CATALOG]


def get_r3_capability(name: str) -> Dict[str, Any]:
    """Return one capability by name. Raises ``KeyError`` when it is unknown."""
    for entry in _CATALOG:
        if entry["spec"]["name"] == name:
            return copy.deepcopy(entry["spec"])
    raise KeyError(f"unknown R3 capability: {name}")


def find_capabilities(
    *,
    namespace: Optional[str] = None,
    capability: Optional[str] = None,
    side_effect: Optional[str] = None,
    permission: Optional[str] = None,
    approval_required: Optional[bool] = None,
) -> List[Dict[str, Any]]:
    """Filter capabilities on the WP-07 dimensions used by the registry."""
    out: List[Dict[str, Any]] = []
    for entry in _CATALOG:
        spec = entry["spec"]
        if namespace is not None and spec["namespace"] != namespace:
            continue
        if capability is not None and spec["capability"] != capability:
            continue
        if side_effect is not None and spec["side_effect"] != side_effect:
            continue
        if permission is not None and spec["permission"] != permission:
            continue
        if approval_required is not None and spec["approval_required"] != approval_required:
            continue
        out.append(copy.deepcopy(spec))
    return out


def capability_coverage() -> List[Dict[str, Any]]:
    """Return the R3 shared-capability interface coverage of this service."""
    return [dict(item) for item in SHARED_CAPABILITY_INTERFACE]


def capability_manifest() -> Dict[str, Any]:
    """Return the complete, JSON-serializable AGTools capability manifest."""
    return {
        "schema": MANIFEST_SCHEMA,
        "contract": R3_CAPABILITY_CONTRACT,
        "provider": PROVIDER,
        "service": {
            "id": SERVICE_ID,
            "version": SERVICE_VERSION,
            "runtime": "R2.1 document intelligence service (parsers / writers / hybrid RAG)",
        },
        "spec_fields": list(UNIFIED_TOOL_SPEC_FIELDS),
        "permissions": dict(PERMISSIONS),
        "side_effects": dict(SIDE_EFFECTS),
        "error_contracts": copy.deepcopy(dict(ERROR_CONTRACTS)),
        "shared_capability_interface": capability_coverage(),
        "admin_surfaces_excluded": {"marker": ADMIN_PATH_MARKER, "reason": "administrator SSO console, not planable"},
        "capabilities": list_r3_capabilities(),
        "bindings": list_r3_capability_bindings(),
    }


# --------------------------------------------------------------------------- #
# Route-truth verification (stdlib AST only — the FastAPI app is never imported)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class RouteCoverage:
    """Result of comparing the manifest with the routes declared in this service."""

    #: ``"METHOD /path"`` entries claimed by the manifest but missing in source.
    missing: Tuple[str, ...]
    #: Declared non-admin routes that the manifest does not describe.
    uncovered: Tuple[str, ...]
    #: Declared administrator routes, excluded from the manifest on purpose.
    admin_excluded: Tuple[str, ...]
    #: Manifest capabilities whose ``(method, path)`` appears more than once.
    duplicates: Tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not (self.missing or self.uncovered or self.duplicates)


def collect_api_prefix(config_path: Optional[Path] = None) -> str:
    """Read ``API_V1_STR`` from ``app/config.py`` without importing the app."""
    path = Path(config_path) if config_path else _CONFIG_PATH
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return _DEFAULT_API_PREFIX
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "API_V1_STR":
            value = node.value
        elif isinstance(node, ast.Assign):
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if "API_V1_STR" not in names:
                continue
            value = node.value
        else:
            continue
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            return value.value
    return _DEFAULT_API_PREFIX


def _module_prefix(tree: ast.AST) -> str:
    """Return the ``APIRouter(prefix=...)`` of a module (empty when absent)."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(t, ast.Name) and t.id == "router" for t in node.targets):
            continue
        call = node.value
        if not isinstance(call, ast.Call):
            continue
        for keyword in call.keywords:
            if keyword.arg == "prefix" and isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, str):
                return keyword.value.value
    return ""


def _join_paths(*parts: str) -> str:
    joined = "/".join(part.strip("/") for part in parts if part and part.strip("/"))
    return "/" + joined if joined else "/"


def collect_declared_routes(
    api_dir: Optional[Path] = None,
    config_path: Optional[Path] = None,
) -> List[Dict[str, str]]:
    """Return every route declared by ``app/api/v1/*.py`` as method/path/module.

    Parsing the decorators with :mod:`ast` keeps this check honest without
    importing FastAPI, the parsers or any service dependency.
    """
    directory = Path(api_dir) if api_dir else _API_V1_DIR
    prefix = collect_api_prefix(config_path)
    routes: List[Dict[str, str]] = []
    for module_path in sorted(directory.glob("*.py")):
        if module_path.name.startswith("__"):
            continue
        try:
            tree = ast.parse(module_path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        module_prefix = _module_prefix(tree)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                func = decorator.func
                if not isinstance(func, ast.Attribute) or not isinstance(func.value, ast.Name):
                    continue
                if func.value.id != "router":
                    continue
                method = func.attr.upper()
                if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
                    continue
                relative = ""
                if decorator.args and isinstance(decorator.args[0], ast.Constant) and isinstance(decorator.args[0].value, str):
                    relative = decorator.args[0].value
                routes.append(
                    {
                        "method": method,
                        "path": _join_paths(prefix, module_prefix, relative),
                        "module": f"app/api/v1/{module_path.name}",
                        "handler": node.name,
                    }
                )
    return routes


def check_route_coverage(
    routes: Optional[Sequence[Mapping[str, str]]] = None,
) -> RouteCoverage:
    """Verify the manifest against the routes actually declared by this service."""
    declared = list(routes) if routes is not None else collect_declared_routes()
    declared_keys = {f"{r['method'].upper()} {r['path']}" for r in declared}

    claimed: List[str] = []
    for binding in list_r3_capability_bindings():
        claimed.append(f"{binding['method']} {binding['path']}")
        for alias in binding["aliases"]:
            claimed.append(f"{alias['method']} {alias['path']}")

    missing = tuple(sorted(key for key in claimed if key not in declared_keys))
    duplicates = tuple(sorted({key for key in claimed if claimed.count(key) > 1}))
    admin_excluded = tuple(sorted(key for key in declared_keys if ADMIN_PATH_MARKER in key.split(" ", 1)[1]))
    uncovered = tuple(
        sorted(key for key in declared_keys if key not in set(claimed) and ADMIN_PATH_MARKER not in key.split(" ", 1)[1])
    )
    return RouteCoverage(missing=missing, uncovered=uncovered, admin_excluded=admin_excluded, duplicates=duplicates)


# --------------------------------------------------------------------------- #
# WO-R36-PRE STEP 2-B: Single Canonical Manifest Projections from _CATALOG
# --------------------------------------------------------------------------- #

#: Standard AGTools capability names exposed on GET /api/v1/tools/manifest.
#: Zero duplicated schemas: every field is projected directly from _CATALOG.
CANONICAL_MANIFEST_TOOL_NAMES: Tuple[str, ...] = (
    "web.search",
    "web.fetch",
    "document.get_outline",
    "document.search",
    "document.read_chunk",
    "docx.to_markdown",
    "docx.from_markdown",
    "office.xlsx.analyze",
    "office.docx.compare",
    "office.pptx.generate",
)

R3_OFFICE_CAPABILITY_NAMES: Tuple[str, ...] = (
    "office.xlsx.analyze",
    "office.docx.compare",
    "office.pptx.generate",
)


def _flatten_params_schema(schema: Mapping[str, Any]) -> Dict[str, Any]:
    """Unwrap r3-office ``{capability, params: {...}}`` envelope schema into flat tool parameters."""
    props = schema.get("properties")
    if isinstance(props, Mapping) and "params" in props and isinstance(props["params"], Mapping):
        inner = props["params"]
        if inner.get("type") == "object":
            return copy.deepcopy(dict(inner))
    return copy.deepcopy(dict(schema))


def project_canonical_manifest_tools(
    tool_names: Sequence[str] = CANONICAL_MANIFEST_TOOL_NAMES,
) -> List[Dict[str, Any]]:
    """Project the single canonical AGTools HTTP tool manifest strictly from ``_CATALOG``."""
    by_name = {entry["spec"]["name"]: entry for entry in _CATALOG}
    projected: List[Dict[str, Any]] = []
    for name in tool_names:
        entry = by_name.get(name)
        if entry is None:
            continue
        spec = entry["spec"]
        binding = entry["binding"]
        flat_schema = _flatten_params_schema(spec["input_schema"])
        side_effect = str(spec["side_effect"])
        category = name.split(".", 1)[0] if "." in name else "agtools"
        projected.append(
            {
                "name": name,
                "capability": str(spec["capability"]),
                "category": category,
                "kind": "http",
                "version": str(spec["version"]),
                "default_enabled": True,
                "is_read_only": side_effect in ("none", "read"),
                "permission": str(spec["permission"]),
                "side_effect": side_effect,
                "approval_required": bool(spec["approval_required"]),
                "description": str(spec["description"]),
                "parameters": flat_schema,
                "input_schema": flat_schema,
                "output_schema": copy.deepcopy(dict(spec["output_schema"])),
                "error_contract": copy.deepcopy(dict(spec["error_contract"])),
                "endpoint": {
                    "method": str(binding["method"]).upper(),
                    "path": str(binding["path"]),
                    "timeout_seconds": float(spec["timeout_seconds"]),
                },
            }
        )
    return projected


def project_r3_office_capabilities(contract: str = "r3-office/v1") -> List[Dict[str, Any]]:
    """Project ``/api/v1/r3/office/capabilities`` strictly from ``_CATALOG`` (zero PROVIDED duplication)."""
    by_name = {entry["spec"]["name"]: entry for entry in _CATALOG}
    items: List[Dict[str, Any]] = []
    for cap_name in R3_OFFICE_CAPABILITY_NAMES:
        entry = by_name.get(cap_name)
        if entry is None:
            continue
        spec = entry["spec"]
        binding = entry["binding"]
        flat_schema = _flatten_params_schema(spec["input_schema"])
        items.append(
            {
                "capability": cap_name,
                "name": cap_name,
                "status": "provided",
                "method": str(binding["method"]).upper(),
                "endpoint": str(binding["path"]),
                "contract": contract,
                "version": str(spec["version"]),
                "permission": str(spec["permission"]),
                "side_effect": str(spec["side_effect"]),
                "approval_required": bool(spec["approval_required"]),
                "timeout_seconds": float(spec["timeout_seconds"]),
                "description": str(spec["description"]),
                "input_schema": flat_schema,
                "output_schema": copy.deepcopy(dict(spec["output_schema"])),
                "error_contract": copy.deepcopy(dict(spec["error_contract"])),
            }
        )
    return items
