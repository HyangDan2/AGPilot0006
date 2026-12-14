"""Vision Engine interface (WP-07 / FIX-03).

A vision model is never chosen here. The deployment writes the Gateway's model capability
snapshot to ``KNOWLEDGE_VISION_CAPABILITY_FILE``; this module reads it, reports the model and
its source, and calls whatever analyzer the deployment bound to it. When no capability says
"vision", the engine reports ``vision_unavailable`` and falls back to OCR or the document's own
text layer — it never invents a description.

``GatewayVisionAnalyzer`` is the real runtime call: it posts the image to the AI Gateway's
``/internal/{route}/chat/completions`` route, which owns the model choice.  The Mock/real
boundary is explicit — an injected analyzer always wins (tests), and without a Gateway URL and
route token the analyzer is not bound at all, so ``status()`` says ``analyzer_not_bound`` rather
than pretending Vision ran.
"""

from __future__ import annotations

import base64
import io
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import httpx

from app.config import settings
from app.knowledge.contracts import VisionCapability

Analyzer = Callable[[bytes, str, str], str]
DEFAULT_VISION_PROMPT = (
    "이 이미지의 내용을 한국어로 설명하세요. 표·차트·도식은 구조와 핵심 수치를 보존하고, "
    "읽을 수 없는 부분은 추측하지 말고 '판독 불가'라고 적으세요."
)


@dataclass
class VisionResult:
    available: bool
    text: str = ""
    engine: str = "none"
    model: Optional[str] = None
    capability_source: str = "none"
    error: Optional[str] = None


class VisionEngine:
    def __init__(
        self,
        capability: VisionCapability,
        *,
        analyzer: Optional[Analyzer] = None,
        ocr: Optional[Callable[[bytes, str], str]] = None,
    ) -> None:
        self.capability = capability
        self._analyzer = analyzer
        self._ocr = ocr

    @classmethod
    def from_settings(cls, analyzer: Optional[Analyzer] = None) -> "VisionEngine":
        capability = load_vision_capability()
        if analyzer is None and capability.available:
            analyzer = GatewayVisionAnalyzer.from_settings()
        return cls(capability, analyzer=analyzer)

    # ------------------------------------------------------------------ status
    def status(self) -> VisionCapability:
        capability = self.capability.model_copy(deep=True)
        if capability.available and self._analyzer is None:
            capability.available = False
            capability.reason = "analyzer_not_bound"
        if not capability.ocr_fallback:
            capability.ocr_engine = None
        return capability

    def available(self) -> bool:
        return self.status().available

    # ------------------------------------------------------------------ analysis
    def analyze(self, image_bytes: bytes, mime_type: str, prompt: str = "") -> VisionResult:
        status = self.status()
        if not image_bytes:
            return VisionResult(False, engine="none", error="empty_image")
        if status.available and self._analyzer is not None:
            try:
                text = self._analyzer(image_bytes, mime_type, prompt)
                return VisionResult(
                    True,
                    text=text or "",
                    engine=status.engine,
                    model=status.model,
                    capability_source=status.capability_source,
                )
            except Exception as exc:
                ocr_text = self._try_ocr(image_bytes, mime_type)
                return VisionResult(
                    bool(ocr_text),
                    text=ocr_text or "",
                    engine="ocr" if ocr_text else "none",
                    model=status.model,
                    capability_source=status.capability_source,
                    error=f"vision_failed:{type(exc).__name__}",
                )
        ocr_text = self._try_ocr(image_bytes, mime_type)
        if ocr_text:
            return VisionResult(True, text=ocr_text, engine="ocr", capability_source="ocr_fallback")
        return VisionResult(
            False,
            engine="none",
            model=status.model,
            capability_source=status.capability_source,
            error=status.reason or "vision_unavailable",
        )

    def _try_ocr(self, image_bytes: bytes, mime_type: str) -> Optional[str]:
        if not self.capability.ocr_fallback:
            return None
        if self._ocr is not None:
            try:
                return self._ocr(image_bytes, mime_type)
            except Exception:
                return None
        from app.knowledge import ocr  # WO-R3.2: the tesseract executable, configured languages

        return ocr.image_to_text(image_bytes)


