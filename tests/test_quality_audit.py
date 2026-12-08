"""Proof that source mode never re-encodes.

These tests drive the *real* yt-dlp postprocessor that downloader.py
configures, against real Opus/AAC files built locally with FFmpeg, and compare
the decoded PCM before and after. Identical PCM means a stream copy happened.
"""

from __future__ import annotations

import hashlib
import subprocess

import pytest

from ytaudio.config import build_settings
from ytaudio.deps import detect_toolchain
from ytaudio.downloader import Downloader
from ytaudio.formats import parse_format
from ytaudio.verification import probe

TOOLS = detect_toolchain()
needs_ffmpeg = pytest.mark.skipif(
    not (TOOLS.ffmpeg and TOOLS.ffprobe), reason="FFmpeg/ffprobe not available"
)


def ffmpeg(*args):
    return subprocess.run(
        [str(TOOLS.ffmpeg), "-hide_banner", "-loglevel", "error", "-y", *args],
        check=True, capture_output=True, timeout=180,
    )


def make_source(path, codec, bitrate="160k", seconds=5):
    """Build a file resembling what YouTube serves for that codec."""
    ffmpeg(
        "-f", "lavfi",
        "-i", f"sine=frequency=440:duration={seconds}:sample_rate=48000",
        "-f", "lavfi",
        "-i", f"sine=frequency=660:duration={seconds}:sample_rate=48000",
        "-filter_complex", "[0:a][1:a]amerge=inputs=2[a]", "-map", "[a]",
        "-c:a", codec, "-b:a", bitrate, str(path),
    )
    return path


def encoded_stream_hash(path) -> tuple[int, int, str]:
    """Fingerprint the *compressed* stream: (packet count, total bytes, hash).

    This is the real proof of a stream copy. Decoded-PCM comparison is not,
    because Opus pre-skip (encoder priming) is signalled differently by WebM
    and Ogg, so a bit-identical stream can decode to a few extra leading
    samples after a container change.
    """
    import json

    proc = subprocess.run(
        [str(TOOLS.ffprobe), "-v", "error", "-select_streams", "a:0",
         "-show_packets", "-show_data_hash", "md5", "-of", "json", str(path)],
        check=True, capture_output=True, text=True, timeout=180,
    )
    packets = json.loads(proc.stdout)["packets"]
    digest = hashlib.md5(
        "".join(p.get("data_hash", "") for p in packets).encode()
    ).hexdigest()
    return len(packets), sum(int(p["size"]) for p in packets), digest


def decoded_pcm_hash(path) -> str:
    """MD5 of the fully decoded PCM. Any re-encode changes this."""
    proc = subprocess.run(
        [str(TOOLS.ffmpeg), "-hide_banner", "-loglevel", "error",
         "-i", str(path), "-map", "0:a:0", "-f", "s16le", "-ac", "2", "-ar", "48000", "-"],
        check=True, capture_output=True, timeout=180,
    )
    return hashlib.md5(proc.stdout).hexdigest()


def run_postprocessor(path, settings_overrides, source_format):
    """Run exactly the postprocessor chain downloader.py would configure."""
    import yt_dlp
    from yt_dlp.postprocessor import FFmpegExtractAudioPP

    downloader = Downloader(build_settings({}, settings_overrides), TOOLS)
    chain, warnings = downloader._postprocessors(source_format)
    if not chain:
        return path, warnings

    spec = chain[0]
    ydl = yt_dlp.YoutubeDL({"quiet": True, "ffmpeg_location": TOOLS.ffmpeg_dir})
    pp = FFmpegExtractAudioPP(
        ydl,
        preferredcodec=spec["preferredcodec"],
        preferredquality=spec["preferredquality"],
    )
    info = {"filepath": str(path), "ext": path.suffix.lstrip(".")}
    _files_to_delete, info = pp.run(info)
    return type(path)(info["filepath"]), warnings


def opus_format():
    return parse_format({"format_id": "251", "ext": "webm", "acodec": "opus",
                         "vcodec": "none", "abr": 160, "asr": 48000, "audio_channels": 2})


def aac_format():
    return parse_format({"format_id": "140", "ext": "m4a", "acodec": "mp4a.40.2",
                         "vcodec": "none", "abr": 128, "asr": 44100, "audio_channels": 2})


@needs_ffmpeg
def test_source_mode_remux_keeps_the_bitstream_byte_for_byte(tmp_path):
    """webm/opus -> .opus must be a container change only, never a re-encode."""
    source = make_source(tmp_path / "251.webm", "libopus")
    before_stream = encoded_stream_hash(source)
    before = probe(source, TOOLS.ffprobe)

    result, warnings = run_postprocessor(source, {"format": "source"}, opus_format())

    assert result.suffix == ".opus"
    assert encoded_stream_hash(result) == before_stream, "source mode re-encoded the audio"
    assert warnings == []

    after = probe(result, TOOLS.ffprobe)
    assert after.codec_family == before.codec_family == "opus"
    assert after.sample_rate == before.sample_rate
    assert after.channels == before.channels
    assert after.duration == pytest.approx(before.duration, abs=0.05)


