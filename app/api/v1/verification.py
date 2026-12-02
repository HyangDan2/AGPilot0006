"""WO-R33 WP-06/WP-08: Render & Capture, deterministic checks and vision judge.

``POST /verification/capture``      one artifact → page images + provenance + deterministic checks
``POST /verification/capture/url``  a web UI on an allowed host → one viewport screenshot
``POST /verification/judge``        page images + frozen criteria → per-page vision verdicts
``GET  /verification/capabilities`` renderers, vision binding (Gateway source) and limits

AGCore orchestrates the loop; AGTools never decides GO/NO-GO.  Nothing is stored here: images go
back to the caller, which keeps them as evidence with the artifact revision they belong to.
"""
from __future__ import annotations

import os
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, UploadFile
from starlette.concurrency import run_in_threadpool

from app.core.auth import CallerContext, get_current_caller
from app.verification import renderers
from app.verification.capture import LIMITS, capture, deterministic_checks, judge

router = APIRouter(prefix="/verification", tags=["Verification"])


def _fail(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


@router.get("/capabilities")
def verification_capabilities(caller: CallerContext = Depends(get_current_caller)) -> Dict[str, Any]:
    from app.knowledge.vision import GatewayVisionAnalyzer, load_vision_capability

    vision = load_vision_capability()
    bound = GatewayVisionAnalyzer.from_settings() is not None
    return {
        "renderers": {"libreoffice": renderers.soffice_info().as_dict(), "chromium": renderers.chromium_info().as_dict(),
                      "pymupdf": {"name": "pymupdf", "available": True}},
        "vision": {"available": bool(vision.available and bound), "model": vision.model, "engine": vision.engine,
                   "capability_source": vision.capability_source,
                   "reason": None if (vision.available and bound) else (vision.reason or "analyzer_not_bound")},
        "limits": LIMITS,
        "formats": {"layout": ["pdf", "docx", "xlsx", "pptx", "html", "image"], "export": ["markdown", "text"],
                    "viewport": ["web_ui"]},
    }


@router.post("/capture")
async def capture_file(
    file: UploadFile = File(...),
    max_pages: int = Form(12),
    max_px: int = Form(1600),
    include_images: bool = Form(True),
    caller: CallerContext = Depends(get_current_caller),
) -> Dict[str, Any]:
    data = await file.read()
    if len(data) > LIMITS["max_input_bytes"]:
        raise _fail(413, "input_too_large", "artifact larger than 20 MiB")
    name = file.filename or "artifact"
    result = await run_in_threadpool(capture, data, name, max_pages=max_pages, max_px=max_px)
    checks = await run_in_threadpool(deterministic_checks, data, name)
    return {**result.as_dict(include_images=include_images), "checks": checks, "name": name}


def _allowed_url(url: str) -> bool:
    parsed = urlparse(url or "")
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    allowed = {"127.0.0.1", "localhost", "::1"}
    allowed |= {host.strip().lower() for host in os.environ.get("AGTOOLS_CAPTURE_URL_ALLOWLIST", "").split(",") if host.strip()}
    return parsed.hostname.lower() in allowed


@router.post("/capture/url")
async def capture_url(payload: Dict[str, Any] = Body(...), caller: CallerContext = Depends(get_current_caller)) -> Dict[str, Any]:
    url = str(payload.get("url") or "")
    if not _allowed_url(url):
        raise _fail(403, "url_not_allowed", "only loopback or allow-listed hosts can be captured")
    result = await run_in_threadpool(capture, b"", "web-ui", url=url, max_px=int(payload.get("max_px") or 1600))
    return {**result.as_dict(), "checks": [], "name": url}


@router.post("/judge")
async def judge_pages(payload: Dict[str, Any] = Body(...), caller: CallerContext = Depends(get_current_caller)) -> Dict[str, Any]:
    pages: List[Dict[str, Any]] = list(payload.get("pages") or [])[: LIMITS["max_pages"]]
    criteria = [item for item in payload.get("criteria") or [] if isinstance(item, dict) and item.get("id")]
    if not pages or not criteria:
        raise _fail(422, "pages_and_criteria_required", "send at least one page and one criterion")
    return await run_in_threadpool(judge, pages, criteria, total_pages=int(payload.get("total_pages") or len(pages)))
