"""Tag mapping and embedding.

Tags are written with mutagen directly onto the finished file, which touches
only the container's metadata blocks and never re-encodes the audio stream.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .utils import coerce_int, normalize_text

#: Containers mutagen can tag for us.
TAGGABLE_SUFFIXES = {".opus", ".ogg", ".m4a", ".mp4", ".mp3", ".flac", ".wav"}
#: Containers that can carry embedded cover art.
COVER_SUFFIXES = {".opus", ".ogg", ".m4a", ".mp4", ".mp3", ".flac"}


@dataclass(slots=True)
class TrackTags:
    """Canonical tag set, independent of container format."""

    title: str | None = None
    artist: str | None = None
    album: str | None = None
    album_artist: str | None = None
    track_number: int | None = None
    track_total: int | None = None
    date: str | None = None
    genre: str | None = None
    comment: str | None = None
    extra: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        data = {
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "album_artist": self.album_artist,
            "track_number": self.track_number,
            "track_total": self.track_total,
            "date": self.date,
            "genre": self.genre,
            "comment": self.comment,
        }
        data.update(self.extra)
        return {k: v for k, v in data.items() if v not in (None, "")}


def _first_text(info: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = info.get(key)
        if isinstance(value, str) and value.strip():
            return normalize_text(value)
        if isinstance(value, (list, tuple)) and value:
            first = value[0]
            if isinstance(first, str) and first.strip():
                return normalize_text(first)
    return None


def _release_date(info: dict[str, Any]) -> str | None:
    """Prefer an explicit release year, fall back to the upload date."""
    year = coerce_int(info.get("release_year"))
    if year and 1900 <= year <= 2200:
        return str(year)
    for key in ("release_date", "upload_date"):
        value = info.get(key)
        if isinstance(value, str) and len(value) == 8 and value.isdigit():
            return f"{value[0:4]}-{value[4:6]}-{value[6:8]}"
    return None


def build_tags(
    info: dict[str, Any],
    *,
    playlist_title: str | None = None,
    track_number: int | None = None,
    track_total: int | None = None,
) -> TrackTags:
    """Map yt-dlp fields to canonical tags.

    YouTube Music entries carry reliable ``track``/``artist``/``album`` fields;
    plain uploads only have ``title``/``uploader``, so those are the fallbacks.
    """
    title = _first_text(info, "track", "title") or "Unknown Title"
    artist = _first_text(info, "artist", "creator", "uploader", "channel")
    album = _first_text(info, "album") or (
        normalize_text(playlist_title) if playlist_title else None
    )
    album_artist = _first_text(info, "album_artist") or artist

    video_id = info.get("id")
    url = info.get("webpage_url") or (
        f"https://www.youtube.com/watch?v={video_id}" if video_id else None
    )

    extra: dict[str, str] = {}
    if video_id:
        extra["youtube_id"] = str(video_id)
    if url:
        extra["url"] = str(url)
    uploader = _first_text(info, "uploader", "channel")
    if uploader:
        extra["uploader"] = uploader

    return TrackTags(
        title=title,
        artist=artist,
        album=album,
        album_artist=album_artist,
        track_number=track_number,
        track_total=track_total,
        date=_release_date(info),
        genre=_first_text(info, "genre"),
        comment=url,
        extra=extra,
    )


def convert_cover(source: Path, ffmpeg: Path, dest: Path) -> tuple[bytes, str] | None:
    """Return ``(jpeg_bytes, mime)`` for an arbitrary thumbnail file.

    WebP thumbnails (YouTube's default) are converted; JPEG/PNG pass through.
    """
    if not source.is_file() or source.stat().st_size == 0:
        return None

    suffix = source.suffix.lower()
    if suffix in (".jpg", ".jpeg"):
        return source.read_bytes(), "image/jpeg"
    if suffix == ".png":
        return source.read_bytes(), "image/png"

    cmd = [
        str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(source),
        "-frames:v", "1",
        "-f", "mjpeg", "-q:v", "2",
        str(dest),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not dest.is_file() or dest.stat().st_size == 0:
        return None
    return dest.read_bytes(), "image/jpeg"


def _apply_vorbis(audio, tags: TrackTags, cover: tuple[bytes, str] | None) -> None:
    """Vorbis comments, used by Ogg Opus / Ogg Vorbis / FLAC."""
    mapping = {
        "title": tags.title,
        "artist": tags.artist,
        "album": tags.album,
        "albumartist": tags.album_artist,
        "date": tags.date,
        "genre": tags.genre,
        "comment": tags.comment,
        "tracknumber": str(tags.track_number) if tags.track_number else None,
        "tracktotal": str(tags.track_total) if tags.track_total else None,
    }
    for key, value in mapping.items():
        if value:
            audio[key] = [str(value)]
    for key, value in tags.extra.items():
        audio[key] = [str(value)]

    if cover is None:
        return

    import base64

    from mutagen.flac import Picture

    picture = Picture()
    picture.data = cover[0]
    picture.type = 3  # front cover
    picture.mime = cover[1]
    encoded = base64.b64encode(picture.write()).decode("ascii")
    audio["metadata_block_picture"] = [encoded]


def apply_tags(
    path: Path,
    tags: TrackTags,
    *,
    cover: tuple[bytes, str] | None = None,
) -> tuple[bool, str | None]:
    """Write tags (and optional cover art) onto ``path``.

    Returns ``(applied, warning)``.  Unsupported containers are skipped with a
    warning rather than treated as a failure - the audio itself is intact.
    """
    suffix = path.suffix.lower()
    if suffix not in TAGGABLE_SUFFIXES:
        return False, (
            f"{suffix or 'this container'} cannot carry standard tags; "
            "audio was left untouched (try --format opus or --container auto)"
        )

    try:
        if suffix in (".opus", ".ogg"):
            from mutagen.oggopus import OggOpus
            from mutagen.oggvorbis import OggVorbis

            audio = OggOpus(path) if suffix == ".opus" else OggVorbis(path)
            _apply_vorbis(audio, tags, cover)
            audio.save()

        elif suffix == ".flac":
            from mutagen.flac import FLAC, Picture

            audio = FLAC(path)
            _apply_vorbis(audio, tags, None)
            if cover is not None:
                picture = Picture()
                picture.data, picture.mime, picture.type = cover[0], cover[1], 3
                audio.clear_pictures()
                audio.add_picture(picture)
            audio.save()

        elif suffix in (".m4a", ".mp4"):
            from mutagen.mp4 import MP4, MP4Cover

            audio = MP4(path)
            mapping = {
                "\xa9nam": tags.title,
                "\xa9ART": tags.artist,
                "\xa9alb": tags.album,
                "aART": tags.album_artist,
                "\xa9day": tags.date,
                "\xa9gen": tags.genre,
                "\xa9cmt": tags.comment,
            }
            for key, value in mapping.items():
                if value:
                    audio[key] = [str(value)]
            if tags.track_number:
                audio["trkn"] = [(int(tags.track_number), int(tags.track_total or 0))]
            for key, value in tags.extra.items():
                audio[f"----:com.apple.iTunes:{key}"] = [str(value).encode("utf-8")]
            if cover is not None:
                fmt = MP4Cover.FORMAT_PNG if cover[1] == "image/png" else MP4Cover.FORMAT_JPEG
                audio["covr"] = [MP4Cover(cover[0], imageformat=fmt)]
            audio.save()

        elif suffix in (".mp3", ".wav"):
            from mutagen.id3 import (
                APIC, COMM, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TRCK, TXXX,
            )

            if suffix == ".mp3":
                from mutagen.mp3 import MP3

                container = MP3(path)
                if container.tags is None:
                    container.add_tags()
                id3 = container.tags
            else:
                from mutagen.wave import WAVE

                container = WAVE(path)
                if container.tags is None:
                    container.add_tags()
                id3 = container.tags

            if tags.title:
                id3.add(TIT2(encoding=3, text=[tags.title]))
            if tags.artist:
                id3.add(TPE1(encoding=3, text=[tags.artist]))
            if tags.album:
                id3.add(TALB(encoding=3, text=[tags.album]))
            if tags.album_artist:
                id3.add(TPE2(encoding=3, text=[tags.album_artist]))
            if tags.genre:
                id3.add(TCON(encoding=3, text=[tags.genre]))
            if tags.date:
                id3.add(TDRC(encoding=3, text=[tags.date]))
            if tags.comment:
                id3.add(COMM(encoding=3, lang="eng", desc="", text=[tags.comment]))
            if tags.track_number:
                total = f"/{tags.track_total}" if tags.track_total else ""
                id3.add(TRCK(encoding=3, text=[f"{tags.track_number}{total}"]))
            for key, value in tags.extra.items():
                id3.add(TXXX(encoding=3, desc=key, text=[str(value)]))
            if cover is not None and suffix == ".mp3":
                id3.delall("APIC")
                id3.add(APIC(encoding=3, mime=cover[1], type=3, desc="Cover", data=cover[0]))
            container.save()

        else:  # pragma: no cover - guarded by TAGGABLE_SUFFIXES
            return False, f"unsupported container {suffix}"

    except Exception as exc:
        return False, f"tagging failed ({type(exc).__name__}: {exc})"

    if cover is not None and suffix not in COVER_SUFFIXES:
        return True, f"{suffix} cannot embed cover art; tags were still written"
    return True, None
