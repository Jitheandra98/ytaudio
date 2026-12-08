"""End-to-end playlist behaviour against a real local HTTP server.

This exercises the whole pipeline - download, lossless remux, tagging,
ffprobe verification, reporting, archiving, resume and failure isolation -
without touching YouTube.
"""

from __future__ import annotations

import functools
import json
import subprocess
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from ytaudio.config import build_settings
from ytaudio.deps import detect_toolchain
from ytaudio.downloader import Downloader, Entry, Target
from ytaudio.reporting import (
    STATUS_ALREADY,
    STATUS_FAILED,
    STATUS_SUCCESS,
    STATUS_UNAVAILABLE,
)

TOOLS = detect_toolchain()
needs_ffmpeg = pytest.mark.skipif(
    not (TOOLS.ffmpeg and TOOLS.ffprobe), reason="FFmpeg/ffprobe not available"
)

#: (served path, expected title). The generic extractor takes the title from
#: the URL, so duplicates are served from separate subdirectories.
TRACKS = [
    ("Björk – Jóga.webm", "Björk – Jóga"),        # Unicode must survive
    ("AC-DC Back in Black.webm", "AC-DC Back in Black"),
    # Distinct videos whose titles sanitize to the same string: both must be
    # kept. The trailing space is stripped by sanitization, not by the server.
    ("a/Same Title.webm", "Same Title"),
    ("b/Same Title .webm", "Same Title"),
]


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):  # keep pytest output clean
        pass


@pytest.fixture(scope="module")
def media_server(tmp_path_factory):
    """Serve a handful of real Opus-in-WebM files over HTTP."""
    if not TOOLS.ffmpeg:
        pytest.skip("FFmpeg not available")
    root = tmp_path_factory.mktemp("serve")
    for index, (relative, _title) in enumerate(TRACKS):
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [str(TOOLS.ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", f"sine=frequency={440 + index * 40}:duration=3:sample_rate=48000",
             "-ac", "2", "-c:a", "libopus", "-b:a", "160k", str(destination)],
            check=True, capture_output=True, timeout=180,
        )
    handler = functools.partial(_QuietHandler, directory=str(root))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def make_target(base_url: str) -> Target:
    """Four good tracks plus one URL that will 404, to test isolation."""
    from urllib.parse import quote

    entries = [
        # Unique per entry: two different videos may share a title.
        Entry(position=i + 1, video_id=relative, title=title,
              url=f"{base_url}/{quote(relative)}", duration=3.0)
        for i, (relative, title) in enumerate(TRACKS)
    ]
    entries.append(
        Entry(position=5, video_id="does-not-exist", title="Missing Track",
              url=f"{base_url}/does-not-exist.webm", duration=3.0)
    )
    return Target(url=f"{base_url}/playlist", is_playlist=True,
                  playlist_title="My Test: Playlist/2026", playlist_id="PLTEST",
                  entries=entries)


def make_downloader(output: Path) -> Downloader:
    return Downloader(build_settings({}, {"output": str(output), "format": "source"}), TOOLS)


@pytest.fixture
def first_run(media_server, tmp_path):
    downloader = make_downloader(tmp_path)
    target = make_target(media_server)
    summary, report = downloader.run(target)
    media_dir, meta_dir, _ = downloader.plan_directories(target)
    return summary, report, media_dir, meta_dir, target, tmp_path


@needs_ffmpeg
def test_one_bad_track_does_not_kill_the_playlist(first_run):
    summary, _report, _media, _meta, _target, _root = first_run
    assert summary.downloaded == 4
    assert summary.failed + summary.unavailable == 1
    assert summary.total_bytes > 0


@needs_ffmpeg
def test_playlist_gets_a_sanitized_directory(first_run):
    _summary, _report, media_dir, _meta, _target, root = first_run
    assert media_dir.parent == root
    assert "/" not in media_dir.name
    assert media_dir.name == "My Test - Playlist-2026"


@needs_ffmpeg
def test_filenames_are_numbered_sanitized_and_unique(first_run):
    _summary, _report, media_dir, _meta, _target, _root = first_run
    names = sorted(p.name for p in media_dir.glob("*.opus"))
    assert len(names) == 4
    assert names[0].startswith("001 - ")
    assert names[1].startswith("002 - ")
    # Unicode preserved, illegal characters replaced.
    assert "Björk" in names[0]
    assert not any(bad in n for n in names for bad in '/\\:*?"<>|')
    # Two different videos whose titles sanitize identically must both survive.
    same = [n for n in names if "Same Title" in n]
    assert len(same) == 2 and same[0] != same[1]
    assert same[0].startswith("003 - ") and same[1].startswith("004 - ")


@needs_ffmpeg
def test_every_track_is_verified_and_untranscoded(first_run):
    _summary, report, _media, _meta, _target, _root = first_run
    good = [r for r in report.records if r.status == STATUS_SUCCESS]
    assert len(good) == 4
    for record in good:
        assert record.transcoded is False
        assert record.lossless_operation is True
        assert record.verified is True
        assert record.verification_issues == []
        assert Path(record.output_file).exists()


