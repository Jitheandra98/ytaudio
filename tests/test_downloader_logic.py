"""Pure logic in the downloader: error classification, archives, planning."""

from __future__ import annotations

import pytest

from ytaudio.config import build_settings
from ytaudio.deps import Toolchain
from ytaudio.downloader import (
    Downloader,
    Entry,
    Target,
    classify_error,
    drop_archive_ids,
    parse_mp3_quality,
    parse_rate,
    read_archive_ids,
    strip_playlist,
    unique_stem,
)
from ytaudio.formats import parse_format


def toolchain(ffmpeg=True):
    path = "/usr/bin/ffmpeg" if ffmpeg else None
    from pathlib import Path

    return Toolchain(
        ffmpeg=Path(path) if path else None,
        ffprobe=Path("/usr/bin/ffprobe") if ffmpeg else None,
        ffmpeg_version="6.0", ffprobe_version="6.0",
        ytdlp_version="2026.08.19", ytdlp_error=None,
    )


def make_downloader(**overrides):
    settings = build_settings({}, overrides)
    return Downloader(settings, toolchain())


@pytest.mark.parametrize(
    "message,kind,permanent",
    [
        ("ERROR: Private video. Sign in if you've been granted access", "private", True),
        ("ERROR: Video unavailable", "unavailable", True),
        ("This video has been removed by the uploader", "deleted", True),
        ("The uploader has not made this video available in your country", "geo_blocked", True),
        ("Join this channel to get access to members-only content", "members_only", True),
        ("Sign in to confirm your age", "age_restricted", False),
        ("Sign in to confirm you're not a bot", "bot_check", False),
        ("HTTP Error 429: Too Many Requests", "rate_limited", False),
        ("Requested format is not available", "no_format", False),
        ("Read timed out", "network", False),
        ("ffmpeg exited with code 1", "postprocessing", False),
        ("No space left on device", "disk_full", False),
        ("something nobody predicted", "unknown", False),
    ],
)
def test_error_classification(message, kind, permanent) -> None:
    got_kind, got_permanent, _hint = classify_error(message)
    assert (got_kind, got_permanent) == (kind, permanent)


def test_permanent_errors_are_not_retried_forever() -> None:
    """A deleted video is permanent; a timeout is worth retrying."""
    assert classify_error("Video unavailable")[1] is True
    assert classify_error("Read timed out")[1] is False


@pytest.mark.parametrize(
    "raw,expected",
    [("2M", 2 * 1024**2), ("500K", 512000), ("1.5M", 1572864), ("100", 100),
     (None, None), ("fast", None), ("2MB/s", 2 * 1024**2)],
)
def test_parse_rate(raw, expected) -> None:
    assert parse_rate(raw) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [("320k", "320"), ("320", "320"), ("192k", "192"), ("V0", "0"), ("v2", "2"),
     ("nonsense", None), (None, None)],
)
def test_parse_mp3_quality(raw, expected) -> None:
    """yt-dlp reads this as a float: >10 means CBR kbps, 0-10 means LAME VBR."""
    assert parse_mp3_quality(raw) == expected


def test_strip_playlist_isolates_a_single_video() -> None:
    url = "https://www.youtube.com/watch?v=ABC&list=PL123&index=4"
    assert strip_playlist(url) == "https://www.youtube.com/watch?v=ABC"


def test_archive_round_trip(tmp_path) -> None:
    archive = tmp_path / "downloaded.txt"
    archive.write_text("youtube aaaaaaaaaaa\nyoutube bbbbbbbbbbb\n")
    assert read_archive_ids(archive) == {"aaaaaaaaaaa", "bbbbbbbbbbb"}

    drop_archive_ids(archive, {"aaaaaaaaaaa"})
    assert read_archive_ids(archive) == {"bbbbbbbbbbb"}
    assert not any(p.suffix == ".tmp" for p in tmp_path.iterdir())


def test_missing_archive_is_empty(tmp_path) -> None:
    assert read_archive_ids(tmp_path / "nope.txt") == set()


def test_unique_stem_avoids_existing_files_of_any_extension(tmp_path) -> None:
    (tmp_path / "001 - Song.opus").write_bytes(b"x")
    assert unique_stem(tmp_path, "001 - Song", set()) == "001 - Song (2)"


