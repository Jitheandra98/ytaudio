"""yt-dlp orchestration: playlist walking, per-track download, resume, reporting."""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

import yt_dlp
from yt_dlp.utils import DownloadError, ExtractorError

from .config import TRANSCODING_MODES, Settings
from .deps import Toolchain
from .formats import (
    AudioFormat,
    NATIVE_CONTAINER,
    build_format_selector,
    parse_formats,
    select_best_audio,
)
from .logging_setup import YtdlpLogBridge, get_logger
from .metadata import apply_tags, build_tags, convert_cover
from .naming import build_track_stem, index_width, sanitize_directory_name
from .reporting import (
    ARCHIVE_NAME,
    PLAYLIST_INFO_NAME,
    STATUS_ALREADY,
    STATUS_FAILED,
    STATUS_SKIPPED,
    STATUS_SUCCESS,
    STATUS_UNAVAILABLE,
    RunReport,
    Summary,
    TrackRecord,
    load_failed_ids,
    load_reported_files,
    write_json_atomic,
)
from .utils import coerce_float, coerce_int, free_disk_bytes, human_bytes, normalize_text
from .verification import probe, verify_output

METADATA_DIR_NAME = ".ytaudio"
LOG_DIR_NAME = "logs"

#: message fragment -> (error_kind, is_permanent, hint)
_ERROR_SIGNATURES: tuple[tuple[str, str, bool, str | None], ...] = (
    ("private video", "private", True, "Sign in with --cookies-from-browser if you have access."),
    ("this video is private", "private", True, "Sign in with --cookies-from-browser if you have access."),
    ("video unavailable", "unavailable", True, None),
    ("has been removed", "deleted", True, None),
    ("no longer available", "deleted", True, None),
    ("account associated with this video has been terminated", "deleted", True, None),
    # Exact wording taken from yt-dlp's extractors, not guessed.
    ("available in your country", "geo_blocked", True, None),
    ("from your location", "geo_blocked", True, None),
    ("geo restriction", "geo_blocked", True, None),
    ("blocked it in your country", "geo_blocked", True, None),
    ("blocked it on copyright grounds", "geo_blocked", True, None),
    ("removed for violating", "deleted", True, None),
    ("age-restricted; requires authentication", "age_restricted", False,
     "Try --cookies-from-browser with a signed-in browser profile."),
    ("members-only", "members_only", True, "Requires a channel membership; try --cookies-from-browser."),
    ("join this channel", "members_only", True, "Requires a channel membership; try --cookies-from-browser."),
    ("confirm your age", "age_restricted", False, "Try --cookies-from-browser with a signed-in browser profile."),
    ("age-restricted", "age_restricted", False, "Try --cookies-from-browser with a signed-in browser profile."),
    ("inappropriate for some users", "age_restricted", False, "Try --cookies-from-browser with a signed-in browser profile."),
    ("confirm you're not a bot", "bot_check", False, "YouTube wants a signed-in session; use --cookies-from-browser."),
    ("cookies are no longer valid", "cookies_rotated", False,
     "YouTube rotated these cookies because the browser is still using them. "
     "Quit the browser fully and rerun, or sign in on a separate browser "
     "profile you never browse with and pass it as 'chrome:ProfileName'."),
    ("have likely been rotated", "cookies_rotated", False,
     "YouTube rotated these cookies because the browser is still using them. "
     "Quit the browser fully and rerun, or use a dedicated browser profile."),
    ("sign in to confirm", "login_required", False, "Use --cookies-from-browser with a signed-in browser profile."),
    ("http error 429", "rate_limited", False, "Slow down with --sleep 5 (or higher) and retry later."),
    ("too many requests", "rate_limited", False, "Slow down with --sleep 5 (or higher) and retry later."),
    ("requested format is not available", "no_format", False, "Run with --inspect to see what this video offers."),
    ("unable to download", "network", False, None),
    ("timed out", "network", False, None),
    ("timeout", "network", False, None),
    ("connection", "network", False, None),
    ("temporary failure in name resolution", "network", False, None),
    ("ffmpeg", "postprocessing", False, "Check 'ytaudio doctor' - FFmpeg may be missing or broken."),
    ("postprocessing", "postprocessing", False, None),
    ("no space left", "disk_full", False, "Free up disk space and rerun; completed tracks are kept."),
)


