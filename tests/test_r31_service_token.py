"""WO-R3.1 WO-09: AGTools refuses every authenticated call when no service token is configured."""

from fastapi.testclient import TestClient

from app.config import settings
from app.main import app


def _status(token_setting, presented):
    previous = settings.SERVICE_TOKEN
    settings.SERVICE_TOKEN = token_setting
    try:
        client = TestClient(app)
        return client.get("/api/v1/knowledge/documents", headers={"Authorization": f"Bearer {presented}"}).status_code
    finally:
        settings.SERVICE_TOKEN = previous


def test_unset_or_retired_token_fails_closed():
    assert _status("", "") == 401
    assert _status("", "anything") == 401
    retired = "hd2-doc-secret-token-key-2026"
    assert _status(retired, retired) == 401


def test_configured_token_is_required():
    assert _status("s3cret-test-token-xyz", "wrong") == 401
    assert _status("s3cret-test-token-xyz", "s3cret-test-token-xyz") == 200
