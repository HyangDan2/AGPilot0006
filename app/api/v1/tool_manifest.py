"""WO-R36-PRE STEP 2-B: Sole Canonical Tool Manifest publisher for AGTools.

Zero duplicated tool definitions: all capability schemas, side effects, permissions,
and endpoint bindings are projected strictly from ``app.r3_capabilities._CATALOG``.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, StrictBool

from app.api.v1.embedding_settings import require_embedding_admin
from app.config import settings
from app.core.auth import CallerContext, get_current_caller
from app.r3_capabilities import (
    SERVICE_VERSION,
    project_canonical_manifest_tools,
)

router = APIRouter(tags=["tool manifest"])

MANIFEST_VERSION = SERVICE_VERSION


def _state_path() -> Path:
    base = Path(getattr(settings, "DATA_DIR", "/var/www/services/AGTools/data"))
    base.mkdir(parents=True, exist_ok=True)
    return base / "tool_manifest_state.json"


def _load_overrides() -> Dict[str, bool]:
    path = _state_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("enabled"), dict):
            return {str(k): bool(v) for k, v in data["enabled"].items()}
    except Exception:
        pass
    return {}


def _save_overrides(overrides: Dict[str, bool]) -> None:
    path = _state_path()
    payload = {"schema": 1, "enabled": overrides}
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as tf:
        json.dump(payload, tf, ensure_ascii=False, indent=2)
        tf.flush()
        os.fsync(tf.fileno())
        tmp = Path(tf.name)
    os.chmod(tmp, 0o644)
    tmp.replace(path)


def _catalog() -> List[Dict[str, Any]]:
    overrides = _load_overrides()
    items = []
    for item in project_canonical_manifest_tools():
        enabled = overrides.get(item["name"], bool(item.get("default_enabled", True)))
        items.append({**item, "enabled": enabled})
    return items


def build_manifest(include_disabled: bool = False) -> Dict[str, Any]:
    tools = _catalog()
    if not include_disabled:
        tools = [t for t in tools if t["enabled"]]
    return {
        "schema": 1,
        "provider": "agtools",
        "version": MANIFEST_VERSION,
        "tools": tools,
    }


class ToolToggleBody(BaseModel):
    enabled: StrictBool


@router.get("/tools/manifest")
def get_public_tool_manifest(caller: CallerContext = Depends(get_current_caller)):
    """Sole Canonical Tool Manifest consumed by AGCore."""
    return build_manifest(include_disabled=False)


@router.get("/settings/tools/manifest", dependencies=[Depends(require_embedding_admin)])
def get_admin_tool_manifest():
    """Admin console view including globally disabled tools."""
    return build_manifest(include_disabled=True)


@router.put("/settings/tools/manifest/{tool_name}", dependencies=[Depends(require_embedding_admin)])
def toggle_tool_manifest(tool_name: str, body: ToolToggleBody):
    known = {item["name"] for item in project_canonical_manifest_tools()}
    if tool_name not in known:
        raise HTTPException(404, f"Unknown tool: {tool_name}")
    overrides = _load_overrides()
    overrides[tool_name] = bool(body.enabled)
    _save_overrides(overrides)
    return build_manifest(include_disabled=True)
