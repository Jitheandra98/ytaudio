"""Cover-art conversion and embedding across containers."""

from __future__ import annotations

import subprocess

import pytest

from ytaudio.deps import detect_toolchain
from ytaudio.metadata import TrackTags, apply_tags, convert_cover

TOOLS = detect_toolchain()
needs_ffmpeg = pytest.mark.skipif(
    not (TOOLS.ffmpeg and TOOLS.ffprobe), reason="FFmpeg/ffprobe not available"
)


def make_image(path, fmt="webp"):
    subprocess.run(
        [str(TOOLS.ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc=size=320x320:duration=1:rate=1",
         "-frames:v", "1", "-f", fmt, str(path)],
        check=True, capture_output=True, timeout=120,
    )
    return path


def make_audio(path, codec):
    subprocess.run(
        [str(TOOLS.ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=2:sample_rate=48000",
         "-ac", "2", "-c:a", codec, str(path)],
        check=True, capture_output=True, timeout=120,
    )
    return path


def tags():
    return TrackTags(title="T", artist="A", album="Alb", track_number=1, track_total=3)


@needs_ffmpeg
def test_webp_thumbnail_is_converted_to_jpeg(tmp_path):
    """YouTube serves WebP; most containers need JPEG or PNG."""
    source = make_image(tmp_path / "thumb.webp")
    result = convert_cover(source, TOOLS.ffmpeg, tmp_path / "cover.jpg")
    assert result is not None
    data, mime = result
    assert mime == "image/jpeg"
    assert data[:2] == b"\xff\xd8"          # JPEG magic
    assert len(data) > 500


@needs_ffmpeg
def test_jpeg_thumbnail_passes_through_untouched(tmp_path):
    source = make_image(tmp_path / "thumb.jpg", fmt="mjpeg")
    data, mime = convert_cover(source, TOOLS.ffmpeg, tmp_path / "cover.jpg")
    assert mime == "image/jpeg"
    assert data == source.read_bytes()


def test_missing_or_empty_thumbnail_is_handled(tmp_path):
    assert convert_cover(tmp_path / "nope.webp", tmp_path / "ffmpeg", tmp_path / "o.jpg") is None
    empty = tmp_path / "empty.webp"
    empty.write_bytes(b"")
    assert convert_cover(empty, tmp_path / "ffmpeg", tmp_path / "o.jpg") is None


@needs_ffmpeg
@pytest.mark.parametrize("name,codec", [("a.opus", "libopus"), ("a.m4a", "aac"),
                                        ("a.mp3", "libmp3lame"), ("a.flac", "flac")])
def test_cover_is_embedded_and_readable_back(tmp_path, name, codec):
    audio = make_audio(tmp_path / name, codec)
    cover = convert_cover(make_image(tmp_path / "t.webp"), TOOLS.ffmpeg, tmp_path / "c.jpg")

    applied, warning = apply_tags(audio, tags(), cover=cover)
    assert applied and warning is None

    import mutagen

    loaded = mutagen.File(audio)
    if name.endswith(".m4a"):
        assert loaded.tags["covr"]
    elif name.endswith(".mp3"):
        assert loaded.tags.getall("APIC")
    elif name.endswith(".flac"):
        assert loaded.pictures
    else:
        assert loaded["metadata_block_picture"]


@needs_ffmpeg
def test_tags_are_readable_back_in_every_container(tmp_path):
    import mutagen

    for name, codec in [("a.opus", "libopus"), ("a.m4a", "aac"),
                        ("a.mp3", "libmp3lame"), ("a.flac", "flac")]:
        audio = make_audio(tmp_path / name, codec)
        applied, _warning = apply_tags(audio, tags(), cover=None)
        assert applied, name
        loaded = mutagen.File(audio, easy=True)
        assert loaded["title"] == ["T"], name
        assert loaded["artist"] == ["A"], name


@needs_ffmpeg
def test_untaggable_container_warns_but_keeps_audio(tmp_path):
    """A raw .webm download can't carry tags; that is a warning, not a failure."""
    audio = make_audio(tmp_path / "a.webm", "libopus")
    before = audio.read_bytes()
    applied, warning = apply_tags(audio, tags(), cover=None)
    assert applied is False
    assert warning and "cannot carry standard tags" in warning
    assert audio.read_bytes() == before