def test_unique_stem_respects_in_flight_reservations(tmp_path) -> None:
    assert unique_stem(tmp_path, "track", {"track"}) == "track (2)"


def test_playlist_gets_its_own_sanitized_directory(tmp_path) -> None:
    downloader = make_downloader(output=str(tmp_path))
    target = Target(url="u", is_playlist=True, playlist_title="Rock/Metal: Best",
                    playlist_id="PL1", entries=[])
    media, meta, logs = downloader.plan_directories(target)
    assert media.name == "Rock-Metal - Best"
    assert meta == media
    assert logs == media / "logs"


def test_single_video_keeps_the_music_folder_clean(tmp_path) -> None:
    downloader = make_downloader(output=str(tmp_path))
    target = Target(url="u", is_playlist=False, playlist_title=None, playlist_id=None,
                    entries=[Entry(position=1, video_id="a", title="t", url="u")])
    media, meta, _ = downloader.plan_directories(target)
    assert media == tmp_path
    assert meta == tmp_path / ".ytaudio"


def audio_format(acodec="opus", ext="webm"):
    return parse_format({"format_id": "251", "ext": ext, "acodec": acodec,
                         "vcodec": "none", "abr": 160, "asr": 48000, "audio_channels": 2})


def test_source_mode_uses_a_lossless_stream_copy() -> None:
    pps, warnings = make_downloader(format="source").\
        _postprocessors(audio_format())
    assert pps[0]["preferredcodec"] == "best"   # yt-dlp's copy path
    assert pps[0]["preferredquality"] is None
    assert warnings == []


def test_source_mode_original_container_runs_no_postprocessor() -> None:
    pps, warnings = make_downloader(format="source", container="original").\
        _postprocessors(audio_format())
    assert pps == [] and warnings == []


def test_opus_from_opus_source_is_not_a_transcode_warning() -> None:
    _pps, warnings = make_downloader(format="opus")._postprocessors(audio_format("opus"))
    assert warnings == []


def test_opus_from_aac_source_warns_about_re_encoding() -> None:
    _pps, warnings = make_downloader(format="opus").\
        _postprocessors(audio_format("mp4a.40.2", "m4a"))
    assert any("re-encode" in w for w in warnings)


def test_m4a_from_aac_source_is_a_copy() -> None:
    _pps, warnings = make_downloader(format="m4a").\
        _postprocessors(audio_format("mp4a.40.2", "m4a"))
    assert warnings == []


def test_mp3_mode_warns_that_bitrate_does_not_add_quality() -> None:
    pps, warnings = make_downloader(format="mp3", bitrate="320k")._postprocessors(audio_format())
    assert pps[0]["preferredquality"] == "320"
    assert any("does not add back information" in w for w in warnings)


@pytest.mark.parametrize("mode", ["flac", "wav"])
def test_lossless_modes_warn_that_quality_is_not_recovered(mode) -> None:
    _pps, warnings = make_downloader(format=mode)._postprocessors(audio_format())
    assert any("cannot recover quality already lost" in w for w in warnings)


def test_expected_output_family_never_claims_an_upgrade() -> None:
    downloader = make_downloader(format="source")
    assert downloader._expected_output_family(audio_format("opus")) == "opus"
    assert make_downloader(format="m4a")._expected_output_family(audio_format()) == "aac"
    assert make_downloader(format="wav")._expected_output_family(audio_format()) == "pcm"


def test_transcoding_mode_without_ffmpeg_is_a_clear_error() -> None:
    downloader = Downloader(build_settings({}, {"format": "mp3"}), toolchain(ffmpeg=False))
    with pytest.raises(RuntimeError, match="needs FFmpeg"):
        downloader._postprocessors(audio_format())


def test_source_mode_degrades_gracefully_without_ffmpeg() -> None:
    downloader = Downloader(build_settings({}, {"format": "source"}), toolchain(ffmpeg=False))
    pps, warnings = downloader._postprocessors(audio_format())
    assert pps == []
    assert any("original container" in w for w in warnings)


