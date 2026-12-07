"""R3 office capability surface (`r3-office/v1`) for AGTools — FIX-06.

R3's workflow runtime calls three Office capabilities through
``app/workflow/office_adapter.py::RuntimeOfficeAdapter``:

* ``office.xlsx.analyze``  → ``POST /api/v1/xlsx/analyze``
* ``office.docx.compare``  → ``POST /api/v1/docx/compare``
* ``office.pptx.generate`` → ``POST /api/v1/pptx/generate``

The adapter sends ``{"capability", "params"}`` and reads ``{"capability", "ok", "data"}`` (it
echo-checks the capability id). This router answers in exactly that envelope and reuses the R21
engines — no parser logic is duplicated here. Ownership comes from the caller identity, never
from the body: a document that does not belong to the caller is a 404/403, never a result.

``workspace.rag.search`` and ``workspace.file.write`` belong to AGCore, not AGTools; they are
reported as ``elsewhere`` in the manifest so R3 points each capability at the service that owns
it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from fastapi import APIRouter, Body, Depends, Header, HTTPException

from app.core.auth import CallerContext, get_current_caller
from app.knowledge.contracts import (
    ContentBlock,
    CreateRequest,
    KnowledgeError,
    KnowledgeErrorCode,
    ReadMode,
    ReadRequest,
    format_family,
    FormatFamily,
)
from app.knowledge.engines import docx_engine, pptx_engine, xlsx_engine
from app.knowledge.service import KnowledgeService

router = APIRouter(tags=["R3 Office Capability"])

R3_OFFICE_CONTRACT = "r3-office/v1"

PROVIDED: Dict[str, Dict[str, Any]] = {
    "office.xlsx.analyze": {
        "status": "provided", "method": "POST", "endpoint": "/api/v1/xlsx/analyze",
        "contract": R3_OFFICE_CONTRACT, "version": "1.0.0",
        "permission": "read", "side_effect": "read", "approval_required": False, "timeout_seconds": 30.0,
        "description": "Analyze a spreadsheet/table file and return summary statistics (count, sum, mean, min, max).",
        "note": "Statistics over a stored workbook; cached values are read, formulas are not recalculated.",
        "input_schema": {
            "type": "object",
            "properties": {
                "file_ref": {"type": "string", "description": "Path or document ID of spreadsheet file"},
                "operations": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Operations to run (default: ['summary'])",
                },
            },
            "required": ["file_ref"],
        },
        "output_schema": {"type": "object"},
        "error_contract": {
            "retryable_codes": ["transient_backend", "timeout"],
            "terminal_codes": ["file_not_found", "invalid_arguments"],
        },
    },
    "office.docx.compare": {
        "status": "provided", "method": "POST", "endpoint": "/api/v1/docx/compare",
        "contract": R3_OFFICE_CONTRACT, "version": "1.0.0",
        "permission": "read", "side_effect": "read", "approval_required": False, "timeout_seconds": 30.0,
        "description": "Compare two DOCX revisions and return added/removed paragraphs.",
        "note": "Paragraph-level (or run-level) text comparison of two stored DOCX revisions.",
        "input_schema": {
            "type": "object",
            "properties": {
                "base_ref": {"type": "string", "description": "Path or document ID of older/base revision"},
                "target_ref": {"type": "string", "description": "Path or document ID of newer/target revision"},
            },
            "required": ["base_ref", "target_ref"],
        },
        "output_schema": {
            "type": "object",
            "properties": {"added": {"type": "array"}, "removed": {"type": "array"}},
        },
        "error_contract": {
            "retryable_codes": ["transient_backend", "timeout", "temporarily_unavailable"],
            "terminal_codes": ["file_not_found", "invalid_arguments"],
        },
    },
    "office.pptx.generate": {
        "status": "provided", "method": "POST", "endpoint": "/api/v1/pptx/generate",
        "contract": R3_OFFICE_CONTRACT, "version": "1.0.0",
        "permission": "write", "side_effect": "write", "approval_required": False, "timeout_seconds": 30.0,
        "description": "Generate a slide deck (.pptx) from a title and slide definitions.",
        "note": "Creates a new deck document; a template's masters, layouts and theme are kept.",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Deck title"},
                "slides": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "List of slide objects with title/bullets",
                },
                "template": {"type": "string", "description": "Optional template name"},
                "output_path": {"type": "string", "description": "Optional target workspace file path (e.g. decks/roadmap.pptx)"},
            },
            "required": ["title"],
        },
        "output_schema": {"type": "object"},
        "error_contract": {
            "retryable_codes": [],
            "terminal_codes": ["template_not_found", "invalid_arguments"],
        },
    },
}


def caller_context(
    caller: CallerContext = Depends(get_current_caller),
    x_hd2lab_user: Optional[str] = Header(None, alias="X-HD2Lab-User"),
    x_hd2lab_tenant: Optional[str] = Header(None, alias="X-HD2Lab-Tenant"),
) -> CallerContext:
    """Accept the R3 adapter's identity headers as well as AGTools' own.

    ``Adapt erCallScope.headers()`` sends ``X-HD2Lab-User``/``X-HD2Lab-Tenant``; AGTools normally
    reads ``X-Owner-Id``/``X-Tenant-Id``.  Both name the same verified caller, so the R3 aliases
    are honoured instead of silently falling back to ``default_user``.
    """

    owner = (x_hd2lab_user or "").strip()
    tenant = (x_hd2lab_tenant or "").strip()
    if owner or tenant:
        caller = caller.model_copy(
            update={
                "owner_id": owner or caller.owner_id,
                "tenant_id": tenant or caller.tenant_id,
            }
        )
    return caller


def get_service() -> KnowledgeService:
    from app.api.v1.knowledge import get_service as knowledge_service

    return knowledge_service()


def _envelope(capability: str, data: Dict[str, Any]) -> Dict[str, Any]:
    return {"capability": capability, "ok": True, "adapter": "runtime", "untrusted": True, "data": data}


def _require(params: Mapping[str, Any], key: str, capability: str) -> Any:
    value = params.get(key)
    if value in (None, "", []):
        raise HTTPException(status_code=422, detail={"code": "missing_parameter", "message": f"{capability}: {key}"})
    return value


def _fail(exc: KnowledgeError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.body.model_dump(mode="json"))


def _owned_ref(service: KnowledgeService, caller: CallerContext, document_id: str):
    """Resolve a stored document only when the caller owns it.

    Same rule as the ``dk/v1`` API (``_authorize``): an admin scope sees everything, a document
    without an owner is a legacy document, and a mismatch is reported as *not found* so a caller
    cannot probe for another tenant's document ids.
    """

    try:
        ref = service.store.ref(document_id)
    except KnowledgeError as exc:
        raise _fail(exc) from None
    metadata = ref.metadata or {}
    owner = metadata.get("owner_id")
    tenant = metadata.get("tenant_id")
    if caller.access_scope == "admin" or owner is None:
        return ref
    if str(owner) != caller.owner_id or str(tenant) != caller.tenant_id:
        raise HTTPException(status_code=404, detail={"code": "document_not_found", "message": document_id})
    return ref


def _params(payload: Any, capability: str) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail={"code": "invalid_request", "message": "object body required"})
    echoed = payload.get("capability")
    if echoed is not None and echoed != capability:
        raise HTTPException(status_code=422, detail={"code": "unknown_capability", "message": str(echoed)[:80]})
    params = payload.get("params")
    return dict(params) if isinstance(params, dict) else dict(payload)


@router.get("/r3/office/capabilities")
def office_capabilities(caller: CallerContext = Depends(caller_context)):
    """What AGTools serves to the R3 adapter, and what AGCore serves instead."""

    return {
        "contract": R3_OFFICE_CONTRACT,
        "service": "agtools",
        "capabilities": [{"capability": name, **detail} for name, detail in PROVIDED.items()],
        "elsewhere": [
            {"capability": "workspace.rag.search", "service": "agcore"},
            {"capability": "workspace.file.write", "service": "agcore"},
        ],
    }


def _xlsx_stats(path, sheet_name: Optional[str], operations: Sequence[str]) -> Dict[str, Any]:
    workbook = xlsx_engine._load(path, data_only=True)
    name = sheet_name or workbook.sheetnames[0]
    if name not in workbook.sheetnames:
        raise HTTPException(status_code=422, detail={"code": "invalid_request", "message": f"sheet {name!r}"})
    sheet = workbook[name]
    rows: List[List[Any]] = []
    for row in sheet.iter_rows(values_only=True):
        if all(value is None for value in row):
            continue
        rows.append(list(row))
    if not rows:
        return {"sheet": name, "row_count": 0, "columns": [], "operations": list(operations), "stats": {}, "empty": True}
    header = [str(value) if value is not None else f"col{index + 1}" for index, value in enumerate(rows[0])]
    body = rows[1:]
    stats: Dict[str, Dict[str, float]] = {}
    if "summary" in operations or not operations:
        for index, column in enumerate(header):
            values = [
                float(row[index])
                for row in body
                if index < len(row) and isinstance(row[index], (int, float)) and not isinstance(row[index], bool)
            ]
            if values:
                stats[column] = {
                    "count": len(values),
                    "sum": round(sum(values), 6),
                    "avg": round(sum(values) / len(values), 6),
                    "min": min(values),
                    "max": max(values),
                }
    return {
        "sheet": name,
        "row_count": len(body),
        "columns": header,
        "operations": list(operations or ["summary"]),
        "stats": stats,
        "empty": not body,
    }


def _decode_inline_b64(raw_b64: Any, capability: str, field_name: str, suffix: str) -> Path:
    if not isinstance(raw_b64, str) or not raw_b64.strip():
        raise HTTPException(status_code=422, detail={"code": "invalid_arguments", "message": f"{capability}: {field_name}"})
    try:
        blob = base64.b64decode(raw_b64.strip(), validate=True)
    except Exception:
        raise HTTPException(status_code=422, detail={"code": "invalid_arguments", "message": f"{capability}: invalid base64 in {field_name}"}) from None
    if not blob:
        raise HTTPException(status_code=422, detail={"code": "invalid_arguments", "message": f"{capability}: empty {field_name}"})
    fd, tmp_name = tempfile.mkstemp(prefix="agtools_r3_", suffix=suffix)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(blob)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return Path(tmp_name)


@router.post("/xlsx/analyze")
def xlsx_analyze(payload: Dict[str, Any] = Body(default={}), caller: CallerContext = Depends(caller_context)):
    params = _params(payload, "office.xlsx.analyze")
    operations = params.get("operations") or ["summary"]
    if isinstance(operations, str):
        operations = [operations]
    inline_b64 = params.get("file_content_base64")
    if inline_b64:
        tmp_path = _decode_inline_b64(inline_b64, "office.xlsx.analyze", "file_content_base64", ".xlsx")
        try:
            return _envelope("office.xlsx.analyze", _xlsx_stats(tmp_path, params.get("sheet"), operations))
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    service = get_service()
    document_id = str(_require(params, "file_ref", "office.xlsx.analyze"))
    ref = _owned_ref(service, caller, document_id)
    if format_family(ref.mime_type) is not FormatFamily.XLSX:
        raise HTTPException(status_code=422, detail={"code": "unsupported_format", "message": ref.mime_type})
    data, resolved = service.store.read_bytes(document_id)
    path = service.store.revision_path(resolved.document_id, resolved.revision, resolved.name)
    if not path.exists():
        path = service._materialise(data, resolved)
    return _envelope("office.xlsx.analyze", _xlsx_stats(path, params.get("sheet"), operations))


def _docx_lines_from_path(path: Path, resolved_ref: Any, document_id: str, granularity: str) -> List[str]:
    response = docx_engine.read_path(path, resolved_ref, ReadRequest(document_id=document_id))
    lines: List[str] = []
    for node in response.nodes:
        text = (node.text or "").strip()
        if not text:
            continue
        if granularity == "run" and node.meta.get("runs"):
            for run in node.meta["runs"]:
                if str(run.get("text") or "").strip():
                    lines.append(str(run["text"]).strip())
            continue
        lines.append(text)
    return lines


def _docx_lines(service: KnowledgeService, caller: CallerContext, document_id: str, granularity: str):
    ref = _owned_ref(service, caller, document_id)
    if format_family(ref.mime_type) is not FormatFamily.DOCX:
        raise HTTPException(status_code=422, detail={"code": "unsupported_format", "message": ref.mime_type})
    data, resolved = service.store.read_bytes(document_id)
    path = service.store.revision_path(resolved.document_id, resolved.revision, resolved.name)
    if not path.exists():
        path = service._materialise(data, resolved)
    return _docx_lines_from_path(path, resolved, document_id, granularity)


@router.post("/docx/compare")
def docx_compare(payload: Dict[str, Any] = Body(default={}), caller: CallerContext = Depends(caller_context)):
    params = _params(payload, "office.docx.compare")
    base_ref = str(_require(params, "base_ref", "office.docx.compare"))
    target_ref = str(_require(params, "target_ref", "office.docx.compare"))
    granularity = str(params.get("granularity") or "paragraph")
    if granularity not in ("paragraph", "run"):
        raise HTTPException(status_code=422, detail={"code": "invalid_request", "message": "granularity"})
    base_b64 = params.get("base_content_base64")
    target_b64 = params.get("target_content_base64")
    tmp_files: List[Path] = []
    try:
        from app.knowledge.contracts import DocumentRef

        service = None if (base_b64 and target_b64) else get_service()
        if base_b64:
            base_tmp = _decode_inline_b64(base_b64, "office.docx.compare", "base_content_base64", ".docx")
            tmp_files.append(base_tmp)
            base_id = "ws-" + hashlib.sha256(base_ref.encode("utf-8")).hexdigest()[:16]
            fake_base = DocumentRef(document_id=base_id, revision=1, name=Path(base_ref).name or "base.docx", mime_type=docx_engine.DOCX_MIME)
            base = _docx_lines_from_path(base_tmp, fake_base, base_id, granularity)
        else:
            assert service is not None
            base = _docx_lines(service, caller, base_ref, granularity)
        if target_b64:
            target_tmp = _decode_inline_b64(target_b64, "office.docx.compare", "target_content_base64", ".docx")
            tmp_files.append(target_tmp)
            target_id = "ws-" + hashlib.sha256(target_ref.encode("utf-8")).hexdigest()[:16]
            fake_target = DocumentRef(document_id=target_id, revision=1, name=Path(target_ref).name or "target.docx", mime_type=docx_engine.DOCX_MIME)
            target = _docx_lines_from_path(target_tmp, fake_target, target_id, granularity)
        else:
            assert service is not None
            target = _docx_lines(service, caller, target_ref, granularity)
    finally:
        for fp in tmp_files:
            try:
                fp.unlink(missing_ok=True)
            except OSError:
                pass
    base_set, target_set = set(base), set(target)
    added = [line for line in target if line not in base_set]
    removed = [line for line in base if line not in target_set]
    union = base_set | target_set
    similarity = round(len(base_set & target_set) / len(union), 4) if union else 1.0
    return _envelope("office.docx.compare", {
        "base_ref": base_ref,
        "target_ref": target_ref,
        "granularity": granularity,
        "added": added,
        "removed": removed,
        "added_count": len(added),
        "removed_count": len(removed),
        "changed": bool(added or removed),
        "similarity": similarity,
    })


def _slide_blocks(slides: Sequence[Mapping[str, Any]]) -> List[ContentBlock]:
    blocks: List[ContentBlock] = []
    for index, slide in enumerate(slides):
        if not isinstance(slide, Mapping):
            continue
        if index:
            # One logical slide per entry: a page break starts the next slide.
            blocks.append(ContentBlock(kind="page_break"))
        title = str(slide.get("title") or "").strip()
        if title:
            blocks.append(ContentBlock(kind="heading", text=title, level=1))
        bullets = slide.get("bullets") or []
        if isinstance(bullets, str):
            bullets = [bullets]
        if bullets:
            blocks.append(ContentBlock(kind="bullets", bullets=[str(item) for item in bullets]))
        body = str(slide.get("body") or slide.get("text") or "").strip()
        if body:
            blocks.append(ContentBlock(kind="paragraph", text=body))
        rows = slide.get("table") or []
        if rows:
            blocks.append(ContentBlock(kind="table", rows=[[str(cell) for cell in row] for row in rows]))
        image = slide.get("image_base64")
        if image:
            blocks.append(ContentBlock(kind="image", image_base64=str(image)))
    return blocks


@router.post("/pptx/generate")
def pptx_generate(payload: Dict[str, Any] = Body(default={}), caller: CallerContext = Depends(caller_context)):
    params = _params(payload, "office.pptx.generate")
    service = get_service()
    title = str(_require(params, "title", "office.pptx.generate")).strip()
    slides = params.get("slides") or []
    if not isinstance(slides, list):
        raise HTTPException(status_code=422, detail={"code": "invalid_request", "message": "slides"})
    template_id = params.get("template_ref")
    request_model = CreateRequest(
        name=str(params.get("name") or f"{title[:60]}.pptx")[:200],
        mime_type=pptx_engine.PPTX_MIME,
        blocks=_slide_blocks(slides),
        template_document_id=str(template_id) if template_id else None,
        metadata={"title": title, "author": caller.owner_id},
    )
    if template_id:
        _owned_ref(service, caller, str(template_id))
    try:
        created = service.create(request_model)
    except KnowledgeError as exc:
        raise _fail(exc) from None
    data, ref = service.store.read_bytes(created.document.document_id)
    output_path = str(params.get("output_path") or "").strip() or None
    out_data: Dict[str, Any] = {
        "document_id": ref.document_id,
        "name": ref.name,
        "revision": ref.revision,
        "slide_count": len(slides),
        "title": title,
        "bytes": len(data),
        "checksum": ref.content_hash or ("sha256:" + hashlib.sha256(data).hexdigest()),
        "created": created.created,
        "warnings": list(created.warnings),
    }
    if output_path:
        out_data["output_path"] = output_path
    if output_path or bool(params.get("include_content_base64", True)):
        out_data["content_base64"] = base64.b64encode(data).decode("ascii")
        out_data["mime_type"] = pptx_engine.PPTX_MIME
    return _envelope("office.pptx.generate", out_data)
