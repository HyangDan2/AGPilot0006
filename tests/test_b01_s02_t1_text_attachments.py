"""WO-B01-S02 FIX-03 (P-2 = T1): text-family legacy uploads through the existing text_engine."""

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.knowledge.engines.text_engine import TextRejected, decode_attachment_text
from app.main import app


def _client() -> TestClient:
    return TestClient(app, headers={"Authorization": f"Bearer {settings.SERVICE_TOKEN}",
                                    "X-Tenant-Id": "t1_tenant", "X-Owner-Id": "t1_owner"})


# ------------------------------------------------------------------ validation order (FIX-03 1..6)

@pytest.mark.parametrize("data, text, encoding", [
    ("hello 한글".encode("utf-8"), "hello 한글", "utf-8"),
    (b"\xef\xbb\xbf" + "bom 한글".encode("utf-8"), "bom 한글", "utf-8-sig"),
    ("utf16 한글".encode("utf-16-le").join([b"\xff\xfe", b""]), "utf16 한글", "utf-16-le"),
    (b"\xfe\xff" + "be 한글".encode("utf-16-be"), "be 한글", "utf-16-be"),
    ("한글 문서".encode("cp949"), "한글 문서", "cp949"),
    (b"x", "x", "utf-8"),                                  # one byte is a valid text file
    (b"a\tb\r\nc\f", "a\tb\r\nc\f", "utf-8"),             # allowed controls
])
def test_accepted_text_decodes_in_order(data, text, encoding):
    assert decode_attachment_text(data) == (text, encoding)


@pytest.mark.parametrize("data, reason", [
    (b"%PDF-1.7 fake", "binary_content"),                 # 1 signature under a text extension
    (b"PK\x03\x04zip", "binary_content"),
    (b"\x89PNG\r\n\x1a\nxx", "binary_content"),
    (b"abc\x00def", "binary_content"),                     # 3 NUL without a BOM
    (b"\xff\xfe" + "a\x00b".encode("utf-16-le"), "binary_content"),  # 5 NUL after a UTF-16 decode
    (b"ab" + b"\x01" * 5 + b"c" * 100, "binary_content"),   # 5 control ratio > 1%
    (b"\xff\xfe\x00\xd8", "decode_failed"),                # BOM codec that does not decode
    (b"\x80\x81\xff\xfe\xfd", "decode_failed"),            # 6 neither UTF-8 nor CP949
    (b"", "empty"),
])
def test_rejected_text_names_the_reason(data, reason):
    with pytest.raises(TextRejected) as caught:
        decode_attachment_text(data)
    assert caught.value.reason == reason


# ------------------------------------------------------------------ upload API

@pytest.mark.parametrize("name, data, status, reason", [
    ("fake.txt", b"%PDF-1.4 not text", 415, "binary_content"),
    ("nul.md", b"abc\x00def", 415, "binary_content"),
    ("bad.csv", b"\x80\x81\xff\xfe\xfd", 422, "decode_failed"),
    ("page.html", b"<html></html>", 400, None),            # HTML is not in the text family
])
def test_upload_rejects_non_text_with_the_reason(name, data, status, reason):
    res = _client().post("/api/v1/documents", files={"file": (name, data, "text/plain")})
    assert res.status_code == status, res.text
    if reason:
        assert res.json()["detail"].startswith(reason)


def _upload(client, name, data):
    res = client.post("/api/v1/documents", files={"file": (name, data, "text/plain")})
    assert res.status_code == 202, res.text
    doc_id = res.json()["document_id"]
    assert client.get(f"/api/v1/documents/{doc_id}/status").json()["status"] == "completed"
    return doc_id


def test_markdown_upload_has_sections_with_line_ranges_and_is_searchable():
    client = _client()
    text = "# 개요\n첫 줄 T1MARK\n\n## 세부\n둘째 섹션\n셋째 줄\n"
    doc_id = _upload(client, "note.md", text.encode("utf-16"))      # UTF-16 with BOM
    outline = client.get(f"/api/v1/documents/{doc_id}/outline").json()
    got = [(s["title"], s["source"]["type"], s["source"]["line_start"], s["source"]["line_end"]) for s in outline["sections"]]
    assert got == [("개요", "text", 1, 3), ("세부", "text", 4, 6)]
    assert "T1MARK" in client.get(f"/api/v1/documents/{doc_id}/text").json()["text"]
    hits = client.post(f"/api/v1/documents/{doc_id}/search", json={"query": "T1MARK"}).json()
    assert hits["results"] and hits["results"][0]["source"]["line_start"] == 1


def test_one_byte_text_is_accepted():
    client = _client()
    doc_id = _upload(client, "one.txt", b"x")
    assert client.get(f"/api/v1/documents/{doc_id}/text").json()["text"] == "x"


def test_csv_upload_uses_logical_rows():
    client = _client()
    data = 'id,note\n1,"first\nstill, first"\n2,second\n'.encode("cp949")
    doc_id = _upload(client, "data.csv", data)
    chunk_ids = [c["chunk_id"] for c in client.get(f"/api/v1/documents/{doc_id}/chunks").json()["chunks"]]
    chunk = client.get(f"/api/v1/documents/{doc_id}/chunks/{chunk_ids[0]}").json()
    assert (chunk["source"]["type"], chunk["source"]["row_start"], chunk["source"]["row_end"]) == ("csv", 2, 3)
    assert '"first\nstill, first"' in chunk["content"]                 # a quoted newline stays inside its row
    assert chunk["source"].get("line_start") is None                   # physical lines are never called rows


def test_cp949_source_code_is_accepted():
    client = _client()
    doc_id = _upload(client, "script.py", "# 주석\nprint('안녕')\n".encode("cp949"))
    assert "안녕" in client.get(f"/api/v1/documents/{doc_id}/text").json()["text"]
