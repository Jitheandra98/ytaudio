"""ffprobe verification, exercised against real locally generated audio."""

from __future__ import annotations

import subprocess

import pytest

from ytaudio.deps import detect_toolchain
from ytaudio.verification import ProbeResult, probe, verify_output

TOOLS = detect_toolchain()
needs_ffmpeg = pytest.mark.skipif(
    not (TOOLS.ffmpeg and TOOLS.ffprobe), reason="FFmpeg/ffprobe not available"
)


def make_tone(path, seconds=2, codec="libopus", extra=()):
    cmd = [
        str(TOOLS.ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}:sample_rate=48000",
        "-ac", "2", "-c:a", codec, *extra, str(path),
    ]
    subprocess.run(cmd, check=True, capture_output=True, timeout=120)
    return path


@needs_ffmpeg
def test_probe_reads_real_stream_properties(tmp_path) -> None:
    path = make_tone(tmp_path / "tone.opus")
    result = probe(path, TOOLS.ffprobe)
    assert result.ok
    assert result.codec_family == "opus"
    assert result.channels == 2
    assert result.duration == pytest.approx(2.0, abs=0.3)
    assert result.size and result.size > 0


@needs_ffmpeg
def test_verification_passes_for_a_good_file(tmp_path) -> None:
    path = make_tone(tmp_path / "tone.opus")
    result = probe(path, TOOLS.ffprobe)
    assert verify_output(result, expected_codec_family="opus", expected_duration=2.0) == []


@needs_ffmpeg
def test_truncated_audio_is_detected(tmp_path) -> None:
    path = make_tone(tmp_path / "short.opus", seconds=1)
    result = probe(path, TOOLS.ffprobe)
    issues = verify_output(result, expected_codec_family="opus", expected_duration=60.0)
    assert any("truncation" in issue for issue in issues)


@needs_ffmpeg
def test_wrong_codec_is_detected(tmp_path) -> None:
    path = make_tone(tmp_path / "tone.opus")
    result = probe(path, TOOLS.ffprobe)
    assert any("expected aac" in i for i in verify_output(result, expected_codec_family="aac"))


@needs_ffmpeg
def test_variable_bitrate_is_not_treated_as_a_failure(tmp_path) -> None:
    """A VBR file whose real bitrate differs from any estimate is still valid."""
    path = make_tone(tmp_path / "vbr.mp3", codec="libmp3lame", extra=("-q:a", "0"))
    result = probe(path, TOOLS.ffprobe)
    assert result.ok
    assert verify_output(result, expected_codec_family="mp3", expected_duration=2.0) == []


@needs_ffmpeg
def test_corrupt_file_is_rejected(tmp_path) -> None:
    path = tmp_path / "broken.opus"
    path.write_bytes(b"this is not audio at all" * 100)
    assert verify_output(probe(path, TOOLS.ffprobe)) != []


@needs_ffmpeg
def test_empty_file_is_rejected(tmp_path) -> None:
    path = tmp_path / "empty.opus"
    path.write_bytes(b"")
    result = probe(path, TOOLS.ffprobe)
    assert not result.ok and "empty" in result.error


def test_missing_file_is_rejected(tmp_path) -> None:
    result = probe(tmp_path / "nope.opus", tmp_path / "fake-ffprobe")
    assert not result.ok
    assert "does not exist" in result.error


def test_probe_result_serializes_cleanly() -> None:
    data = ProbeResult(path=None, ok=True, codec="opus", codec_family="opus",
                       sample_rate=48000, channels=2, duration=1.23456).as_dict()
    assert data["duration"] == 1.235
    assert data["sample_rate"] == 48000