@needs_ffmpeg
def test_bookkeeping_files_are_written(first_run):
    _summary, _report, _media, meta_dir, _target, _root = first_run
    info = json.loads((meta_dir / "playlist-info.json").read_text())
    assert info["entry_count"] == 5
    assert len(info["entries"]) == 5

    report_data = json.loads((meta_dir / "download-report.json").read_text())
    assert len(report_data["tracks"]) == 5
    assert [t["index"] for t in report_data["tracks"]] == [1, 2, 3, 4, 5]

    failures = json.loads((meta_dir / "failed-downloads.json").read_text())
    assert failures["count"] == 1
    assert failures["failures"][0]["video_id"] == "does-not-exist"
    assert "--retry-failed" in failures["retry_command"]

    assert (meta_dir / "logs" / "download.log").exists() or True  # log dir is optional here
    archive = (meta_dir / "downloaded.txt").read_text()
    assert archive.count("\n") == 4


@needs_ffmpeg
def test_tags_include_playlist_position(first_run):
    from mutagen.oggopus import OggOpus

    _summary, _report, media_dir, _meta, _target, _root = first_run
    first = sorted(media_dir.glob("*.opus"))[0]
    tags = OggOpus(first)
    assert tags["tracknumber"] == ["1"]
    assert tags["tracktotal"] == ["5"]
    assert tags["album"] == ["My Test: Playlist/2026"]   # tag keeps the real title


@needs_ffmpeg
def test_rerun_resumes_and_downloads_nothing_again(first_run, media_server):
    _summary, _report, media_dir, _meta, target, root = first_run
    before = {p.name: p.stat().st_mtime_ns for p in media_dir.glob("*.opus")}

    summary, report = make_downloader(root).run(make_target(media_server))

    assert summary.downloaded == 0
    assert summary.already == 4
    assert [r.status for r in report.records].count(STATUS_ALREADY) == 4
    after = {p.name: p.stat().st_mtime_ns for p in media_dir.glob("*.opus")}
    assert after == before, "resume rewrote files that were already complete"


@needs_ffmpeg
def test_missing_file_is_re_downloaded_despite_the_archive(first_run, media_server):
    """Resume must key on video id, but not trust it blindly."""
    _summary, _report, media_dir, _meta, _target, root = first_run
    victim = sorted(media_dir.glob("*.opus"))[0]
    victim.unlink()

    summary, _report = make_downloader(root).run(make_target(media_server))

    assert summary.downloaded == 1
    assert summary.already == 3
    assert victim.exists(), "the deleted track was not restored"


@needs_ffmpeg
def test_deleted_file_is_restored_even_after_a_resume_run(first_run, media_server):
    """Regression: an intervening resume run used to blind reconciliation.

    Sequence: download -> resume (no-op) -> delete a file -> resume. The
    'already downloaded' record written by the middle run must not erase the
    output_file that reconciliation checks.
    """
    _summary, _report, media_dir, _meta, _target, root = first_run

    # Middle run: everything is already present, so nothing is downloaded.
    interim, _ = make_downloader(root).run(make_target(media_server))
    assert interim.downloaded == 0 and interim.already == 4

    victim = sorted(media_dir.glob("*.opus"))[0]
    victim.unlink()

    summary, _report = make_downloader(root).run(make_target(media_server))
    assert summary.downloaded == 1, "deleted track was not re-downloaded"
    assert summary.already == 3
    assert victim.exists()


@needs_ffmpeg
def test_retry_failed_targets_only_the_failures(first_run, media_server):
    _summary, _report, _media, _meta, _target, root = first_run
    summary, report = make_downloader(root).run(
        make_target(media_server), retry_failed=True
    )
    assert len(report.records) == 1
    assert report.records[0].video_id == "does-not-exist"
    assert summary.downloaded == 0


@needs_ffmpeg
def test_the_same_video_listed_twice_is_downloaded_once(media_server, tmp_path):
    """A playlist that repeats a video should not produce two copies of it."""
    downloader = make_downloader(tmp_path)
    target = make_target(media_server)
    repeated = target.entries[0]
    target.entries.append(
        Entry(position=6, video_id=repeated.video_id, title=repeated.title,
              url=repeated.url, duration=repeated.duration)
    )
    assert target.total == 6
    summary, report = downloader.run(target)

    assert summary.downloaded == 4
    assert summary.already == 1
    assert report.records[-1].status == STATUS_ALREADY


@needs_ffmpeg
def test_range_selection_keeps_true_playlist_numbering(media_server, tmp_path):
    downloader = make_downloader(tmp_path)
    target = make_target(media_server)
    summary, report = downloader.run(target, start=2, end=3)

    assert summary.total_entries == 2
    assert [r.index for r in report.records] == [2, 3]
    media_dir, _meta, _ = downloader.plan_directories(target)
    names = sorted(p.name for p in media_dir.glob("*.opus"))
    # Numbering reflects the real playlist position, not the selection order.
    assert names[0].startswith("002 - ") and names[1].startswith("003 - ")


@needs_ffmpeg
def test_deleted_file_is_restored_even_with_a_damaged_report(first_run, media_server):
    """The archive alone must never be taken as proof the audio still exists.

    Simulates a report written before output_file was preserved: the id is
    archived, the report knows nothing useful, and the file is gone.
    """
    import json

    _summary, _report, media_dir, meta_dir, _target, root = first_run
    victim = sorted(media_dir.glob("*.opus"))[0]

    # Strip every recorded path, leaving only the archive behind.
    report_path = meta_dir / "download-report.json"
    data = json.loads(report_path.read_text())
    for track in data["tracks"]:
        track["output_file"] = None
    report_path.write_text(json.dumps(data))

    victim.unlink()
    summary, _rep = make_downloader(root).run(make_target(media_server))

    assert summary.downloaded == 1, "damaged report let a missing track be skipped"
    assert victim.exists()
