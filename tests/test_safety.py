"""Regression tests for destructive / injection-shaped failure modes."""

from __future__ import annotations

import functools
import subprocess
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ytaudio.config import build_settings
from ytaudio.deps import detect_toolchain
from ytaudio.downloader import Downloader, Entry, Target
from ytaudio.logging_setup import RedactingFilter, setup_logging

TOOLS = detect_toolchain()
needs_ffmpeg = pytest.mark.skipif(
    not (TOOLS.ffmpeg and TOOLS.ffprobe), reason="FFmpeg/ffprobe not available"
)


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


@pytest.fixture
def hostile_server(tmp_path):
    """Serve a file whose name is a yt-dlp output template."""
    if not TOOLS.ffmpeg:
        pytest.skip("FFmpeg not available")
    root = tmp_path / "serve"
    root.mkdir()
    subprocess.run(
        [str(TOOLS.ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=2:sample_rate=48000",
         "-ac", "2", "-c:a", "libopus", str(root / "Song %(title)s 100%(x)s Remix.webm")],
        check=True, capture_output=True, timeout=180,
    )
    handler = functools.partial(_QuietHandler, directory=str(root))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@needs_ffmpeg
def test_title_is_never_expanded_as_an_output_template(hostile_server, tmp_path):
    """A title containing %(...)s must land on disk literally."""
    from urllib.parse import quote

    out = tmp_path / "out"
    downloader = Downloader(build_settings({}, {"output": str(out), "format": "source"}), TOOLS)
    name = "Song %(title)s 100%(x)s Remix.webm"
    target = Target(
        url=hostile_server, is_playlist=False, playlist_title=None, playlist_id=None,
        entries=[Entry(position=1, video_id="hostile", title=name[:-5],
                       url=f"{hostile_server}/{quote(name)}", duration=2.0)],
    )
    summary, report = downloader.run(target)

    assert summary.downloaded == 1
    produced = [p.name for p in out.glob("*.opus")]
    assert len(produced) == 1
    # The template markers survive verbatim; nothing was substituted.
    assert "%(title)s" in produced[0]
    assert "100%(x)s" in produced[0]
    assert "NA" not in produced[0]
    assert report.records[0].verified is True


@needs_ffmpeg
def test_pre_existing_artwork_is_not_deleted(hostile_server, tmp_path):
    """Without --embed-thumbnail we must not touch images already on disk."""
    from urllib.parse import quote

    out = tmp_path / "out"
    out.mkdir(parents=True)
    name = "Song %(title)s 100%(x)s Remix.webm"
    stem = "Song %(title)s 100%(x)s Remix"
    bystander = out / f"{stem}.jpg"
    bystander.write_bytes(b"not ours to delete")

    downloader = Downloader(build_settings({}, {"output": str(out), "format": "source"}), TOOLS)
    target = Target(
        url=hostile_server, is_playlist=False, playlist_title=None, playlist_id=None,
        entries=[Entry(position=1, video_id="hostile", title=stem,
                       url=f"{hostile_server}/{quote(name)}", duration=2.0)],
    )
    downloader.run(target)

    assert bystander.exists(), "an unrelated image file was deleted"
    assert bystander.read_bytes() == b"not ours to delete"


def test_cookies_are_redacted_from_logs(tmp_path, caplog) -> None:
    logger = setup_logging(tmp_path)
    secret = "SAPISID=AAAAsecretvalue123; __Secure-3PSID=topsecret"
    logger.warning("request failed with Cookie: %s", secret)
    logger.warning("authorization: Bearer abcdef123456")

    text = (tmp_path / "download.log").read_text()
    assert "AAAAsecretvalue123" not in text
    assert "topsecret" not in text
    assert "abcdef123456" not in text
    assert "[redacted]" in text


def test_redacting_filter_leaves_ordinary_messages_alone() -> None:
    import logging

    record = logging.LogRecord("x", logging.INFO, __file__, 1,
                               "downloaded 001 - Song.opus", (), None)
    RedactingFilter().filter(record)
    assert record.getMessage() == "downloaded 001 - Song.opus"


def test_output_paths_cannot_escape_the_output_directory(tmp_path) -> None:
    """A malicious playlist title must not write outside --output."""
    downloader = Downloader(build_settings({}, {"output": str(tmp_path)}), TOOLS)
    target = Target(url="u", is_playlist=True, playlist_id="p",
                    playlist_title="../../../etc/evil", entries=[])
    media_dir, _meta, _logs = downloader.plan_directories(target)
    assert media_dir.parent == tmp_path
    assert ".." not in media_dir.name


def test_repeated_ytdlp_warnings_are_collapsed(tmp_path) -> None:
    """One failing cookie must not print hundreds of identical lines."""
    from ytaudio.logging_setup import YtdlpLogBridge

    logger = setup_logging(tmp_path, quiet=True)
    bridge = YtdlpLogBridge(logger)
    for _ in range(200):
        bridge.warning("WARNING: cannot decrypt v10 cookies: no key found")

    log = (tmp_path / "download.log").read_text().splitlines()
    # The terminal-visible WARNING lines are collapsed ...
    warned = [l for l in log if "WARNING" in l and "cannot decrypt" in l]
    assert len(warned) <= YtdlpLogBridge.REPEAT_LIMIT + 1
    # ... while the log file keeps the full detail at DEBUG for forensics.
    debugged = [l for l in log if "DEBUG" in l and "cannot decrypt" in l]
    assert len(debugged) > 100
    assert bridge.suppressed_counts()


def test_distinct_warnings_are_all_shown(tmp_path) -> None:
    from ytaudio.logging_setup import YtdlpLogBridge

    logger = setup_logging(tmp_path, quiet=True)
    bridge = YtdlpLogBridge(logger)
    bridge.warning("first problem")
    bridge.warning("a completely different problem")

    text = (tmp_path / "download.log").read_text()
    assert "first problem" in text
    assert "a completely different problem" in text
