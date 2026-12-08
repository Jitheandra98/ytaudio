"""Structured run records: download-report.json and failed-downloads.json."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

REPORT_NAME = "download-report.json"
FAILED_NAME = "failed-downloads.json"
PLAYLIST_INFO_NAME = "playlist-info.json"
ARCHIVE_NAME = "downloaded.txt"

STATUS_SUCCESS = "success"
STATUS_ALREADY = "already_downloaded"
STATUS_FAILED = "failed"
STATUS_UNAVAILABLE = "unavailable"
STATUS_SKIPPED = "skipped"

#: Error classes that mean "this video will never work", not "retry me".
PERMANENT_STATUSES = {STATUS_UNAVAILABLE}


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_json_atomic(path: Path, payload: Any) -> None:
    """Write JSON via a temp file + rename so an interrupt cannot truncate it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=str(path.parent), delete=False, suffix=".tmp"
    )
    try:
        with handle as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(handle.name, path)
    except BaseException:
        Path(handle.name).unlink(missing_ok=True)
        raise


def read_json(path: Path) -> Any | None:
    """Read JSON, returning ``None`` for a missing or corrupt file."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


@dataclass(slots=True)
class TrackRecord:
    """One playlist entry's outcome."""

    index: int | None
    video_id: str | None
    title: str | None
    source_url: str | None
    status: str
    selected_format_id: str | None = None
    source_codec: str | None = None
    source_bitrate_kbps: float | None = None
    source_sample_rate: int | None = None
    source_channels: int | None = None
    source_container: str | None = None
    output_codec: str | None = None
    output_container: str | None = None
    output_file: str | None = None
    output_size_bytes: int | None = None
    duration_seconds: float | None = None
    transcoded: bool = False
    remuxed: bool = False
    lossless_operation: bool = True
    verified: bool | None = None
    verification_issues: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    error_kind: str | None = None
    completed_at: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class RunReport:
    """Accumulates track records and persists them next to the audio."""

    playlist: str | None
    source_url: str
    output_dir: Path
    mode: str
    media_dir: Path | None = None
    started_at: str = field(default_factory=utcnow)
    records: list[TrackRecord] = field(default_factory=list)
    total_entries: int | None = None

    def add(self, record: TrackRecord) -> None:
        if record.completed_at is None:
            record.completed_at = utcnow()
        self.records.append(record)

    # -- persistence ----------------------------------------------------
    def _merged_tracks(self) -> list[dict[str, Any]]:
        """Merge this run over any previous report, keyed by video id.

        Resuming a playlist must not discard the history of earlier runs.
        """
        previous = read_json(self.output_dir / REPORT_NAME) or {}
        merged: dict[str, dict[str, Any]] = {}
        order: list[str] = []

        def key_of(item: dict[str, Any]) -> str:
            return str(item.get("video_id") or f"?idx{item.get('index')}")

        for item in previous.get("tracks", []) if isinstance(previous, dict) else []:
            if isinstance(item, dict):
                key = key_of(item)
                merged[key] = item
                order.append(key)

        for record in self.records:
            item = record.as_dict()
            key = key_of(item)
            if key not in merged:
                order.append(key)
                merged[key] = item
                continue
            # Merge field-wise. A resume run records only 'already_downloaded'
            # with empty details; overwriting wholesale would erase the
            # output_file that resume-reconciliation depends on.
            previous = merged[key]
            combined = dict(previous)
            for field_name, value in item.items():
                if value in (None, [], "") and previous.get(field_name) not in (None, [], ""):
                    continue
                combined[field_name] = value
            merged[key] = combined

        tracks = [merged[k] for k in order]
        tracks.sort(key=lambda t: (t.get("index") is None, t.get("index") or 0))
        return tracks

    def write(self) -> Path:
        tracks = self._merged_tracks()
        payload = {
            "playlist": self.playlist,
            "source_url": self.source_url,
            "output_directory": str(self.media_dir or self.output_dir),
            "bookkeeping_directory": str(self.output_dir),
            "mode": self.mode,
            "total_entries": self.total_entries,
            "last_run_started_at": self.started_at,
            "last_run_finished_at": utcnow(),
            "tracks": tracks,
        }
        path = self.output_dir / REPORT_NAME
        write_json_atomic(path, payload)
        return path

    def write_failures(self) -> Path | None:
        """Persist retryable failures; remove the file when nothing failed."""
        path = self.output_dir / FAILED_NAME
        failures = [
            {
                "index": r.index,
                "video_id": r.video_id,
                "title": r.title,
                "url": r.source_url,
                "status": r.status,
                "error_kind": r.error_kind,
                "error": r.error,
                "failed_at": r.completed_at,
            }
            for r in self.records
            if r.status in (STATUS_FAILED, STATUS_UNAVAILABLE)
        ]
        if not failures:
            path.unlink(missing_ok=True)
            return None
        write_json_atomic(
            path,
            {
                "playlist": self.playlist,
                "source_url": self.source_url,
                "generated_at": utcnow(),
                "count": len(failures),
                "retry_command": f'ytaudio "{self.source_url}" --retry-failed',
                "failures": failures,
            },
        )
        return path


