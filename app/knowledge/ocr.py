"""Tesseract OCR for pages and images without a text layer (WO-R3.2 item 5).

Calls the ``tesseract`` executable directly (``stdin``/``stdout``), so no Python wrapper is needed and
the same code runs on Linux, macOS and Windows. OCR is *available* only when it is enabled, the
executable runs, and every configured language is installed; otherwise callers get ``None`` and
report the page as having no text, never a guess.
"""

from __future__ import annotations

import functools
import shutil
import subprocess
from typing import Any, Dict, List, Optional

from app.config import settings


def _command() -> Optional[str]:
    configured = (settings.KNOWLEDGE_OCR_TESSERACT_CMD or "").strip()
    return configured or shutil.which("tesseract")


def _languages() -> List[str]:
    return [lang for lang in (settings.KNOWLEDGE_OCR_LANGUAGES or "eng").replace(",", "+").split("+") if lang.strip()]


@functools.lru_cache(maxsize=8)
def _installed(command: str) -> tuple:
    try:
        done = subprocess.run([command, "--list-langs"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ()
    lines = (done.stdout or done.stderr or "").splitlines()
    return tuple(line.strip() for line in lines[1:] if line.strip())


def status() -> Dict[str, Any]:
    """What a deployment can rely on: enabled, engine found, languages installed."""
    command = _command() if settings.KNOWLEDGE_OCR_ENABLED else None
    languages = _languages()
    installed = list(_installed(command)) if command else []
    missing = [lang for lang in languages if lang not in installed]
    reason = None
    if not settings.KNOWLEDGE_OCR_ENABLED:
        reason = "ocr_disabled"
    elif not command:
        reason = "tesseract_not_found"
    elif missing:
        reason = "ocr_language_missing"
    return {"engine": "tesseract", "available": reason is None, "reason": reason,
            "languages": languages, "missing_languages": missing}


def available() -> bool:
    return status()["available"]


def image_to_text(image_bytes: bytes) -> Optional[str]:
    """Text of one image (PNG/JPEG/TIFF bytes), or ``None`` when OCR is unavailable or failed."""
    if not image_bytes or not available():
        return None
    try:
        done = subprocess.run(
            # preserve_interword_spaces: without it Korean comes back one syllable at a time
            # ("처 리 량"), which no search for "처리량" can match.
            [_command(), "stdin", "stdout", "-l", "+".join(_languages()),
             "--psm", str(settings.KNOWLEDGE_OCR_PSM or "4"), "-c", "preserve_interword_spaces=1"],
            input=image_bytes, capture_output=True, timeout=settings.KNOWLEDGE_OCR_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    text = done.stdout.decode("utf-8", errors="replace").replace("\x0c", "").strip()
    return text or None


def pdf_page_text(page: Any) -> Optional[str]:
    """OCR one PyMuPDF page (rendered at KNOWLEDGE_OCR_DPI)."""
    if not available():
        return None
    try:
        pixmap = page.get_pixmap(dpi=max(72, min(int(settings.KNOWLEDGE_OCR_DPI), 600)))
        return image_to_text(pixmap.tobytes("png"))
    except Exception:
        return None
