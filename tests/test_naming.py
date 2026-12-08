"""Filename sanitization, numbering and collision handling."""

from __future__ import annotations

import pytest

from ytaudio.naming import (
    FALLBACK_NAME,
    build_track_stem,
    index_width,
    sanitize_component,
    unique_path,
)

ILLEGAL = '/\\:*?"<>|'


@pytest.mark.parametrize(
    "raw",
    [
        "AC/DC - Back in Black",
        'Song: "Title" <live>',
        "a|b*c?d",
        "Path\\To\\Nowhere",
    ],
)
def test_illegal_characters_removed(raw: str) -> None:
    result = sanitize_component(raw)
    assert not any(char in result for char in ILLEGAL)
    assert result


def test_control_characters_removed() -> None:
    assert "\n" not in sanitize_component("Line1\nLine2\x00\x07")
    assert sanitize_component("Line1\nLine2") == "Line1 Line2"


def test_unicode_is_preserved_by_default() -> None:
    assert sanitize_component("Björk — Jóga 日本語") == "Björk — Jóga 日本語"


def test_ascii_only_transliterates() -> None:
    result = sanitize_component("Björk Jóga", ascii_only=True)
    assert result == "Bjork Joga"
    assert result.isascii()


def test_windows_reserved_names_are_escaped() -> None:
    assert sanitize_component("CON") == "_CON"
    assert sanitize_component("com1") == "_com1"
    assert sanitize_component("console") == "console"


def test_trailing_dots_and_spaces_stripped() -> None:
    assert sanitize_component("track name...  ") == "track name"


def test_dot_only_names_cannot_escape_directory() -> None:
    assert sanitize_component("..") == FALLBACK_NAME
    assert sanitize_component(".") == FALLBACK_NAME
    assert "/" not in sanitize_component("../../etc/passwd")


def test_empty_input_gets_fallback() -> None:
    assert sanitize_component("") == FALLBACK_NAME
    assert sanitize_component("   ") == FALLBACK_NAME


def test_long_names_truncated_on_utf8_boundaries() -> None:
    result = sanitize_component("日" * 500, max_bytes=100)
    encoded = result.encode("utf-8")
    assert len(encoded) <= 100
    assert encoded.decode("utf-8") == result  # not split mid-character


def test_zero_width_characters_removed() -> None:
    assert sanitize_component("a​b﻿c") == "abc"


@pytest.mark.parametrize(
    "total,expected", [(None, 3), (0, 3), (1, 3), (99, 3), (999, 3), (1000, 4), (12345, 5)]
)
def test_index_width(total, expected) -> None:
    assert index_width(total) == expected


def test_track_stem_with_and_without_artist() -> None:
    assert build_track_stem(1, "Title", "Artist", width=3) == "001 - Artist - Title"
    assert build_track_stem(7, "Title", None, width=3) == "007 - Title"
    assert build_track_stem(None, "Title", "Artist") == "Artist - Title"


def test_track_stem_width_grows() -> None:
    assert build_track_stem(42, "T", None, width=4).startswith("0042 - ")


def test_track_stem_prefix_survives_truncation() -> None:
    stem = build_track_stem(5, "x" * 400, "y" * 400, width=3)
    assert stem.startswith("005 - ")
    assert len(stem.encode("utf-8")) <= 180


def test_track_stem_handles_missing_title() -> None:
    assert build_track_stem(1, "", None, width=3) == f"001 - {FALLBACK_NAME}"


def test_unique_path_never_overwrites(tmp_path) -> None:
    first = unique_path(tmp_path, "001 - Song", ".opus")
    first.write_bytes(b"x")
    second = unique_path(tmp_path, "001 - Song", ".opus")
    assert second != first
    assert second.name == "001 - Song (2).opus"


def test_unique_path_respects_reservations(tmp_path) -> None:
    planned = unique_path(tmp_path, "track", "opus")
    other = unique_path(tmp_path, "track", "opus", reserved={str(planned)})
    assert other.name == "track (2).opus"


def test_duplicate_titles_get_distinct_names(tmp_path) -> None:
    """Two different videos with identical titles must not collide."""
    names = set()
    reserved: set[str] = set()
    for index in (1, 2):
        stem = build_track_stem(index, "Same Title", "Same Artist", width=3)
        path = unique_path(tmp_path, stem, ".opus", reserved=reserved)
        reserved.add(str(path))
        names.add(path.name)
    assert len(names) == 2
