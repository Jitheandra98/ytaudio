"""Post-download validation using ffprobe."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .formats import codec_family
from .utils import coerce_float, coerce_int


@dataclass(slots=True)
class ProbeResult:
    """What ffprobe reports about a finished file."""

    path: Path
    ok: bool
    codec: str | None = None
    codec_family: str | None = None
    bitrate: int | None = None
    sample_rate: int | None = None
    channels: int | None = None
    duration: float | None = None
    container: str | None = None
    size: int | None = None
    error: str | None = None

    def as_dict(self) -> dict:
        return {
            "codec": self.codec,
            "codec_family": self.codec_family,
            "bitrate_bps": self.bitrate,
            "sample_rate": self.sample_rate,
            "channels": self.channels,
            "duration": round(self.duration, 3) if self.duration else None,
            "container": self.container,
            "size_bytes": self.size,
        }


def probe(path: Path, ffprobe: Path, *, timeout: int = 60) -> ProbeResult:
    """Run ffprobe and normalize the first audio stream it reports."""
    if not path.exists():
        return ProbeResult(path=path, ok=False, error="file does not exist")
    if path.stat().st_size == 0:
        return ProbeResult(path=path, ok=False, error="file is empty")

    cmd = [
        str(ffprobe),
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired:
        return ProbeResult(path=path, ok=False, error="ffprobe timed out")
    except OSError as exc:
        return ProbeResult(path=path, ok=False, error=f"ffprobe failed to start: {exc}")

    if proc.returncode != 0:
        message = (proc.stderr or "").strip().splitlines()
        return ProbeResult(
            path=path,
            ok=False,
            error=message[-1] if message else f"ffprobe exit {proc.returncode}",
        )

    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        return ProbeResult(path=path, ok=False, error=f"unparsable ffprobe output: {exc}")

    audio = next(
        (s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None
    )
    if audio is None:
        return ProbeResult(path=path, ok=False, error="no audio stream found")

    container_fmt = data.get("format", {}) or {}
    duration = coerce_float(audio.get("duration")) or coerce_float(
        container_fmt.get("duration")
    )
    bitrate = coerce_int(audio.get("bit_rate")) or coerce_int(
        container_fmt.get("bit_rate")
    )
    codec = audio.get("codec_name")

    return ProbeResult(
        path=path,
        ok=True,
        codec=codec,
        codec_family=codec_family(codec),
        bitrate=bitrate,
        sample_rate=coerce_int(audio.get("sample_rate")),
        channels=coerce_int(audio.get("channels")),
        duration=duration,
        container=container_fmt.get("format_name"),
        size=coerce_int(container_fmt.get("size")) or path.stat().st_size,
    )


def verify_output(
    result: ProbeResult,
    *,
    expected_codec_family: str | None = None,
    expected_duration: float | None = None,
    duration_tolerance: float = 3.0,
) -> list[str]:
    """Return a list of problems. An empty list means the file looks correct.

    Bitrate is deliberately *not* compared against an estimate: variable
    bitrate streams legitimately differ from any advertised average.
    """
    problems: list[str] = []
    if not result.ok:
        problems.append(result.error or "file could not be probed")
        return problems

    if not result.duration or result.duration <= 0:
        problems.append("no usable duration reported")
    elif expected_duration and expected_duration > 0:
        drift = abs(result.duration - expected_duration)
        # Allow the larger of the fixed tolerance and 2% of the runtime.
        allowed = max(duration_tolerance, expected_duration * 0.02)
        if drift > allowed:
            problems.append(
                f"duration {result.duration:.1f}s differs from expected "
                f"{expected_duration:.1f}s by {drift:.1f}s (possible truncation)"
            )

    if expected_codec_family and result.codec_family:
        if result.codec_family != expected_codec_family:
            problems.append(
                f"codec is {result.codec_family}, expected {expected_codec_family}"
            )

    if not result.channels:
        problems.append("no channel count reported")
    if not result.sample_rate:
        problems.append("no sample rate reported")

    return problems
