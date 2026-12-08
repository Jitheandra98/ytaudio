"""Small shared helpers with no heavy dependencies."""

from __future__ import annotations

import re
import shutil
import unicodedata
from pathlib import Path
from typing import Any, Iterable

_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def human_bytes(num: float | int | None) -> str:
    """Format a byte count for humans. Returns '-' for unknown values."""
    if num is None:
        return "-"
    try:
        value = float(num)
    except (TypeError, ValueError):
        return "-"
    if value < 0:
        return "-"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def human_duration(seconds: float | int | None) -> str:
    """Format seconds as H:MM:SS or M:SS. Returns '-' for unknown values."""
    if seconds is None:
        return "-"
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return "-"
    if total < 0:
        return "-"
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def coerce_int(value: Any) -> int | None:
    """Best-effort int conversion that never raises."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None


def coerce_float(value: Any) -> float | None:
    """Best-effort float conversion that never raises."""
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if result != result:  # NaN
        return None
    return result


def is_youtube_id(value: Any) -> bool:
    """True if the value looks like a canonical 11-character YouTube video id."""
    return isinstance(value, str) and bool(_YT_ID_RE.match(value))


def normalize_text(value: str) -> str:
    """NFC-normalize and collapse whitespace, preserving Unicode."""
    text = unicodedata.normalize("NFC", value)
    text = text.replace("​", "").replace("﻿", "")
    return re.sub(r"\s+", " ", text).strip()


def free_disk_bytes(path: Path) -> int | None:
    """Free bytes on the filesystem containing ``path`` (walks up if missing)."""
    probe = path
    for _ in range(64):
        if probe.exists():
            try:
                return shutil.disk_usage(probe).free
            except OSError:
                return None
        if probe.parent == probe:
            return None
        probe = probe.parent
    return None


def dedupe(items: Iterable[str]) -> list[str]:
    """Order-preserving de-duplication."""
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out
