"""Cross-platform-safe filename construction.

Filenames produced here are intended to be valid on macOS (APFS), Linux
(ext4/btrfs) and Windows (NTFS) simultaneously, while preserving Unicode.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import Iterable

# Characters that are illegal on at least one mainstream filesystem.
_ILLEGAL_MAP = {
    "/": "-",
    "\\": "-",
    ":": " -",
    "*": "-",
    "?": "",
    '"': "'",
    "<": "(",
    ">": ")",
    "|": "-",
}

# Whitespace-like control characters become a space so words stay separated.
_CONTROL_WS_RE = re.compile(r"[\t\n\r\f\v]")
# Remaining control characters (C0 + DEL + C1) are never valid in a filename.
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")

# Zero-width / bidi characters that make filenames unusable in a terminal.
_INVISIBLE_RE = re.compile(r"[​-‏  ‪-‮⁠﻿]")

# Reserved device names on Windows (case-insensitive, with or without suffix).
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

DEFAULT_MAX_BYTES = 180
FALLBACK_NAME = "untitled"


def _truncate_bytes(text: str, max_bytes: int) -> str:
    """Truncate to at most ``max_bytes`` UTF-8 bytes without splitting a char."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    clipped = encoded[:max_bytes].decode("utf-8", errors="ignore")
    # Avoid ending mid-combining-sequence.
    while clipped and unicodedata.combining(clipped[-1]):
        clipped = clipped[:-1]
    return clipped.rstrip()


def sanitize_component(
    name: str,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    ascii_only: bool = False,
) -> str:
    """Return a single path component that is safe on macOS, Linux and Windows.

    Unicode is preserved unless ``ascii_only`` is requested.
    """
    if not isinstance(name, str):
        name = str(name or "")

    text = unicodedata.normalize("NFC", name)
    text = _CONTROL_WS_RE.sub(" ", text)
    text = _CONTROL_RE.sub("", text)
    text = _INVISIBLE_RE.sub("", text)

    for bad, good in _ILLEGAL_MAP.items():
        text = text.replace(bad, good)

    if ascii_only:
        text = unicodedata.normalize("NFKD", text)
        text = text.encode("ascii", "ignore").decode("ascii")

    # Collapse whitespace (including newlines already stripped above).
    text = re.sub(r"\s+", " ", text).strip()
    # Collapse runs of separators introduced by substitution.
    text = re.sub(r"\s*-\s*-\s*", " - ", text)
    text = text.strip(" .-_")

    # A component that is only dots ('.', '..') would escape the directory.
    if set(text) <= {"."} and text:
        text = ""

    text = _truncate_bytes(text, max_bytes)
    # Windows forbids trailing dots and spaces.
    text = text.rstrip(" .")

    if not text:
        return FALLBACK_NAME

    stem = text.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED:
        text = f"_{text}"

    return text


def sanitize_directory_name(name: str, *, ascii_only: bool = False) -> str:
    """Sanitize a value destined to become a directory name."""
    return sanitize_component(name, max_bytes=DEFAULT_MAX_BYTES, ascii_only=ascii_only)


def index_width(total: int | None) -> int:
    """Zero-padding width for playlist numbering.

    Always at least 3 so small playlists sort as 001, 002 ... and grows for
    larger playlists (1000 items -> width 4).
    """
    if not total or total < 1:
        return 3
    return max(3, len(str(int(total))))


def build_track_stem(
    index: int | None,
    title: str,
    artist: str | None = None,
    *,
    width: int = 3,
    ascii_only: bool = False,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> str:
    """Build '001 - Artist - Title' (or '001 - Title' when artist is unknown).

    The numeric prefix is never truncated; only the descriptive part is.
    """
    prefix = ""
    if index is not None:
        prefix = f"{int(index):0{max(1, width)}d} - "

    artist_clean = (artist or "").strip()
    title_clean = (title or "").strip()

    parts = [p for p in (artist_clean, title_clean) if p]
    body = " - ".join(parts) if parts else FALLBACK_NAME

    budget = max_bytes - len(prefix.encode("utf-8"))
    body = sanitize_component(body, max_bytes=max(24, budget), ascii_only=ascii_only)
    return f"{prefix}{body}"


def unique_path(
    directory: Path,
    stem: str,
    ext: str,
    *,
    reserved: Iterable[str] | None = None,
) -> Path:
    """Return a path in ``directory`` that collides with nothing.

    Never overwrites: identical titles get ' (2)', ' (3)' ... suffixes.
    ``reserved`` lets the caller block names planned but not yet written.
    """
    taken = {str(r) for r in (reserved or ())}
    suffix = ext if ext.startswith(".") else f".{ext}"

    candidate = directory / f"{stem}{suffix}"
    if not candidate.exists() and str(candidate) not in taken:
        return candidate

    for counter in range(2, 10000):
        candidate = directory / f"{stem} ({counter}){suffix}"
        if not candidate.exists() and str(candidate) not in taken:
            return candidate

    raise RuntimeError(f"Could not find a free filename for {stem!r} in {directory}")
