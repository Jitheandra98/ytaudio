"""Format parsing and the quality-selection policy."""

from __future__ import annotations

import pytest

from ytaudio.formats import (
    build_format_selector,
    codec_family,
    estimated_size,
    format_table_rows,
    parse_format,
    parse_formats,
    rank_formats,
    select_best_audio,
)


def audio(fid, ext, acodec, abr=None, **kwargs):
    base = {
        "format_id": fid, "ext": ext, "acodec": acodec, "vcodec": "none",
        "abr": abr, "asr": kwargs.pop("asr", 48000),
        "audio_channels": kwargs.pop("channels", 2),
    }
    base.update(kwargs)
    return base


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("mp4a.40.2", "aac"), ("opus", "opus"), ("vorbis", "vorbis"),
        ("mp3", "mp3"), ("flac", "flac"), ("none", "unknown"),
        (None, "unknown"), ("ec-3", "ec-3"),
    ],
)
def test_codec_family(raw, expected) -> None:
    assert codec_family(raw) == expected


def test_video_formats_are_excluded() -> None:
    formats = parse_formats([
        audio("251", "webm", "opus", 160),
        {"format_id": "137", "ext": "mp4", "acodec": "none", "vcodec": "avc1"},
        {"format_id": "18", "ext": "mp4", "acodec": "mp4a.40.2", "vcodec": "avc1", "abr": 96},
    ])
    best, ranked = select_best_audio(formats)
    assert [f.format_id for f in ranked] == ["251"]
    assert best.format_id == "251"


def test_higher_bitrate_wins_within_codec() -> None:
    formats = parse_formats([
        audio("249", "webm", "opus", 50),
        audio("250", "webm", "opus", 70),
        audio("251", "webm", "opus", 160),
    ])
    best, _ = select_best_audio(formats)
    assert best.format_id == "251"


def test_opus_beats_low_bitrate_aac() -> None:
    """Opus 160k carries more information than AAC 128k."""
    formats = parse_formats([
        audio("140", "m4a", "mp4a.40.2", 128),
        audio("251", "webm", "opus", 160),
    ])
    best, _ = select_best_audio(formats)
    assert best.format_id == "251"


def test_high_bitrate_aac_beats_opus_160() -> None:
    """YouTube Music's 256k AAC is preferred over 160k Opus."""
    formats = parse_formats([
        audio("251", "webm", "opus", 160),
        audio("141", "m4a", "mp4a.40.2", 256),
    ])
    best, _ = select_best_audio(formats)
    assert best.format_id == "141"


def test_non_drc_preferred_over_drc() -> None:
    """Dynamic-range-compressed duplicates must never be chosen first."""
    formats = parse_formats([
        audio("251-drc", "webm", "opus", 160, format_note="DRC"),
        audio("251", "webm", "opus", 160),
    ])
    best, _ = select_best_audio(formats)
    assert best.format_id == "251"
    assert best.is_drc is False


def test_original_language_preferred_over_dub() -> None:
    formats = parse_formats([
        audio("251-1", "webm", "opus", 160, language="es", language_preference=-1),
        audio("251-0", "webm", "opus", 160, language="en", language_preference=10),
    ])
    best, _ = select_best_audio(formats)
    assert best.format_id == "251-0"


def test_drm_formats_are_never_selected() -> None:
    formats = parse_formats([
        audio("999", "m4a", "mp4a.40.2", 320, has_drm=True),
        audio("251", "webm", "opus", 160),
    ])
    best, ranked = select_best_audio(formats)
    assert best.format_id == "251"
    assert "999" not in [f.format_id for f in ranked]


def test_falls_back_to_muxed_when_no_audio_only() -> None:
    formats = parse_formats([
        {"format_id": "18", "ext": "mp4", "acodec": "mp4a.40.2", "vcodec": "avc1", "abr": 96},
    ])
    best, _ = select_best_audio(formats)
    assert best.format_id == "18"
    assert best.audio_only is False


def test_no_formats_returns_none() -> None:
    best, ranked = select_best_audio(parse_formats([]))
    assert best is None and ranked == []


def test_tbr_used_when_abr_missing() -> None:
    fmt = parse_format(audio("251", "webm", "opus", None, tbr=132.5))
    assert fmt.best_bitrate == pytest.approx(132.5)


def test_estimated_size_prefers_reported_filesize() -> None:
    fmt = parse_format(audio("251", "webm", "opus", 160, filesize=1234567))
    assert estimated_size(fmt, 300) == 1234567


def test_estimated_size_derived_from_bitrate() -> None:
    fmt = parse_format(audio("251", "webm", "opus", 160))
    assert estimated_size(fmt, 300) == int(160 * 1000 / 8 * 300)


def test_estimated_size_unknown_without_duration() -> None:
    assert estimated_size(parse_format(audio("251", "webm", "opus", None)), None) is None


def test_storyboards_are_ignored() -> None:
    formats = parse_formats([
        {"format_id": "sb0", "ext": "mhtml", "acodec": "none", "vcodec": "none",
         "format_note": "storyboard"},
        audio("251", "webm", "opus", 160),
    ])
    assert [f.format_id for f in formats] == ["251"]


def test_native_container_mapping() -> None:
    assert parse_format(audio("251", "webm", "opus", 160)).native_container() == "opus"
    assert parse_format(audio("140", "m4a", "mp4a.40.2", 128)).native_container() == "m4a"


def test_format_selector_puts_our_pick_first() -> None:
    fmt = parse_format(audio("251", "webm", "opus", 160))
    assert build_format_selector(fmt).startswith("251/")
    assert "bestaudio" in build_format_selector(None)


def test_table_rows_do_not_invent_missing_values() -> None:
    rows = format_table_rows(
        parse_formats([audio("251", "webm", "opus", None, asr=None, channels=None)]), None
    )
    assert rows[0]["bitrate"] == "-"
    assert rows[0]["asr"] == "-"
    assert rows[0]["ch"] == "-"
    assert rows[0]["size"] == "-"


def test_ranking_is_stable_and_complete() -> None:
    formats = parse_formats([
        audio("249", "webm", "opus", 50), audio("250", "webm", "opus", 70),
        audio("251", "webm", "opus", 160), audio("140", "m4a", "mp4a.40.2", 128),
    ])
    ranked = rank_formats(formats)
    assert len(ranked) == 4
    assert ranked[0].format_id == "251"
    assert ranked[-1].format_id == "249"


def test_drc_is_not_labelled_twice() -> None:
    """yt-dlp already puts 'DRC' in format_note; don't repeat it."""
    rows = format_table_rows(
        parse_formats([audio("251-drc", "webm", "opus", 107, format_note="medium, DRC")]), 19
    )
    assert rows[0]["note"].count("DRC") == 1


def test_drc_is_labelled_when_the_note_omits_it() -> None:
    rows = format_table_rows(
        parse_formats([audio("251-drc", "webm", "opus", 107, format_note="medium")]), 19
    )
    assert "DRC" in rows[0]["note"]