def load_failed_ids(output_dir: Path) -> list[str]:
    """Video ids recorded in failed-downloads.json, excluding permanent ones."""
    data = read_json(output_dir / FAILED_NAME)
    if not isinstance(data, dict):
        return []
    ids: list[str] = []
    for item in data.get("failures", []):
        if not isinstance(item, dict):
            continue
        if item.get("status") in PERMANENT_STATUSES:
            continue
        video_id = item.get("video_id")
        if isinstance(video_id, str) and video_id:
            ids.append(video_id)
    return ids


def load_reported_files(output_dir: Path) -> dict[str, str]:
    """Map video id -> previously written file path, from the stored report."""
    data = read_json(output_dir / REPORT_NAME)
    if not isinstance(data, dict):
        return {}
    mapping: dict[str, str] = {}
    for item in data.get("tracks", []):
        if not isinstance(item, dict):
            continue
        video_id, output_file = item.get("video_id"), item.get("output_file")
        # STATUS_ALREADY entries describe a file written by an earlier run, so
        # they count too - otherwise a deleted track stops being detectable
        # after the first resume.
        if item.get("status") in (STATUS_SUCCESS, STATUS_ALREADY) and video_id and output_file:
            mapping[str(video_id)] = str(output_file)
    return mapping


@dataclass(slots=True)
class Summary:
    """Counts rendered at the end of a run."""

    playlist: str | None
    total_entries: int
    downloaded: int
    already: int
    unavailable: int
    failed: int
    skipped: int
    total_bytes: int
    elapsed: float
    output_dir: Path

    @classmethod
    def from_records(
        cls,
        records: Iterable[TrackRecord],
        *,
        playlist: str | None,
        total_entries: int,
        elapsed: float,
        output_dir: Path,
    ) -> "Summary":
        records = list(records)
        counts = {status: 0 for status in
                  (STATUS_SUCCESS, STATUS_ALREADY, STATUS_UNAVAILABLE,
                   STATUS_FAILED, STATUS_SKIPPED)}
        total_bytes = 0
        for record in records:
            counts[record.status] = counts.get(record.status, 0) + 1
            if record.status == STATUS_SUCCESS and record.output_size_bytes:
                total_bytes += record.output_size_bytes
        return cls(
            playlist=playlist,
            total_entries=total_entries,
            downloaded=counts[STATUS_SUCCESS],
            already=counts[STATUS_ALREADY],
            unavailable=counts[STATUS_UNAVAILABLE],
            failed=counts[STATUS_FAILED],
            skipped=counts[STATUS_SKIPPED],
            total_bytes=total_bytes,
            elapsed=elapsed,
            output_dir=output_dir,
        )

    def render(self) -> str:
        from .utils import human_bytes, human_duration

        rows = [
            ("Playlist", self.playlist or "(single video)"),
            ("Total entries", str(self.total_entries)),
            ("Downloaded", str(self.downloaded)),
            ("Already downloaded", str(self.already)),
            ("Unavailable", str(self.unavailable)),
            ("Failed", str(self.failed)),
            ("Skipped", str(self.skipped)),
            ("Total data", human_bytes(self.total_bytes)),
            ("Elapsed", human_duration(self.elapsed)),
            ("Output directory", str(self.output_dir)),
        ]
        width = max(len(label) for label, _ in rows)
        body = "\n".join(f"  {label:<{width}} : {value}" for label, value in rows)
        return f"\nSummary\n{'-' * 7}\n{body}"
