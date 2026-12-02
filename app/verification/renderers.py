"""WO-R33 WP-06/WP-08: layout renderers (LibreOffice, Chromium) and PDF rasterisation.

Nothing here falls back silently.  A renderer that is not installed reports itself as
unavailable and the caller decides (verification → ``UNVERIFIED``; layout preview → "not
available on this server"); a structured preview is never passed off as layout evidence.

* Office (DOCX/XLSX/PPTX) → PDF: LibreOffice headless (``soffice``), isolated profile per call,
  no macros, hard timeout.
* HTML → PDF / PNG: Chromium headless with the network mapped away (``--host-resolver-rules``),
  so a document cannot fetch remote content while it is rendered.
* PDF → PNG pages: PyMuPDF, bounded page count and pixel size.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import List, Optional

__all__ = ["RendererInfo", "soffice_info", "chromium_info", "office_to_pdf", "html_to_pdf_browser",
           "url_screenshot", "rasterize_pdf", "RenderError", "RasterPage"]

OFFICE_TIMEOUT = float(os.environ.get("AGTOOLS_SOFFICE_TIMEOUT", "120"))
BROWSER_TIMEOUT = float(os.environ.get("AGTOOLS_CHROMIUM_TIMEOUT", "60"))


class RenderError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass
class RendererInfo:
    name: str
    available: bool
    path: Optional[str] = None
    version: Optional[str] = None
    reason: str = ""

    def as_dict(self) -> dict:
        return {"name": self.name, "available": self.available, "version": self.version, "reason": self.reason}


def _version(cmd: List[str]) -> Optional[str]:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = (out.stdout or out.stderr or "").strip().splitlines()
    return text[0][:120] if text else None


@lru_cache(maxsize=1)
def soffice_info() -> RendererInfo:
    candidates = [os.environ.get("AGTOOLS_SOFFICE", "").strip(), shutil.which("soffice") or "",
                  shutil.which("libreoffice") or ""]
    if sys.platform == "darwin":
        candidates.append("/Applications/LibreOffice.app/Contents/MacOS/soffice")
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", "")):
            if base:
                candidates.append(str(Path(base) / "LibreOffice" / "program" / "soffice.exe"))
    for path in candidates:
        if path and Path(path).is_file():
            return RendererInfo("libreoffice", True, path, _version([path, "--version"]))
    return RendererInfo("libreoffice", False, reason="soffice_not_installed")


@lru_cache(maxsize=1)
def chromium_info() -> RendererInfo:
    candidates = [os.environ.get("AGTOOLS_CHROMIUM", "").strip()]
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "chrome", "msedge"):
        candidates.append(shutil.which(name) or "")
    if sys.platform == "darwin":
        candidates += ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                       "/Applications/Chromium.app/Contents/MacOS/Chromium"]
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", "")):
            if base:
                candidates += [str(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"),
                               str(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe")]
    candidates.append("/opt/pw-browsers/chromium")
    for path in candidates:
        if path and Path(path).is_file():
            return RendererInfo("chromium", True, path, _version([path, "--headless=new", "--version"]))
    return RendererInfo("chromium", False, reason="chromium_not_installed")


def _tail(stderr: bytes) -> str:
    lines = [line for line in (stderr or b"").decode("utf-8", "replace").splitlines() if line.strip()]
    return " | ".join(lines[-3:])[:300]


def office_to_pdf(data: bytes, suffix: str) -> bytes:
    info = soffice_info()
    if not info.available:
        raise RenderError("renderer_unavailable", info.reason)
    with tempfile.TemporaryDirectory(prefix="agtools-soffice-") as work:
        work_path = Path(work)
        source = work_path / f"input{suffix}"
        source.write_bytes(data)
        profile = work_path / "profile"
        cmd = [info.path, f"-env:UserInstallation={profile.as_uri()}", "--headless", "--norestore", "--nologo",
               "--nodefault", "--nolockcheck", "--convert-to", "pdf", "--outdir", str(work_path), str(source)]
        try:
            subprocess.run(cmd, capture_output=True, timeout=OFFICE_TIMEOUT, check=False,
                           env={**os.environ, "HOME": str(work_path)})
        except subprocess.TimeoutExpired as exc:
            raise RenderError("render_timeout", "libreoffice") from exc
        target = work_path / "input.pdf"
        if not target.is_file() or target.stat().st_size == 0:
            raise RenderError("render_failed", "libreoffice produced no PDF")
        return target.read_bytes()


def _chromium_base(info: RendererInfo, work: Path) -> List[str]:
    return [info.path, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
            "--disable-extensions", "--disable-sync", "--hide-scrollbars", f"--user-data-dir={work / 'profile'}"] + (
        # The browser sandbox stays on; only a deployment that runs AGTools as root sets this.
        ["--no-sandbox"] if os.environ.get("AGTOOLS_CHROMIUM_NO_SANDBOX", "0") == "1" else [])


def html_to_pdf_browser(html_text: str, *, allow_network: bool = False) -> bytes:
    info = chromium_info()
    if not info.available:
        raise RenderError("renderer_unavailable", info.reason)
    with tempfile.TemporaryDirectory(prefix="agtools-chromium-") as work:
        work_path = Path(work)
        page = work_path / "page.html"
        page.write_text(html_text, encoding="utf-8")
        target = work_path / "out.pdf"
        cmd = _chromium_base(info, work_path) + [f"--print-to-pdf={target}", "--no-pdf-header-footer"]
        if not allow_network:
            cmd.append("--host-resolver-rules=MAP * ~NOTFOUND")
        cmd.append(page.as_uri())
        try:
            done = subprocess.run(cmd, capture_output=True, timeout=BROWSER_TIMEOUT, check=False)
        except subprocess.TimeoutExpired as exc:
            raise RenderError("render_timeout", "chromium") from exc
        if not target.is_file() or target.stat().st_size == 0:
            raise RenderError("render_failed", "chromium produced no PDF: " + _tail(done.stderr))
        return target.read_bytes()


def url_screenshot(url: str, *, width: int = 1280, height: int = 900) -> bytes:
    info = chromium_info()
    if not info.available:
        raise RenderError("renderer_unavailable", info.reason)
    with tempfile.TemporaryDirectory(prefix="agtools-chromium-") as work:
        work_path = Path(work)
        target = work_path / "shot.png"
        cmd = _chromium_base(info, work_path) + [f"--screenshot={target}", f"--window-size={int(width)},{int(height)}",
                                                  "--virtual-time-budget=4000", url]
        try:
            done = subprocess.run(cmd, capture_output=True, timeout=BROWSER_TIMEOUT, check=False)
        except subprocess.TimeoutExpired as exc:
            raise RenderError("render_timeout", "chromium") from exc
        if not target.is_file() or target.stat().st_size == 0:
            raise RenderError("render_failed", "chromium produced no screenshot: " + _tail(done.stderr))
        return target.read_bytes()


@dataclass
class RasterPage:
    page: int
    width: int
    height: int
    png: bytes
    sha256: str = field(default="")

    def __post_init__(self) -> None:
        if not self.sha256:
            self.sha256 = "sha256:" + hashlib.sha256(self.png).hexdigest()


def rasterize_pdf(data: bytes, *, max_pages: int = 12, max_px: int = 1600) -> tuple:
    """(pages, total_page_count) — every page rendered at a scale that keeps the long side ≤ max_px."""
    import pymupdf

    pages: List[RasterPage] = []
    with pymupdf.open(stream=data, filetype="pdf") as document:
        total = document.page_count
        for index in range(min(total, max(1, int(max_pages)))):
            page = document[index]
            long_side = max(page.rect.width, page.rect.height) or 1
            zoom = min(4.0, max(0.5, float(max_px) / long_side))
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
            pages.append(RasterPage(index + 1, pix.width, pix.height, pix.tobytes("png")))
    return pages, total


def image_page(data: bytes, *, max_px: int = 1600) -> RasterPage:
    from PIL import Image
    import io

    with Image.open(io.BytesIO(data)) as image:
        image = image.convert("RGB")
        scale = min(1.0, float(max_px) / max(image.size))
        if scale < 1.0:
            image = image.resize((max(1, int(image.width * scale)), max(1, int(image.height * scale))))
        out = io.BytesIO()
        image.save(out, format="PNG")
        return RasterPage(1, image.width, image.height, out.getvalue())