@needs_ffmpeg
def test_remux_only_shifts_opus_priming_not_content(tmp_path):
    """Document the one real side effect of the webm -> opus container change.

    Ogg Opus and WebM signal encoder pre-skip differently, so the remuxed file
    can decode a few milliseconds of encoder priming at the head. The
    compressed data is unchanged; use --container original to avoid even this.
    """
    source = make_source(tmp_path / "251.webm", "libopus")
    before_samples = len(
        subprocess.run(
            [str(TOOLS.ffmpeg), "-hide_banner", "-loglevel", "error", "-i", str(source),
             "-map", "0:a:0", "-f", "s16le", "-ac", "2", "-ar", "48000", "-"],
            check=True, capture_output=True, timeout=180,
        ).stdout
    ) // 4

    result, _ = run_postprocessor(source, {"format": "source"}, opus_format())
    after_samples = len(
        subprocess.run(
            [str(TOOLS.ffmpeg), "-hide_banner", "-loglevel", "error", "-i", str(result),
             "-map", "0:a:0", "-f", "s16le", "-ac", "2", "-ar", "48000", "-"],
            check=True, capture_output=True, timeout=180,
        ).stdout
    ) // 4

    drift_ms = abs(after_samples - before_samples) / 48000 * 1000
    assert drift_ms < 30, f"unexpected {drift_ms:.1f} ms drift - not just Opus priming"


@needs_ffmpeg
def test_source_mode_leaves_m4a_completely_untouched(tmp_path):
    """An AAC/m4a source is already a common container: no FFmpeg run at all."""
    source = make_source(tmp_path / "140.m4a", "aac", bitrate="128k")
    before_bytes = source.read_bytes()

    result, _ = run_postprocessor(source, {"format": "source"}, aac_format())

    assert result == source
    assert result.read_bytes() == before_bytes, "the original file was rewritten"


@needs_ffmpeg
def test_container_original_never_invokes_ffmpeg(tmp_path):
    source = make_source(tmp_path / "251.webm", "libopus")
    before_bytes = source.read_bytes()
    result, warnings = run_postprocessor(
        source, {"format": "source", "container": "original"}, opus_format()
    )
    assert result == source
    assert result.read_bytes() == before_bytes
    assert warnings == []


@needs_ffmpeg
def test_opus_mode_on_opus_source_is_a_stream_copy(tmp_path):
    source = make_source(tmp_path / "251.webm", "libopus")
    before_stream = encoded_stream_hash(source)
    result, warnings = run_postprocessor(source, {"format": "opus"}, opus_format())
    assert encoded_stream_hash(result) == before_stream
    assert warnings == []


@needs_ffmpeg
def test_m4a_mode_on_aac_source_is_bit_identical(tmp_path):
    source = make_source(tmp_path / "140.m4a", "aac", bitrate="128k")
    before_hash = decoded_pcm_hash(source)
    before_stream = encoded_stream_hash(source)
    result, warnings = run_postprocessor(source, {"format": "m4a"}, aac_format())
    assert result.suffix == ".m4a"
    assert decoded_pcm_hash(result) == before_hash
    assert encoded_stream_hash(result) == before_stream
    assert warnings == []


@needs_ffmpeg
def test_mp3_mode_really_re_encodes_and_says_so(tmp_path):
    source = make_source(tmp_path / "251.webm", "libopus")
    before_hash = decoded_pcm_hash(source)
    result, warnings = run_postprocessor(
        source, {"format": "mp3", "bitrate": "320k"}, opus_format()
    )
    assert result.suffix == ".mp3"
    assert decoded_pcm_hash(result) != before_hash      # a real re-encode
    assert any("does not add back information" in w for w in warnings)


@needs_ffmpeg
def test_flac_does_not_upsample_the_source(tmp_path):
    """FLAC must keep 48 kHz / 2ch - never inflate the numbers."""
    source = make_source(tmp_path / "251.webm", "libopus")
    before = probe(source, TOOLS.ffprobe)
    result, warnings = run_postprocessor(source, {"format": "flac"}, opus_format())

    after = probe(result, TOOLS.ffprobe)
    assert after.codec_family == "flac"
    assert after.sample_rate == before.sample_rate     # no upsampling
    assert after.channels == before.channels
    assert any("cannot recover quality already lost" in w for w in warnings)


@needs_ffmpeg
def test_wav_does_not_upsample_the_source(tmp_path):
    source = make_source(tmp_path / "140.m4a", "aac", bitrate="128k")
    before = probe(source, TOOLS.ffprobe)
    result, warnings = run_postprocessor(source, {"format": "wav"}, aac_format())

    after = probe(result, TOOLS.ffprobe)
    assert after.sample_rate == before.sample_rate     # 44.1 kHz stays 44.1 kHz
    assert after.channels == before.channels
    assert any("cannot recover quality already lost" in w for w in warnings)


@needs_ffmpeg
def test_tagging_does_not_alter_the_audio_stream(tmp_path):
    """Writing metadata must touch only the container's tag blocks."""
    from ytaudio.metadata import TrackTags, apply_tags

    source = make_source(tmp_path / "a.opus", "libopus")
    before_hash = decoded_pcm_hash(source)

    applied, warning = apply_tags(
        source,
        TrackTags(title="T", artist="A", album="Alb", track_number=1, track_total=9),
        cover=None,
    )
    assert applied and warning is None
    assert decoded_pcm_hash(source) == before_hash