class GatewayVisionAnalyzer:
    """Real Vision runtime call: AGTools -> AI Gateway ``/internal/{route}/chat/completions``.

    The Gateway route owns the model; this class only carries the image and the prompt.  It is
    constructed from settings and never from a request body, so a document cannot ask for a
    different model or endpoint.
    """

    def __init__(
        self,
        *,
        base_url: str,
        route: str,
        token: str,
        model: Optional[str] = None,
        timeout: float = 60.0,
        client: Optional[httpx.Client] = None,
        max_tokens: int = 1024,
    ) -> None:
        self.base_url = (base_url or "").strip().rstrip("/")
        self.route = (route or "").strip()
        self.token = token or ""
        self.model = model
        self.timeout = float(timeout)
        self._client = client
        self.max_tokens = max_tokens
        self.extra_body: Dict[str, Any] = {}

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.token and self.route)

    @classmethod
    def from_settings(cls) -> Optional["GatewayVisionAnalyzer"]:
        analyzer = cls(
            base_url=getattr(settings, "KNOWLEDGE_VISION_GATEWAY_URL", "") or "",
            route=getattr(settings, "KNOWLEDGE_VISION_GATEWAY_ROUTE", "") or "",
            token=getattr(settings, "KNOWLEDGE_VISION_GATEWAY_TOKEN", "") or "",
            timeout=float(getattr(settings, "KNOWLEDGE_VISION_TIMEOUT_SECONDS", 60) or 60),
        )
        return analyzer if analyzer.configured else None

    def endpoint(self) -> str:
        return f"{self.base_url}/internal/{self.route}/chat/completions"

    def payload(self, image: bytes, mime_type: str, prompt: str = "") -> Dict[str, Any]:
        data = base64.b64encode(image).decode("ascii")
        body: Dict[str, Any] = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt or DEFAULT_VISION_PROMPT},
                        {"type": "image_url", "image_url": {"url": f"data:{mime_type or 'image/png'};base64,{data}"}},
                    ],
                }
            ],
            "stream": False,
            "max_tokens": self.max_tokens,
        }
        if self.model:
            body["model"] = self.model
        # WO-R33: callers that need a short, structured answer (the verification judge) ask the route
        # for reasoning off / task instructions; the Gateway still owns the model.
        body.update(getattr(self, "extra_body", None) or {})
        return body

    def __call__(self, image_bytes: bytes, mime_type: str, prompt: str = "") -> str:
        if not image_bytes:
            raise RuntimeError("empty_image")
        if not self.configured:
            raise RuntimeError("vision_gateway_not_configured")
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        client_kwargs = {"timeout": self.timeout, "trust_env": False}
        if self._client is not None:
            response = self._client.post(self.endpoint(), json=self.payload(image_bytes, mime_type, prompt), headers=headers)
        else:
            with httpx.Client(**client_kwargs) as client:
                response = client.post(self.endpoint(), json=self.payload(image_bytes, mime_type, prompt), headers=headers)
        if response.status_code >= 400:
            raise RuntimeError(f"vision_gateway_http_{response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise RuntimeError("vision_gateway_non_json") from exc
        text = _extract_message_text(body)
        if not text:
            raise RuntimeError("vision_empty_answer")
        return text


def _extract_message_text(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(parts).strip()
    return ""


def load_vision_capability(path: Optional[str] = None) -> VisionCapability:
    """Read the deployment's Gateway capability snapshot.

    Accepted file shape (written by ops, sourced from the Gateway)::

        {"available": true, "engine": "gateway", "model": "<gateway model id>",
         "capability_source": "gateway:/v1/models", "ocr_fallback": true,
         "ocr_engine": "tesseract"}
    """

    candidate = path or os.getenv("KNOWLEDGE_VISION_CAPABILITY_FILE") or getattr(
        settings, "KNOWLEDGE_VISION_CAPABILITY_FILE", None
    )
    if not candidate:
        # WO-B01-S04-NATIVE-HF01 (WP-05 / UAT-007): in Desktop DTA mode (`provider-adapter`),
        # dynamically probe DTA's live `/ready` route status without requiring a static ops file.
        gw_url = (os.getenv("KNOWLEDGE_VISION_GATEWAY_URL") or "").strip().rstrip("/")
        gw_route = (os.getenv("KNOWLEDGE_VISION_GATEWAY_ROUTE") or "").strip()
        if gw_url and gw_route == "provider-adapter":
            try:
                with httpx.Client(timeout=2.0, trust_env=False) as client:
                    resp = client.get(f"{gw_url}/ready")
                    body = resp.json() if resp.content else {}
                routes = body.get("routes") if isinstance(body, dict) else {}
                vision_route = routes.get("vision") if isinstance(routes, dict) else None
                chat_route = routes.get("chat") if isinstance(routes, dict) else None
                if isinstance(vision_route, dict) and vision_route.get("ready"):
                    return VisionCapability(
                        available=True,
                        engine="gateway",
                        model=str(vision_route.get("model_id") or vision_route.get("model") or "assigned"),
                        capability_source="dta:/ready:vision",
                        ocr_fallback=bool(getattr(settings, "KNOWLEDGE_OCR_ENABLED", False)),
                        ocr_engine="tesseract" if getattr(settings, "KNOWLEDGE_OCR_ENABLED", False) else None,
                    )
                if (
                    isinstance(chat_route, dict)
                    and chat_route.get("ready")
                    and "vision" in (chat_route.get("capabilities") or [])
                ):
                    return VisionCapability(
                        available=True,
                        engine="gateway",
                        model=str(chat_route.get("model_id") or chat_route.get("model") or "assigned"),
                        capability_source="dta:/ready:chat",
                        ocr_fallback=bool(getattr(settings, "KNOWLEDGE_OCR_ENABLED", False)),
                        ocr_engine="tesseract" if getattr(settings, "KNOWLEDGE_OCR_ENABLED", False) else None,
                    )
                return VisionCapability(
                    available=False,
                    engine="none",
                    capability_source="dta:/ready",
                    ocr_fallback=bool(getattr(settings, "KNOWLEDGE_OCR_ENABLED", False)),
                    ocr_engine="tesseract" if getattr(settings, "KNOWLEDGE_OCR_ENABLED", False) else None,
                    reason="vision_not_assigned",
                )
            except Exception as exc:  # noqa: BLE001
                return VisionCapability(
                    available=False,
                    engine="none",
                    capability_source="dta:/ready",
                    ocr_fallback=bool(getattr(settings, "KNOWLEDGE_OCR_ENABLED", False)),
                    ocr_engine="tesseract" if getattr(settings, "KNOWLEDGE_OCR_ENABLED", False) else None,
                    reason=f"dta_ready_probe_failed:{type(exc).__name__}",
                )
        return VisionCapability(
            available=False,
            engine="none",
            capability_source="none",
            ocr_fallback=bool(getattr(settings, "KNOWLEDGE_OCR_ENABLED", False)),
            ocr_engine="tesseract" if getattr(settings, "KNOWLEDGE_OCR_ENABLED", False) else None,
            reason="no_capability_file",
        )
    file_path = Path(candidate)
    if not file_path.exists():
        return VisionCapability(
            available=False, engine="none", capability_source=f"file:{candidate}", reason="capability_file_missing"
        )
    try:
        payload = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return VisionCapability(
            available=False,
            engine="none",
            capability_source=f"file:{candidate}",
            reason=f"capability_file_invalid:{type(exc).__name__}",
        )
    models = payload.get("models") or []
    selected = payload.get("model")
    if not selected and models:
        # Pick the first model whose declared capabilities include vision; never a name list.
        for model in models:
            caps = [str(item).lower() for item in model.get("capabilities", [])]
            if "vision" in caps or "image_input" in caps or model.get("vision") is True:
                selected = model.get("id") or model.get("name")
                break
    available = bool(payload.get("available", bool(selected))) and bool(
        payload.get("vision", True)
    )
    if payload.get("models") and not selected:
        available = False
    return VisionCapability(
        available=available,
        engine=str(payload.get("engine", "gateway")),
        model=selected,
        capability_source=str(payload.get("capability_source", f"file:{candidate}")),
        # WO-R3.2: OCR is this host's capability (tesseract here), not the Gateway's; the payload
        # can add it but never switch off a locally enabled engine.
        ocr_fallback=bool(getattr(settings, "KNOWLEDGE_OCR_ENABLED", False) or payload.get("ocr_fallback")),
        ocr_engine=payload.get("ocr_engine"),
        reason=None if available else "capability_absent",
    )