def test_empty_temp_files_are_cleaned_but_real_ones_are_kept(tmp_path) -> None:
    (tmp_path / "a.part").write_bytes(b"")
    (tmp_path / "b.part").write_bytes(b"resumable data")
    (tmp_path / "c.opus").write_bytes(b"")
    assert Downloader.cleanup_broken_temp(tmp_path) == 1
    assert not (tmp_path / "a.part").exists()
    assert (tmp_path / "b.part").exists()   # never discard resumable progress
    assert (tmp_path / "c.opus").exists()   # never touch media files


def test_archive_ids_may_contain_spaces(tmp_path) -> None:
    """yt-dlp writes '{extractor} {id}'; only the first token is the extractor."""
    from ytaudio.downloader import archive_line_id

    archive = tmp_path / "downloaded.txt"
    archive.write_text("youtube dQw4w9WgXcQ\ngeneric Björk – Jóga\ngeneric Same Title\n")
    assert read_archive_ids(archive) == {"dQw4w9WgXcQ", "Björk – Jóga", "Same Title"}
    assert archive_line_id("generic Björk – Jóga") == "Björk – Jóga"
    assert archive_line_id("  ") is None


def test_dropping_an_id_with_spaces_keeps_the_others(tmp_path) -> None:
    archive = tmp_path / "downloaded.txt"
    archive.write_text("generic Björk – Jóga\nyoutube dQw4w9WgXcQ\n")
    drop_archive_ids(archive, {"Björk – Jóga"})
    assert read_archive_ids(archive) == {"dQw4w9WgXcQ"}


@pytest.mark.parametrize(
    "spec,expected",
    [
        ("chrome", ("chrome", None, None, None)),
        ("Chrome", ("chrome", None, None, None)),
        ("chrome:Profile 3", ("chrome", "Profile 3", None, None)),
        ("firefox:default-release", ("firefox", "default-release", None, None)),
        ("chrome+gnomekeyring", ("chrome", None, "GNOMEKEYRING", None)),
        ("firefox::personal", ("firefox", None, None, "personal")),
        ("chrome+kwallet:Profile 1", ("chrome", "Profile 1", "KWALLET", None)),
    ],
)
def test_cookie_browser_spec_is_parsed(spec, expected) -> None:
    """A secondary browser profile must actually reach yt-dlp."""
    from ytaudio.downloader import parse_cookies_browser

    assert parse_cookies_browser(spec) == expected


def test_unsupported_browser_is_rejected_clearly() -> None:
    from ytaudio.downloader import parse_cookies_browser

    with pytest.raises(ValueError, match="Unsupported browser"):
        parse_cookies_browser("netscape")


def test_rotated_cookies_get_their_own_diagnosis() -> None:
    """'Rotated' needs a different remedy than 'not signed in'."""
    kind, permanent, hint = classify_error(
        "WARNING: The provided YouTube account cookies are no longer valid. "
        "They have likely been rotated in the browser as a security measure."
    )
    assert kind == "cookies_rotated"
    assert permanent is False
    assert "Quit the browser" in hint


def _entry(pos, dur):
    return Entry(position=pos, video_id=f"v{pos}", title=f"t{pos}",
                 url=f"https://youtu.be/v{pos}", duration=dur)


def test_min_duration_drops_shorts_but_keeps_unknowns(tmp_path) -> None:
    """Uploads playlists are full of Shorts; unknown durations must survive."""
    downloader = make_downloader(output=str(tmp_path), min_duration=90)
    target = Target(url="u", is_playlist=True, playlist_title="P", playlist_id="P",
                    entries=[_entry(1, 12.0), _entry(2, 210.0), _entry(3, None),
                             _entry(4, 89.0), _entry(5, 90.0)])
    kept = downloader._select_entries(target, None, None, False, tmp_path)
    assert [e.position for e in kept] == [2, 3, 5]


def test_min_duration_zero_keeps_everything(tmp_path) -> None:
    downloader = make_downloader(output=str(tmp_path))
    target = Target(url="u", is_playlist=True, playlist_title="P", playlist_id="P",
                    entries=[_entry(1, 12.0), _entry(2, 210.0)])
    assert len(downloader._select_entries(target, None, None, False, tmp_path)) == 2