#: YouTube's messages use typographic quotes ("you\u2019re"), so normalize before matching.
_SMART_QUOTES = str.maketrans({"\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"'})


#: Browsers yt-dlp can read cookies from.
SUPPORTED_BROWSERS = (
    "brave", "chrome", "chromium", "edge", "firefox",
    "opera", "safari", "vivaldi", "whale",
)


def parse_cookies_browser(spec: str) -> tuple[str, str | None, str | None, str | None]:
    """Parse yt-dlp's ``BROWSER[+KEYRING][:PROFILE][::CONTAINER]`` syntax.

    Passing only the browser name would silently target the *default* profile,
    which is wrong for anyone signed in under a secondary Chrome profile.
    """
    text = (spec or "").strip()
    container = profile = keyring = None

    if "::" in text:
        text, container = text.split("::", 1)
    if ":" in text:
        text, profile = text.split(":", 1)
    if "+" in text:
        text, keyring = text.split("+", 1)

    browser = text.strip().lower()
    if browser not in SUPPORTED_BROWSERS:
        raise ValueError(
            f"Unsupported browser {browser!r}. Choose one of: "
            f"{', '.join(SUPPORTED_BROWSERS)}"
        )
    return (
        browser,
        (profile or "").strip() or None,
        (keyring or "").strip().upper() or None,
        (container or "").strip() or None,
    )


class AlreadyDownloaded(Exception):
    """yt-dlp skipped the download because its archive already lists this id."""


def classify_error(message: str) -> tuple[str, bool, str | None]:
    """Map a yt-dlp error message to ``(kind, permanent, hint)``."""
    text = (message or "").translate(_SMART_QUOTES).lower()
    for needle, kind, permanent, hint in _ERROR_SIGNATURES:
        if needle in text:
            return kind, permanent, hint
    return "unknown", False, None


def parse_rate(value: str | None) -> int | None:
    """Parse '2M', '500K', '1.5m' into bytes per second."""
    if not value:
        return None
    match = re.fullmatch(r"\s*([0-9]*\.?[0-9]+)\s*([kKmMgG]?)[bB]?/?[sS]?\s*", str(value))
    if not match:
        return None
    scale = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[match.group(2).lower()]
    return int(float(match.group(1)) * scale)


def parse_mp3_quality(bitrate: str | None) -> str | None:
    """Translate a user-facing bitrate into yt-dlp's ``preferredquality``.

    yt-dlp parses this as a float: values > 10 mean CBR kbps, values 0-10 mean
    LAME's VBR quality scale (0 = V0, the highest).
    """
    if not bitrate:
        return None
    text = str(bitrate).strip().lower()
    vbr = re.fullmatch(r"v\s*([0-9])", text)
    if vbr:
        return vbr.group(1)
    number = re.fullmatch(r"([0-9]+)\s*k?(?:bps)?", text)
    if number:
        return number.group(1)
    return None


def strip_playlist(url: str) -> str:
    """Drop playlist parameters so a single video is fetched in isolation."""
    return re.sub(r"[?&](list|start_radio|index|pp)=[^&]*", "", url)


def archive_line_id(line: str) -> str | None:
    """Extract the video id from one archive line.

    yt-dlp writes ``"{extractor} {id}"``. Only the *first* token is the
    extractor - an id may itself contain spaces - so split once, not on every
    space, or ids like 'Bjork - Joga' get truncated to their last word.
    """
    # Only the line terminator is stripped: the id itself is kept verbatim,
    # because trailing whitespace can be part of a non-YouTube id.
    stripped = line.rstrip("\r\n")
    if not stripped.strip():
        return None
    parts = stripped.split(maxsplit=1)
    return parts[1] if len(parts) == 2 else parts[0]


def read_archive_ids(path: Path) -> set[str]:
    """Parse a yt-dlp download archive ('youtube VIDEOID' per line)."""
    if not path.is_file():
        return set()
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return set()
    return {vid for vid in (archive_line_id(line) for line in lines) if vid}


def drop_archive_ids(path: Path, drop: set[str]) -> None:
    """Remove specific ids from the archive file, atomically."""
    if not drop or not path.is_file():
        return
    try:
        kept = [
            line
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.strip() and archive_line_id(line) not in drop
        ]
    except OSError:
        return
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
    os.replace(tmp, path)


def unique_stem(directory: Path, stem: str, reserved: set[str]) -> str:
    """Find a stem with no existing file of any extension and not yet reserved."""
    try:
        existing = {Path(name).stem for name in os.listdir(directory)}
    except OSError:
        existing = set()
    blocked = existing | reserved
    if stem not in blocked:
        return stem
    for counter in range(2, 10000):
        candidate = f"{stem} ({counter})"
        if candidate not in blocked:
            return candidate
    raise RuntimeError(f"Could not find a free filename for {stem!r}")


@dataclass(slots=True)
class Entry:
    """One playlist position, from the cheap flat extraction pass."""

    position: int
    video_id: str | None
    title: str | None
    url: str
    duration: float | None = None
    available: bool = True
    reason: str | None = None


@dataclass(slots=True)
class Target:
    """A resolved URL: either a playlist of entries or a single video."""

    url: str
    is_playlist: bool
    playlist_title: str | None
    playlist_id: str | None
    entries: list[Entry]
    uploader: str | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def total(self) -> int:
        return len(self.entries)


class Downloader:
    """Owns one run: resolves a target, then downloads each entry."""

    def __init__(self, settings: Settings, toolchain: Toolchain) -> None:
        self.settings = settings
        self.toolchain = toolchain
        self.log = get_logger()
        # One bridge for the whole run: a per-call bridge would restart the
        # repeat counter and let the same warning through on every extraction.
        self._log_bridge = YtdlpLogBridge(self.log)
        self._progress_last = 0.0
        self._captured_path: Path | None = None
        self._reported_files: dict[str, str] = {}

    # ------------------------------------------------------------------
    # yt-dlp option construction
    # ------------------------------------------------------------------
    def _base_opts(self) -> dict[str, Any]:
        settings = self.settings
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": False,
            "noprogress": True,
            "logger": self._log_bridge,
            "consoletitle": False,
            "color": {"stdout": "no_color", "stderr": "no_color"},
            # Reliability
            "retries": settings.retries,
            "fragment_retries": settings.fragment_retries,
            "extractor_retries": max(3, settings.retries // 2),
            "file_access_retries": 3,
            "socket_timeout": settings.socket_timeout,
            "continuedl": True,
            "retry_sleep_functions": {
                "http": lambda n: min(2 ** n, 60),
                "fragment": lambda n: min(2 ** n, 30),
                "extractor": lambda n: min(2 ** n, 30),
            },
            # Politeness: fragment-level parallelism only. Whole-video
            # parallelism is deliberately not used - it invites throttling
            # and 429s without meaningfully improving throughput.
            "concurrent_fragment_downloads": settings.concurrent_fragments,
            "noplaylist": True,
            "ignoreerrors": False,
            "overwrites": False,
            "windowsfilenames": True,
            "trim_file_name": 200,
            "restrictfilenames": False,
        }
        if settings.sleep_interval:
            opts["sleep_interval"] = settings.sleep_interval
            opts["max_sleep_interval"] = settings.sleep_interval * 2
        rate = parse_rate(settings.limit_rate)
        if rate:
            opts["ratelimit"] = rate
        if self.toolchain.ffmpeg_dir:
            opts["ffmpeg_location"] = self.toolchain.ffmpeg_dir
        js_runtimes = self.toolchain.js_runtimes_option
        if js_runtimes:
            opts["js_runtimes"] = js_runtimes
        if settings.cookies_browser:
            opts["cookiesfrombrowser"] = parse_cookies_browser(settings.cookies_browser)
        if settings.cookies_file:
            opts["cookiefile"] = str(Path(settings.cookies_file).expanduser())
        return opts

    def _postprocessors(self, source_format: AudioFormat | None) -> tuple[list[dict], list[str]]:
        """Build the postprocessor chain and any warnings the user must see."""
        settings = self.settings
        warnings: list[str] = []
        mode = settings.format

        if mode == "source" and settings.container == "original":
            return [], []

        if not self.toolchain.ffmpeg:
            if mode == "source":
                warnings.append(
                    "FFmpeg not found: keeping the original container instead of remuxing."
                )
                return [], warnings
            raise RuntimeError(
                f"--format {mode} needs FFmpeg, which was not found. Run 'ytaudio doctor'."
            )

        if mode == "source":
            # 'best' makes yt-dlp stream-copy into the codec's native container
            # (webm/opus -> .opus). Never a re-encode.
            return [{"key": "FFmpegExtractAudio", "preferredcodec": "best",
                     "preferredquality": None, "nopostoverwrites": False}], warnings

        source_family = source_format.family if source_format else None
        quality = None
        if mode == "mp3":
            quality = parse_mp3_quality(settings.bitrate)
            if quality is None:
                warnings.append(
                    f"Unrecognised bitrate {settings.bitrate!r}; using the encoder default."
                )

        if mode in TRANSCODING_MODES:
            if mode == "mp3":
                warnings.append(
                    f"Re-encoding a lossy {source_family or 'YouTube'} source to MP3 "
                    f"{settings.bitrate}. A higher nominal bitrate does not add back "
                    "information the source already discarded."
                )
            else:
                warnings.append(
                    f"{mode.upper()} preserves the decoded audio but cannot recover "
                    f"quality already lost in YouTube's {source_family or 'lossy'} encoding. "
                    "It is useful for editing workflows, not for higher fidelity."
                )
        elif mode == "opus" and source_family and source_family != "opus":
            warnings.append(
                f"Source is {source_family}, so producing Opus requires a lossy-to-lossy "
                "re-encode. Use --format source to keep the original stream."
            )
        elif mode == "m4a" and source_family not in ("aac", "mp4a", None):
            warnings.append(
                f"Source is {source_family}, so producing M4A requires a lossy-to-lossy "
                "re-encode. Use --format source to keep the original stream."
            )

        return [{"key": "FFmpegExtractAudio", "preferredcodec": mode,
                 "preferredquality": quality, "nopostoverwrites": False}], warnings

    def _expected_output_family(self, source_format: AudioFormat | None) -> str | None:
        """Codec family the finished file should have, for verification."""
        mode = self.settings.format
        source_family = source_format.family if source_format else None
        if mode == "source":
            return source_family
        if mode == "m4a":
            return "aac"
        if mode == "wav":
            return "pcm"
        return mode

    # ------------------------------------------------------------------
    # Target resolution
    # ------------------------------------------------------------------
    def resolve_target(self, url: str, *, no_playlist: bool = False) -> Target:
        """Cheap flat extraction: playlist title, entry ids/titles, ordering."""
        opts = self._base_opts()
        opts.update({
            "extract_flat": "in_playlist",
            "skip_download": True,
            "noplaylist": no_playlist,
            "playlist_items": None,
        })
        request_url = strip_playlist(url) if no_playlist else url

        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(request_url, download=False, process=False)

        if info is None:
            raise DownloadError(f"Nothing could be extracted from {url}")

        if info.get("_type") not in ("playlist", "multi_video"):
            video_id = info.get("id")
            return Target(
                url=url,
                is_playlist=False,
                playlist_title=None,
                playlist_id=None,
                uploader=info.get("uploader") or info.get("channel"),
                entries=[
                    Entry(
                        position=1,
                        video_id=video_id,
                        title=info.get("title"),
                        url=info.get("webpage_url")
                        or (f"https://www.youtube.com/watch?v={video_id}" if video_id else request_url),
                        duration=coerce_float(info.get("duration")),
                    )
                ],
                raw=info,
            )

        entries: list[Entry] = []
        for position, raw_entry in enumerate(info.get("entries") or [], start=1):
            if not isinstance(raw_entry, dict):
                entries.append(
                    Entry(position=position, video_id=None, title=None, url="",
                          available=False, reason="entry missing from playlist data")
                )
                continue
            video_id = raw_entry.get("id")
            entry_url = (
                raw_entry.get("url")
                or raw_entry.get("webpage_url")
                or (f"https://www.youtube.com/watch?v={video_id}" if video_id else "")
            )
            note = (raw_entry.get("title") or "").strip()
            unavailable = note in ("[Private video]", "[Deleted video]", "[Unavailable video]")
            entries.append(
                Entry(
                    position=position,
                    video_id=video_id,
                    title=raw_entry.get("title"),
                    url=entry_url,
                    duration=coerce_float(raw_entry.get("duration")),
                    available=not unavailable and bool(entry_url),
                    reason=note if unavailable else (None if entry_url else "no URL in playlist data"),
                )
            )

        return Target(
            url=url,
            is_playlist=True,
            playlist_title=info.get("title") or info.get("playlist_title"),
            playlist_id=info.get("id"),
            uploader=info.get("uploader") or info.get("channel"),
            entries=entries,
            raw=info,
        )

    def extract_video(self, url: str) -> dict[str, Any]:
        """Full (non-flat) extraction for one video: formats, tags, duration."""
        opts = self._base_opts()
        opts.update({"skip_download": True, "noplaylist": True})
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(strip_playlist(url), download=False)
        if info is None:
            raise DownloadError(f"No information returned for {url}")
        return ydl.sanitize_info(info) if hasattr(ydl, "sanitize_info") else info

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------
    def plan_directories(self, target: Target) -> tuple[Path, Path, Path]:
        """Return ``(media_dir, meta_dir, log_dir)`` for this target."""
        root = Path(self.settings.output).expanduser()
        if target.is_playlist:
            name = sanitize_directory_name(
                target.playlist_title or target.playlist_id or "playlist",
                ascii_only=self.settings.ascii_filenames,
            )
            media_dir = root / name
            meta_dir = media_dir
        else:
            media_dir = root
            # Keep a plain music folder clean: bookkeeping lives in a dot dir.
            meta_dir = root / METADATA_DIR_NAME
        return media_dir, meta_dir, meta_dir / LOG_DIR_NAME

    # ------------------------------------------------------------------
    # Progress
    # ------------------------------------------------------------------
    def _progress_hook(self, status: dict[str, Any]) -> None:
        state = status.get("status")
        if state == "downloading":
            now = time.monotonic()
            if now - self._progress_last < 0.5:
                return
            self._progress_last = now
            total = status.get("total_bytes") or status.get("total_bytes_estimate")
            done = status.get("downloaded_bytes") or 0
            if total:
                pct = min(100.0, done / total * 100)
                speed = status.get("speed")
                speed_text = f" @ {human_bytes(speed)}/s" if speed else ""
                print(
                    f"      {pct:5.1f}%  {human_bytes(done)} / {human_bytes(total)}{speed_text}   ",
                    end="\r",
                    flush=True,
                )
        elif state == "finished":
            print(" " * 78, end="\r", flush=True)

    def _postprocessor_hook(self, status: dict[str, Any]) -> None:
        if status.get("status") != "finished":
            return
        info = status.get("info_dict") or {}
        path = info.get("filepath") or info.get("_filename")
        if path and Path(path).suffix.lower() not in (".webp", ".jpg", ".jpeg", ".png"):
            self._captured_path = Path(path)

    # ------------------------------------------------------------------
    # Single track
    # ------------------------------------------------------------------
    def download_entry(
        self,
        entry: Entry,
        *,
        media_dir: Path,
        archive: Path,
        stem: str,
        playlist_title: str | None,
        track_total: int | None,
        info: dict[str, Any],
        source_format: AudioFormat | None,
    ) -> TrackRecord:
        """Download one already-extracted video and tag the result."""
        settings = self.settings
        record = TrackRecord(
            index=entry.position,
            # info['id'] is what yt-dlp writes to the download archive, so it is
            # the identity we key resume on.
            video_id=info.get("id") or entry.video_id,
            title=normalize_text(info.get("title") or entry.title or "") or None,
            source_url=info.get("webpage_url") or entry.url,
            status=STATUS_FAILED,
            duration_seconds=coerce_float(info.get("duration")),
        )
        if source_format is not None:
            record.selected_format_id = source_format.format_id
            record.source_codec = source_format.acodec
            record.source_bitrate_kbps = source_format.best_bitrate
            record.source_sample_rate = source_format.asr
            record.source_channels = source_format.channels
            record.source_container = source_format.ext

        postprocessors, warnings = self._postprocessors(source_format)
        record.warnings.extend(warnings)

        want_thumb = settings.embed_thumbnail or settings.write_thumbnail
        # A title such as 'Song %(title)s Remix' would otherwise be expanded by
        # yt-dlp's output template. '%%' renders as a single literal '%'.
        tmpl_stem = stem.replace("%", "%%")
        opts = self._base_opts()
        opts.update({
            "format": build_format_selector(source_format),
            "paths": {"home": str(media_dir)},
            "outtmpl": {
                "default": f"{tmpl_stem}.%(ext)s",
                "thumbnail": f"{tmpl_stem}.%(ext)s",
                "infojson": f"{tmpl_stem}.%(ext)s",
                "description": f"{tmpl_stem}.%(ext)s",
            },
            "download_archive": str(archive),
            "postprocessors": postprocessors,
            "writethumbnail": want_thumb,
            "writeinfojson": settings.write_info_json,
            "writedescription": settings.write_description,
            "progress_hooks": [self._progress_hook],
            "postprocessor_hooks": [self._postprocessor_hook],
            "noplaylist": True,
        })

        self._captured_path = None
        media_dir.mkdir(parents=True, exist_ok=True)

        with yt_dlp.YoutubeDL(opts) as ydl:
            result = ydl.extract_info(strip_playlist(entry.url), download=True)

        final_path = self._resolve_output_path(result, media_dir, stem)
        if final_path is None or not final_path.exists():
            # yt-dlp silently skips a download whose id is already archived.
            # That is 'already downloaded', not a failure.
            archived = read_archive_ids(archive)
            candidate_ids = {
                i for i in (record.video_id, entry.video_id,
                            (result or {}).get("id") if isinstance(result, dict) else None)
                if i
            }
            if candidate_ids & archived:
                raise AlreadyDownloaded(record.video_id or stem)
            raise DownloadError(
                "Download reported success but no output file was found "
                f"for {stem!r} in {media_dir}"
            )

        record.output_file = str(final_path)
        record.output_container = final_path.suffix.lstrip(".")
        try:
            record.output_size_bytes = final_path.stat().st_size
        except OSError:
            record.output_size_bytes = None

        # Did we re-encode, remux, or leave the bytes alone?
        source_family = source_format.family if source_format else None
        out_family = self._expected_output_family(source_format)
        record.output_codec = out_family
        if settings.format == "source":
            record.transcoded = False
            record.remuxed = bool(postprocessors) and (
                source_format is not None
                and source_format.ext != final_path.suffix.lstrip(".")
            )
        else:
            lossless_copy = (
                (settings.format == "opus" and source_family == "opus")
                or (settings.format == "m4a" and source_family in ("aac", "mp4a"))
            )
            record.transcoded = not lossless_copy
            record.remuxed = lossless_copy
        record.lossless_operation = not record.transcoded

        self._embed(record, info, final_path, media_dir, stem, playlist_title,
                    track_total, wrote_thumbnail=want_thumb)
        self._verify(record, final_path, out_family)

        record.status = STATUS_SUCCESS
        return record

    def _resolve_output_path(
        self, result: dict[str, Any] | None, media_dir: Path, stem: str
    ) -> Path | None:
        """Find the finished file, preferring what yt-dlp itself reported."""
        candidates: list[str] = []
        if isinstance(result, dict):
            for download in result.get("requested_downloads") or ():
                if isinstance(download, dict):
                    for key in ("filepath", "_filename", "filename"):
                        if download.get(key):
                            candidates.append(str(download[key]))
            for key in ("filepath", "_filename"):
                if result.get(key):
                    candidates.append(str(result[key]))
        if self._captured_path:
            candidates.insert(0, str(self._captured_path))

        for candidate in candidates:
            path = Path(candidate)
            if path.exists() and path.suffix.lower() not in (".webp", ".jpg", ".jpeg", ".png", ".json"):
                return path

        # Fall back to scanning for our reserved stem.
        media_exts = {".opus", ".m4a", ".mp3", ".flac", ".wav", ".ogg", ".webm", ".mp4", ".aac", ".mka"}
        try:
            matches = [
                media_dir / name
                for name in os.listdir(media_dir)
                if Path(name).stem == stem and Path(name).suffix.lower() in media_exts
            ]
        except OSError:
            matches = []
        return matches[0] if matches else None

    def _embed(
        self,
        record: TrackRecord,
        info: dict[str, Any],
        final_path: Path,
        media_dir: Path,
        stem: str,
        playlist_title: str | None,
        track_total: int | None,
        wrote_thumbnail: bool,
    ) -> None:
        """Write tags and optional cover art, then tidy up thumbnail files."""
        settings = self.settings
        cover: tuple[bytes, str] | None = None
        # Only consider images when *this run* asked yt-dlp for one, so a
        # pre-existing artwork file is never treated as ours to delete.
        thumb_files = [] if not wrote_thumbnail else [
            media_dir / name
            for name in (os.listdir(media_dir) if media_dir.is_dir() else [])
            if Path(name).stem == stem and Path(name).suffix.lower() in (".webp", ".jpg", ".jpeg", ".png")
        ]

        if settings.embed_thumbnail and thumb_files:
            if self.toolchain.ffmpeg:
                cover = convert_cover(
                    thumb_files[0], self.toolchain.ffmpeg, media_dir / f"{stem}.cover.jpg"
                )
                (media_dir / f"{stem}.cover.jpg").unlink(missing_ok=True)
            if cover is None:
                record.warnings.append("Could not prepare cover art from the thumbnail.")
        elif settings.embed_thumbnail and not thumb_files:
            record.warnings.append("No thumbnail was available to embed.")

        if settings.embed_metadata or cover is not None:
            tags = build_tags(
                info,
                playlist_title=playlist_title,
                track_number=record.index,
                track_total=track_total,
            )
            applied, warning = apply_tags(final_path, tags, cover=cover)
            if warning:
                record.warnings.append(warning)
            if applied:
                try:
                    record.output_size_bytes = final_path.stat().st_size
                except OSError:
                    pass

        if wrote_thumbnail and not settings.write_thumbnail:
            for thumb in thumb_files:
                thumb.unlink(missing_ok=True)

    def _verify(self, record: TrackRecord, path: Path, expected_family: str | None) -> None:
        """ffprobe the finished file and record what it actually contains."""
        if not self.settings.verify or not self.toolchain.ffprobe:
            record.verified = None
            return
        result = probe(path, self.toolchain.ffprobe)
        issues = verify_output(
            result,
            expected_codec_family=expected_family,
            expected_duration=record.duration_seconds,
        )
        record.verified = not issues
        record.verification_issues = issues
        if result.ok:
            record.output_codec = result.codec_family or record.output_codec
            record.output_container = (result.container or record.output_container or "").split(",")[0]
            if result.size:
                record.output_size_bytes = result.size
        for issue in issues:
            record.warnings.append(f"verification: {issue}")

    # ------------------------------------------------------------------
    # Run
    # ------------------------------------------------------------------
    def run(
        self,
        target: Target,
        *,
        start: int | None = None,
        end: int | None = None,
        retry_failed: bool = False,
        on_track: Callable[[TrackRecord], None] | None = None,
    ) -> tuple[Summary, RunReport]:
        """Download every selected entry, continuing past individual failures."""
        settings = self.settings
        began = time.monotonic()
        media_dir, meta_dir, log_dir = self.plan_directories(target)
        media_dir.mkdir(parents=True, exist_ok=True)
        meta_dir.mkdir(parents=True, exist_ok=True)
        log_dir.mkdir(parents=True, exist_ok=True)
        archive = meta_dir / ARCHIVE_NAME

        selected = self._select_entries(target, start, end, retry_failed, meta_dir)
        width = index_width(target.total)

        if target.is_playlist:
            self._write_playlist_info(target, meta_dir, media_dir)

        self._reported_files = load_reported_files(meta_dir)
        done_ids = read_archive_ids(archive)
        if settings.reconcile and done_ids:
            done_ids = self._reconcile_archive(archive, done_ids, meta_dir)

        report = RunReport(
            playlist=target.playlist_title,
            source_url=target.url,
            output_dir=meta_dir,
            mode=settings.format,
            media_dir=media_dir,
            total_entries=target.total,
        )

        self._warn_low_disk(media_dir)
        reserved: set[str] = set()
        total_selected = len(selected)

        for position, entry in enumerate(selected, start=1):
            label = f"[{position}/{total_selected}]"
            record = self._process_entry(
                entry,
                label=label,
                media_dir=media_dir,
                archive=archive,
                width=width,
                target=target,
                done_ids=done_ids,
                reserved=reserved,
            )
            report.add(record)
            if on_track:
                on_track(record)
            # Persist after every track so an interrupt never loses history.
            try:
                report.write()
            except OSError as exc:
                self.log.warning("Could not update the report: %s", exc)

        report.write()
        failures_path = report.write_failures()
        if failures_path:
            self.log.warning(
                "%d track(s) failed. Details: %s", 
                sum(1 for r in report.records if r.status in (STATUS_FAILED, STATUS_UNAVAILABLE)),
                failures_path,
            )

        summary = Summary.from_records(
            report.records,
            playlist=target.playlist_title,
            total_entries=total_selected,
            elapsed=time.monotonic() - began,
            output_dir=media_dir,
        )
        return summary, report

    def _process_entry(
        self,
        entry: Entry,
        *,
        label: str,
        media_dir: Path,
        archive: Path,
        width: int,
        target: Target,
        done_ids: set[str],
        reserved: set[str],
    ) -> TrackRecord:
        """Handle one entry end to end. Never raises for a single-track problem."""
        title_hint = entry.title or entry.video_id or entry.url or "(unknown)"

        if not entry.available:
            self.log.warning("%s %s - skipping: %s", label, title_hint, entry.reason or "unavailable")
            return TrackRecord(
                index=entry.position, video_id=entry.video_id, title=entry.title,
                source_url=entry.url or None, status=STATUS_UNAVAILABLE,
                error=entry.reason or "listed as unavailable in the playlist",
                error_kind="unavailable",
            )

        if entry.video_id and entry.video_id in done_ids:  # cheap pre-extraction skip
            if self._archived_file_present(entry.video_id, entry, media_dir, width, target):
                self.log.info("%s %s - already downloaded", label, title_hint)
                return TrackRecord(
                    index=entry.position, video_id=entry.video_id, title=entry.title,
                    source_url=entry.url, status=STATUS_ALREADY,
                )
            self.log.warning(
                "%s %s - archived but no file found on disk; downloading again",
                label, title_hint,
            )
            # yt-dlp consults the archive itself and would silently skip the
            # download, so retract the id before asking for it again.
            self._forget_archived(entry.video_id, archive, done_ids)

        try:
            info = self.extract_video(entry.url)
        except (DownloadError, ExtractorError) as exc:
            return self._failure_record(entry, exc, label, title_hint)
        except Exception as exc:  # pragma: no cover - unexpected extractor bug
            return self._failure_record(entry, exc, label, title_hint)

        # The flat playlist entry and the full extraction can disagree on the
        # id; the extracted one is authoritative for archive purposes.
        resolved_id = info.get("id") or entry.video_id
        if resolved_id and resolved_id in done_ids:
            if self._archived_file_present(resolved_id, entry, media_dir, width, target):
                self.log.info("%s %s - already downloaded", label, title_hint)
                return TrackRecord(
                    index=entry.position, video_id=resolved_id, title=entry.title,
                    source_url=entry.url, status=STATUS_ALREADY,
                )
            self.log.warning(
                "%s %s - archived but no file found on disk; downloading again",
                label, title_hint,
            )
            self._forget_archived(resolved_id, archive, done_ids)

        formats = parse_formats(info.get("formats") or [])
        source_format, _ranked = select_best_audio(formats)
        title = normalize_text(info.get("title") or entry.title or "")
        artist = info.get("artist") or info.get("creator") or None
        track_title = info.get("track") or title

        stem = build_track_stem(
            entry.position if target.is_playlist else None,
            track_title,
            artist,
            width=width,
            ascii_only=self.settings.ascii_filenames,
        )
        stem = unique_stem(media_dir, stem, reserved)
        reserved.add(stem)

        self.log.info("%s %s", label, title or title_hint)
        if source_format is not None:
            self.log.info(
                "      format %s  %s  %s  %s  %sch%s",
                source_format.format_id,
                source_format.ext,
                source_format.acodec,
                f"{source_format.best_bitrate:.0f}k" if source_format.best_bitrate else "?k",
                source_format.channels or "?",
                "  [DRC]" if source_format.is_drc else "",
            )
        else:
            self.log.warning("      no audio-only stream found; falling back to yt-dlp defaults")

        try:
            record = self.download_entry(
                entry,
                media_dir=media_dir,
                archive=archive,
                stem=stem,
                playlist_title=target.playlist_title if target.is_playlist else None,
                track_total=target.total if target.is_playlist else None,
                info=info,
                source_format=source_format,
            )
        except AlreadyDownloaded:
            reserved.discard(stem)
            self.log.info("%s %s - already downloaded", label, title_hint)
            return TrackRecord(
                index=entry.position, video_id=resolved_id, title=entry.title,
                source_url=entry.url, status=STATUS_ALREADY,
            )
        except (DownloadError, ExtractorError, RuntimeError, OSError) as exc:
            reserved.discard(stem)
            return self._failure_record(entry, exc, label, title_hint)
        except Exception as exc:  # pragma: no cover - defensive
            reserved.discard(stem)
            self.log.debug("Unexpected error on %s", title_hint, exc_info=True)
            return self._failure_record(entry, exc, label, title_hint)

        for warning in record.warnings:
            self.log.warning("      %s", warning)
        if record.video_id:
            done_ids.add(record.video_id)
            # Keep the id -> path map current so a video listed twice in the
            # same playlist is recognised without re-reading the report.
            if record.output_file:
                self._reported_files[record.video_id] = record.output_file
        self.log.info(
            "      saved %s (%s)",
            Path(record.output_file).name if record.output_file else "?",
            human_bytes(record.output_size_bytes),
        )
        return record

    #: Extensions a finished track can have, used for the fallback file scan.
    MEDIA_EXTS = (".opus", ".m4a", ".mp3", ".flac", ".wav", ".ogg", ".webm", ".mka")

    def _forget_archived(
        self, video_id: str | None, archive: Path, done_ids: set[str]
    ) -> None:
        """Retract an archive entry so the track can genuinely be fetched again."""
        if not video_id:
            return
        drop_archive_ids(archive, {video_id})
        done_ids.discard(video_id)

    def _archived_file_present(
        self,
        video_id: str,
        entry: Entry,
        media_dir: Path,
        width: int,
        target: Target,
    ) -> bool:
        """Is there really a file behind this archive entry?

        The durable answer is the id -> path mapping in the report. When that is
        missing (an older or damaged report) fall back to the playlist index
        prefix rather than trusting the archive blindly - the archive alone
        cannot tell us whether the audio still exists.
        """
        recorded = self._reported_files.get(video_id)
        if recorded:
            return Path(recorded).exists()

        if not target.is_playlist:
            return True  # No index to match on; trust the archive.

        prefix = f"{entry.position:0{max(1, width)}d} - "
        try:
            names = os.listdir(media_dir)
        except OSError:
            return True
        return any(
            name.startswith(prefix) and Path(name).suffix.lower() in self.MEDIA_EXTS
            for name in names
        )

    def _failure_record(
        self, entry: Entry, exc: BaseException, label: str, title_hint: str
    ) -> TrackRecord:
        message = str(exc).strip() or type(exc).__name__
        kind, permanent, hint = classify_error(message)
        status = STATUS_UNAVAILABLE if permanent else STATUS_FAILED
        self.log.error("%s %s - %s: %s", label, title_hint, kind, message.splitlines()[0])
        if hint:
            self.log.info("      hint: %s", hint)
        return TrackRecord(
            index=entry.position,
            video_id=entry.video_id,
            title=entry.title,
            source_url=entry.url,
            status=status,
            error=message,
            error_kind=kind,
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _select_entries(
        self,
        target: Target,
        start: int | None,
        end: int | None,
        retry_failed: bool,
        meta_dir: Path,
    ) -> list[Entry]:
        entries = target.entries
        if self.settings.min_duration:
            limit = self.settings.min_duration
            # Artist "uploads" playlists are full of Shorts and promo clips.
            # Entries whose duration is unknown are kept: never drop on a guess.
            keep, dropped = [], 0
            for e in entries:
                if e.duration is not None and e.duration < limit:
                    dropped += 1
                else:
                    keep.append(e)
            if dropped:
                self.log.info(
                    "Skipping %d entr%s shorter than %ds (Shorts/clips).",
                    dropped, "y" if dropped == 1 else "ies", limit,
                )
            entries = keep
        if start is not None or end is not None:
            lower = max(1, start or 1)
            upper = end if end is not None else len(entries)
            entries = [e for e in entries if lower <= e.position <= upper]
        if retry_failed:
            wanted = set(load_failed_ids(meta_dir))
            if not wanted:
                self.log.warning(
                    "--retry-failed: no retryable failures recorded in %s", meta_dir
                )
                return []
            entries = [e for e in entries if e.video_id in wanted]
            self.log.info("--retry-failed: retrying %d track(s)", len(entries))
        return entries

    def _reconcile_archive(
        self, archive: Path, done_ids: set[str], meta_dir: Path
    ) -> set[str]:
        """Drop archive ids whose recorded output file has since disappeared."""
        reported = load_reported_files(meta_dir)
        missing = {
            video_id
            for video_id, path in reported.items()
            if video_id in done_ids and not Path(path).exists()
        }
        if missing:
            self.log.warning(
                "%d archived track(s) are missing from disk and will be downloaded again.",
                len(missing),
            )
            drop_archive_ids(archive, missing)
            return done_ids - missing
        return done_ids

    def _warn_low_disk(self, media_dir: Path) -> None:
        free = free_disk_bytes(media_dir)
        if free is not None and free < 1024**3:
            self.log.warning(
                "Only %s free on this volume - large playlists may run out of space.",
                human_bytes(free),
            )

    def _write_playlist_info(self, target: Target, meta_dir: Path, media_dir: Path) -> None:
        payload = {
            "playlist_title": target.playlist_title,
            "playlist_id": target.playlist_id,
            "uploader": target.uploader,
            "source_url": target.url,
            "entry_count": target.total,
            "output_directory": str(media_dir),
            "entries": [
                {
                    "index": e.position,
                    "video_id": e.video_id,
                    "title": e.title,
                    "url": e.url or None,
                    "duration_seconds": e.duration,
                    "available": e.available,
                    "note": e.reason,
                }
                for e in target.entries
            ],
        }
        try:
            write_json_atomic(meta_dir / PLAYLIST_INFO_NAME, payload)
        except OSError as exc:
            self.log.warning("Could not write %s: %s", PLAYLIST_INFO_NAME, exc)

    @staticmethod
    def cleanup_broken_temp(media_dir: Path) -> int:
        """Remove only *empty* temp files. Never touches resumable data."""
        removed = 0
        if not media_dir.is_dir():
            return 0
        try:
            names = os.listdir(media_dir)
        except OSError:
            return 0
        for name in names:
            path = media_dir / name
            if path.suffix not in (".part", ".ytdl", ".temp"):
                continue
            try:
                if path.is_file() and path.stat().st_size == 0:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed
