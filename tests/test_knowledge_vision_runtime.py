"""R21 FIX-03: the real Vision runtime call to the AI Gateway.

The capability file decides whether Vision is allowed and which model the Gateway would use;
the analyzer is the actual HTTP call. The tests pin both the wire shape and the explicit
Mock/real boundary: an injected analyzer wins, an unconfigured Gateway does not pretend.
"""

from __future__ import annotations

import json

import httpx
import pytest

from app import config as app_config
from app.knowledge import vision as vision_module
from app.knowledge.vision import GatewayVisionAnalyzer, VisionEngine, load_vision_capability
from tests.knowledge_fixtures import png_bytes


def capability_path(tmp_path, available=True, model="gateway-vlm"):
    path = tmp_path / "vision.json"
    payload = {
        "available": available,
        "engine": "gateway",
        "model": model,
        "capability_source": "gateway:/admin/ai-gateway/api/capabilities?format=knowledge",
    }
    if not available:
        payload["models"] = [{"id": "text-only", "capabilities": ["text"]}]
        payload.pop("model")
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_analyzer_posts_the_image_to_the_gateway_route(tmp_path, monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "표는 3개 열이다."}}]})

    analyzer = GatewayVisionAnalyzer(
        base_url="http://gateway.test", route="hd2ai-admin", token="route-token",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setenv("KNOWLEDGE_VISION_CAPABILITY_FILE", str(capability_path(tmp_path)))
    engine = VisionEngine(load_vision_capability(), analyzer=analyzer)
    result = engine.analyze(png_bytes(), "image/png", "")
    assert result.available is True and result.text == "표는 3개 열이다."
    assert result.engine == "gateway" and result.model == "gateway-vlm"
    assert seen["url"] == "http://gateway.test/internal/hd2ai-admin/chat/completions"
    assert seen["auth"] == "Bearer route-token"
    body = seen["body"]
    assert body["stream"] is False
    content = body["messages"][0]["content"]
    assert content[0]["type"] == "text" and content[0]["text"]
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert "model" not in body  # the Gateway route owns the model


def test_from_settings_binds_the_analyzer_only_when_configured(tmp_path, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_VISION_CAPABILITY_FILE", str(capability_path(tmp_path)))
    monkeypatch.setattr(app_config.settings, "KNOWLEDGE_VISION_GATEWAY_URL", "")
    monkeypatch.setattr(app_config.settings, "KNOWLEDGE_VISION_GATEWAY_TOKEN", "")
    engine = VisionEngine.from_settings()
    assert engine.analyze(png_bytes(), "image/png").error == "analyzer_not_bound"

    monkeypatch.setattr(app_config.settings, "KNOWLEDGE_VISION_GATEWAY_URL", "http://gateway.test")
    monkeypatch.setattr(app_config.settings, "KNOWLEDGE_VISION_GATEWAY_ROUTE", "hd2ai-admin")
    monkeypatch.setattr(app_config.settings, "KNOWLEDGE_VISION_GATEWAY_TOKEN", "route-token")
    bound = VisionEngine.from_settings()
    assert bound.status().available is True
    assert isinstance(bound._analyzer, GatewayVisionAnalyzer)


def test_gateway_failure_is_reported_not_invented(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"detail": "PRIVATE failure"})

    analyzer = GatewayVisionAnalyzer(
        base_url="http://gateway.test", route="hd2ai-admin", token="route-token",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    engine = VisionEngine(load_vision_capability(str(capability_path(tmp_path))), analyzer=analyzer)
    result = engine.analyze(png_bytes(), "image/png")
    assert result.available is False
    assert result.text == ""
    assert result.error == "vision_failed:RuntimeError"
    assert "PRIVATE" not in result.error


def test_vision_is_not_called_when_the_capability_denies_it(tmp_path):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "should not happen"}}]})

    analyzer = GatewayVisionAnalyzer(
        base_url="http://gateway.test", route="hd2ai-admin", token="route-token",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    engine = VisionEngine(load_vision_capability(str(capability_path(tmp_path, available=False))), analyzer=analyzer)
    result = engine.analyze(png_bytes(), "image/png")
    assert calls == []
    assert result.available is False and result.text == ""


def test_empty_image_and_missing_text_are_distinct_errors(tmp_path):
    def empty(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})

    analyzer = GatewayVisionAnalyzer(
        base_url="http://gateway.test", route="hd2ai-admin", token="route-token",
        client=httpx.Client(transport=httpx.MockTransport(empty)),
    )
    with pytest.raises(RuntimeError):
        analyzer(b"", "image/png", "")
    with pytest.raises(RuntimeError) as excinfo:
        analyzer(b"image", "image/png", "")
    assert "vision_empty_answer" in str(excinfo.value)
