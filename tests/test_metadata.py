"""Tag mapping from yt-dlp fields."""

from __future__ import annotations

from ytaudio.metadata import build_tags


MUSIC_INFO = {
    "id": "abc12345678",
    "title": "Artist - Song (Official Video)",
    "track": "Song",
    "artist": "Artist",
    "album": "The Album",
    "release_year": 2019,
    "uploader": "ArtistVEVO",
    "webpage_url": "https://www.youtube.com/watch?v=abc12345678",
}

PLAIN_INFO = {
    "id": "xyz98765432",
    "title": "Some Talk",
    "uploader": "A Channel",
    "upload_date": "20230415",
    "webpage_url": "https://www.youtube.com/watch?v=xyz98765432",
}


def test_music_fields_are_preferred_over_the_video_title() -> None:
    tags = build_tags(MUSIC_INFO, playlist_title="My List", track_number=3, track_total=10)
    assert tags.title == "Song"          # 'track', not the noisy video title
    assert tags.artist == "Artist"
    assert tags.album == "The Album"     # real album beats the playlist name
    assert tags.album_artist == "Artist"
    assert tags.date == "2019"
    assert tags.track_number == 3
    assert tags.track_total == 10


def test_playlist_title_is_the_album_fallback() -> None:
    tags = build_tags(PLAIN_INFO, playlist_title="My List", track_number=1)
    assert tags.album == "My List"
    assert tags.title == "Some Talk"
    assert tags.artist == "A Channel"    # uploader is the artist fallback
    assert tags.date == "2023-04-15"     # upload date when no release year


def test_identity_fields_are_recorded() -> None:
    tags = build_tags(MUSIC_INFO)
    assert tags.extra["youtube_id"] == "abc12345678"
    assert tags.extra["url"].endswith("abc12345678")
    assert tags.comment == MUSIC_INFO["webpage_url"]


def test_missing_metadata_does_not_crash() -> None:
    tags = build_tags({})
    assert tags.title == "Unknown Title"
    assert tags.artist is None
    assert tags.date is None
    assert tags.as_dict()["title"] == "Unknown Title"


def test_as_dict_drops_empty_values() -> None:
    data = build_tags({"id": "x", "title": "T"}).as_dict()
    assert "genre" not in data
    assert data["title"] == "T"


def test_whitespace_is_normalized() -> None:
    tags = build_tags({"title": "  Noisy   \n Title  ", "id": "i"})
    assert tags.title == "Noisy Title"


def test_implausible_release_year_is_ignored() -> None:
    tags = build_tags({"release_year": 0, "upload_date": "20200101", "id": "i"})
    assert tags.date == "2020-01-01"
