"""`Content-Disposition` helpers for downloads with non-ASCII filenames.

HTTP header values are encoded as latin-1. Writing a document name straight into
``Content-Disposition`` therefore raises ``UnicodeEncodeError`` for Korean, Chinese, emoji or any
other name outside latin-1, which surfaces to the caller as a 500 on an otherwise valid download.

RFC 6266 / RFC 5987 solve this with two parts: an ASCII-only ``filename`` for legacy clients and
``filename*=UTF-8''<percent-encoded>`` for everything that understands the extended form.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from urllib.parse import quote

DEFAULT_FALLBACK = "document"


def _clean(value: str) -> str:
    """Strip control characters, quotes and backslashes so a name cannot break the header."""

    printable = "".join(ch for ch in str(value or "") if ch.isprintable() and ch not in '"\\')
    return " ".join(printable.split())


def ascii_fallback_filename(filename: str, fallback: str = DEFAULT_FALLBACK) -> str:
    """An ASCII-only name with the original extension kept, safe inside ``filename="..."``."""

    name = _clean(filename)
    path = PurePosixPath(name.replace("\\", "/"))
    suffix = "".join(ch for ch in path.suffix if ch.isascii() and (ch.isalnum() or ch == "."))
    stem = "".join(ch if (ch.isascii() and (ch.isalnum() or ch in "-_.")) else "_" for ch in path.stem)
    stem = stem.strip("._") or fallback
    return f"{stem}{suffix}"


def content_disposition(filename: str, disposition: str = "inline", fallback: str = DEFAULT_FALLBACK) -> str:
    """A latin-1 safe ``Content-Disposition`` value that still carries the real filename."""

    name = _clean(filename) or fallback
    return (
        f'{disposition}; filename="{ascii_fallback_filename(name, fallback=fallback)}"; '
        f"filename*=UTF-8''{quote(name, safe='')}"
    )
