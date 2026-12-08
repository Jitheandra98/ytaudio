"""Audio format inspection and selection.

The selection policy answers one question: *which stream that YouTube actually
serves carries the most audio information?*  It never assumes "bigger file" or
"more impressive numbers" means better.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from .utils import coerce_float, coerce_int

# Perceptual efficiency multipliers used only to compare *different* codecs at
# similar bitrates.  These are widely used listening-test rules of thumb, not
# measurements: Opus is meaningfully more efficient than AAC at the same
# bitrate, AAC more than MP3.  Within a single codec, raw bitrate decides.
CODEC_EFFICIENCY: dict[str, float] = {
    "opus": 1.5,
    "vorbis": 1.1,
    "aac": 1.0,
    "mp4a": 1.0,
    "mp3": 0.9,
    "ac3": 0.8,
    "ec-3": 0.8,
    "unknown": 1.0,
}

# Tie-break preference when quality is otherwise indistinguishable.
CODEC_RANK: dict[str, int] = {
    "flac": 100,
    "alac": 100,
    "opus": 50,
    "aac": 40,
    "mp4a": 40,
    "vorbis": 30,
    "mp3": 20,
    "ec-3": 10,
    "ac3": 10,
    "unknown": 0,
}

LOSSLESS_FAMILIES = {"flac", "alac", "pcm"}

# Containers that natively carry each codec, used for lossless remuxing.
NATIVE_CONTAINER: dict[str, str] = {
    "opus": "opus",
    "vorbis": "ogg",
    "aac": "m4a",
    "mp4a": "m4a",
    "mp3": "mp3",
    "flac": "flac",
    "alac": "m4a",
}


def codec_family(acodec: Any) -> str:
    """Normalize a yt-dlp acodec string ('mp4a.40.2') to a family ('aac')."""
    if not acodec or not isinstance(acodec, str):
        return "unknown"
    value = acodec.strip().lower()
    if value in ("none", "null", ""):
        return "unknown"
    base = value.split(".")[0].split("-")[0]
    if base.startswith("mp4a") or base in ("aac", "aacl", "he"):
        return "aac"
    if base.startswith("opus"):
        return "opus"
    if base.startswith("vorbis"):
        return "vorbis"
    if base in ("mp3", "mp3a") or value.startswith("mp4a.69") or value.startswith("mp4a.6b"):
        return "mp3"
    if base.startswith("flac"):
        return "flac"
    if base.startswith("alac"):
        return "alac"
    if base.startswith("ec"):
        return "ec-3"
    if base.startswith("ac3"):
        return "ac3"
    if base.startswith("pcm"):
        return "pcm"
    return base or "unknown"


@dataclass(slots=True)
class AudioFormat:
    """A single downloadable stream, normalized from a yt-dlp format dict."""

    format_id: str
    ext: str
    acodec: str
    family: str
    vcodec: str
    audio_only: bool
    abr: float | None
    tbr: float | None
    asr: int | None
    channels: int | None
    filesize: int | None
    filesize_approx: int | None
    format_note: str
    protocol: str
    container: str
    language: str | None
    language_preference: int
    quality: float
    source_preference: int
    has_drm: bool
    is_drc: bool
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def lossless(self) -> bool:
        return self.family in LOSSLESS_FAMILIES

    @property
    def best_bitrate(self) -> float | None:
        """Audio bitrate if known, otherwise total bitrate for audio-only."""
        if self.abr:
            return self.abr
        if self.audio_only and self.tbr:
            return self.tbr
        return None

    @property
    def effective_bitrate(self) -> float:
        """Codec-weighted bitrate used only for cross-codec comparison."""
        if self.lossless:
            return 100000.0
        bitrate = self.best_bitrate
        if not bitrate:
            return 0.0
        return bitrate * CODEC_EFFICIENCY.get(self.family, 1.0)

    @property
    def size_estimate(self) -> int | None:
        return self.filesize or self.filesize_approx

    def native_container(self) -> str:
        return NATIVE_CONTAINER.get(self.family, self.ext or "m4a")


def parse_format(raw: dict[str, Any]) -> AudioFormat:
    """Normalize one yt-dlp format dict into an :class:`AudioFormat`."""
    acodec = raw.get("acodec") or "none"
    vcodec = raw.get("vcodec") or "none"
    format_id = str(raw.get("format_id") or "?")
    note = str(raw.get("format_note") or "")

    return AudioFormat(
        format_id=format_id,
        ext=str(raw.get("ext") or "?"),
        acodec=str(acodec),
        family=codec_family(acodec),
        vcodec=str(vcodec),
        audio_only=(vcodec in ("none", "None", "")) and acodec not in ("none", "None", ""),
        abr=coerce_float(raw.get("abr")),
        tbr=coerce_float(raw.get("tbr")),
        asr=coerce_int(raw.get("asr")),
        channels=coerce_int(raw.get("audio_channels")),
        filesize=coerce_int(raw.get("filesize")),
        filesize_approx=coerce_int(raw.get("filesize_approx")),
        format_note=note,
        protocol=str(raw.get("protocol") or ""),
        container=str(raw.get("container") or raw.get("ext") or ""),
        language=raw.get("language"),
        language_preference=coerce_int(raw.get("language_preference")) or 0,
        quality=coerce_float(raw.get("quality")) or 0.0,
        source_preference=coerce_int(raw.get("source_preference")) or 0,
        has_drm=bool(raw.get("has_drm")),
        # YouTube exposes dynamic-range-compressed duplicates as '251-drc'.
        is_drc=("drc" in format_id.lower().split("-")) or ("DRC" in note),
        raw=raw,
    )


def parse_formats(raw_formats: Iterable[dict[str, Any]]) -> list[AudioFormat]:
    """Normalize a list of yt-dlp format dicts, skipping storyboard entries."""
    out: list[AudioFormat] = []
    for raw in raw_formats or ():
        if not isinstance(raw, dict):
            continue
        if raw.get("format_note") == "storyboard" or raw.get("ext") == "mhtml":
            continue
        out.append(parse_format(raw))
    return out


def audio_only_formats(formats: Sequence[AudioFormat]) -> list[AudioFormat]:
    return [f for f in formats if f.audio_only and not f.has_drm]


def _sort_key(fmt: AudioFormat) -> tuple:
    """Descending sort key encoding the quality policy.

    Order of importance:
      1. original-language audio over dubbed tracks
      2. untouched stream over YouTube's dynamic-range-compressed duplicate
      3. codec-weighted bitrate (cross-codec comparison)
      4. raw bitrate (within-codec comparison)
      5. yt-dlp's own quality / source preference signals
      6. codec tie-break, then sample rate, then known size
    """
    return (
        fmt.language_preference,
        0 if fmt.is_drc else 1,
        round(fmt.effective_bitrate, 1),
        fmt.best_bitrate or 0.0,
        fmt.quality,
        fmt.source_preference,
        CODEC_RANK.get(fmt.family, 0),
        fmt.asr or 0,
        fmt.channels or 0,
        fmt.size_estimate or 0,
    )


def rank_formats(formats: Sequence[AudioFormat]) -> list[AudioFormat]:
    """Return audio-only formats sorted best-first."""
    return sorted(audio_only_formats(formats), key=_sort_key, reverse=True)


def select_best_audio(
    formats: Sequence[AudioFormat],
) -> tuple[AudioFormat | None, list[AudioFormat]]:
    """Pick the best audio-only stream.

    Returns ``(best, ranked)``.  If the video offers no audio-only stream the
    best muxed stream is returned instead so the caller can still proceed.
    """
    ranked = rank_formats(formats)
    if ranked:
        return ranked[0], ranked

    muxed = [f for f in formats if f.family != "unknown" and not f.has_drm]
    if not muxed:
        return None, []
    muxed.sort(key=_sort_key, reverse=True)
    return muxed[0], muxed


def estimated_size(fmt: AudioFormat, duration: float | None) -> int | None:
    """Known size if yt-dlp reported one, else derived from bitrate x duration."""
    if fmt.size_estimate:
        return fmt.size_estimate
    bitrate = fmt.best_bitrate
    if bitrate and duration:
        return int(bitrate * 1000 / 8 * duration)
    return None


def format_table_rows(
    formats: Sequence[AudioFormat], duration: float | None
) -> list[dict[str, str]]:
    """Build printable rows for ``--inspect``. Unknown values render as '-'."""
    from .utils import human_bytes

    rows: list[dict[str, str]] = []
    for fmt in formats:
        bitrate = fmt.best_bitrate
        rows.append(
            {
                "id": fmt.format_id,
                "ext": fmt.ext,
                "codec": fmt.acodec,
                "bitrate": f"{bitrate:.0f}k" if bitrate else "-",
                "asr": f"{fmt.asr} Hz" if fmt.asr else "-",
                "ch": str(fmt.channels) if fmt.channels else "-",
                "container": fmt.container or fmt.ext or "-",
                "size": human_bytes(estimated_size(fmt, duration)),
                # yt-dlp already writes 'DRC' into format_note, so only add it
                # when the note does not mention it.
                "note": ", ".join(
                    part
                    for part in (
                        fmt.format_note or None,
                        "DRC" if fmt.is_drc and "DRC" not in fmt.format_note else None,
                        fmt.language or None,
                    )
                    if part
                ),
            }
        )
    return rows


def build_format_selector(fmt: AudioFormat | None) -> str:
    """yt-dlp format string: our pick first, then progressively safer fallbacks."""
    fallback = "bestaudio[vcodec=none]/bestaudio/best"
    if fmt is None:
        return fallback
    return f"{fmt.format_id}/{fallback}"
