"""WO-B01-S04-NATIVE-HF01: Attachment ACL (UAT-002) & Dynamic DTA Vision Probe (UAT-007) Tests."""
from __future__ import annotations

import json
import pytest
from fastapi import HTTPException

from app.core.auth import CallerContext, verify_document_access
from app.knowledge import vision as vision_mod


def test_session_attachment_enforces_tenant_isolation_even_for_admin():
    doc = {
        "document_id": "doc_1",
        "tenant_id": "session-attachment-abc123",
        "owner_id": "user-a",
        "access_scope": "private",
    }
    wrong_admin = CallerContext(owner_id="user-b", tenant_id="default", access_scope="admin", is_authenticated=True)
    with pytest.raises(HTTPException) as exc:
        verify_document_access(doc, wrong_admin)
    assert exc.value.status_code == 404

    right_caller = CallerContext(
        owner_id="user-a",
        tenant_id="session-attachment-abc123",
        access_scope="private",
        is_authenticated=True,
    )
    verify_document_access(doc, right_caller)


def test_dynamic_dta_vision_probe_ready_and_unassigned(monkeypatch):
    monkeypatch.delenv("KNOWLEDGE_VISION_CAPABILITY_FILE", raising=False)
    monkeypatch.setenv("KNOWLEDGE_VISION_GATEWAY_URL", "http://127.0.0.1:8767")
    monkeypatch.setenv("KNOWLEDGE_VISION_GATEWAY_ROUTE", "provider-adapter")

    class _FakeResp:
        def __init__(self, payload):
            self._payload = payload
            self.content = json.dumps(payload).encode("utf-8")

        def json(self):
            return self._payload

    class _FakeClient:
        def __init__(self, payload):
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url):
            return _FakeResp(self._payload)

    # Case 1: Independent vision route ready
    monkeypatch.setattr(
        vision_mod.httpx,
        "Client",
        lambda **kw: _FakeClient({"routes": {"vision": {"ready": True, "model_id": "qwen2.5vl:7b"}}}),
    )
    cap = vision_mod.load_vision_capability()
    assert cap.available is True
    assert cap.engine == "gateway"
    assert cap.model == "qwen2.5vl:7b"
    assert cap.capability_source == "dta:/ready:vision"

    # Case 2: Vision unassigned, chat has no vision
    monkeypatch.setattr(
        vision_mod.httpx,
        "Client",
        lambda **kw: _FakeClient({
            "routes": {
                "vision": {"ready": False, "assigned": False},
                "chat": {"ready": True, "capabilities": ["chat"]},
            }
        }),
    )
    cap2 = vision_mod.load_vision_capability()
    assert cap2.available is False
    assert cap2.reason == "vision_not_assigned"
