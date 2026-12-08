"""Report generation, merging across resumed runs, and summaries."""

from __future__ import annotations

import json

from ytaudio.reporting import (
    STATUS_ALREADY,
    STATUS_FAILED,
    STATUS_SUCCESS,
    STATUS_UNAVAILABLE,
    RunReport,
    Summary,
    TrackRecord,
    load_failed_ids,
    load_reported_files,
    read_json,
    write_json_atomic,
)


def make_report(tmp_path, **kwargs):
    return RunReport(
        playlist=kwargs.pop("playlist", "My List"),
        source_url=kwargs.pop("source_url", "https://example.invalid/list"),
        output_dir=tmp_path,
        mode=kwargs.pop("mode", "source"),
        **kwargs,
    )


def success(index, video_id, **kwargs):
    defaults = dict(
        index=index, video_id=video_id, title=f"Track {index}",
        source_url=f"https://youtu.be/{video_id}", status=STATUS_SUCCESS,
        output_file=f"/music/{index:03d}.opus", output_size_bytes=1000 * index,
        selected_format_id="251", source_codec="opus", output_codec="opus",
    )
    defaults.update(kwargs)
    return TrackRecord(**defaults)


def test_report_is_written_and_readable(tmp_path) -> None:
    report = make_report(tmp_path, total_entries=2)
    report.add(success(1, "aaaaaaaaaaa"))
    report.add(TrackRecord(index=2, video_id="bbbbbbbbbbb", title="Gone",
                           source_url="u", status=STATUS_UNAVAILABLE,
                           error="Private video", error_kind="private"))
    path = report.write()

    data = json.loads(path.read_text())
    assert data["playlist"] == "My List"
    assert data["total_entries"] == 2
    assert len(data["tracks"]) == 2
    assert data["tracks"][0]["selected_format_id"] == "251"
    assert data["tracks"][0]["transcoded"] is False


def test_resuming_merges_with_the_previous_report(tmp_path) -> None:
    first = make_report(tmp_path)
    first.add(success(1, "aaaaaaaaaaa"))
    first.write()

    second = make_report(tmp_path)
    second.add(success(2, "bbbbbbbbbbb"))
    second.write()

    tracks = json.loads((tmp_path / "download-report.json").read_text())["tracks"]
    assert [t["video_id"] for t in tracks] == ["aaaaaaaaaaa", "bbbbbbbbbbb"]


def test_rerun_updates_an_existing_track_in_place(tmp_path) -> None:
    first = make_report(tmp_path)
    first.add(TrackRecord(index=1, video_id="aaaaaaaaaaa", title="T", source_url="u",
                          status=STATUS_FAILED, error="network"))
    first.write()

    second = make_report(tmp_path)
    second.add(success(1, "aaaaaaaaaaa"))
    second.write()

    tracks = json.loads((tmp_path / "download-report.json").read_text())["tracks"]
    assert len(tracks) == 1
    assert tracks[0]["status"] == STATUS_SUCCESS


def test_tracks_are_sorted_by_playlist_index(tmp_path) -> None:
    report = make_report(tmp_path)
    report.add(success(3, "ccccccccccc"))
    report.add(success(1, "aaaaaaaaaaa"))
    report.write()
    tracks = json.loads((tmp_path / "download-report.json").read_text())["tracks"]
    assert [t["index"] for t in tracks] == [1, 3]


def test_failures_file_lists_only_retryable_and_permanent_failures(tmp_path) -> None:
    report = make_report(tmp_path)
    report.add(success(1, "aaaaaaaaaaa"))
    report.add(TrackRecord(index=2, video_id="bbbbbbbbbbb", title="B", source_url="u",
                           status=STATUS_FAILED, error="timeout", error_kind="network"))
    report.add(TrackRecord(index=3, video_id="ccccccccccc", title="C", source_url="u",
                           status=STATUS_UNAVAILABLE, error="Private video",
                           error_kind="private"))
    path = report.write_failures()
    data = json.loads(path.read_text())

    assert data["count"] == 2
    assert "--retry-failed" in data["retry_command"]
    # Only the transient failure is worth retrying.
    assert load_failed_ids(tmp_path) == ["bbbbbbbbbbb"]


def test_failures_file_is_removed_when_everything_succeeds(tmp_path) -> None:
    (tmp_path / "failed-downloads.json").write_text("{}")
    report = make_report(tmp_path)
    report.add(success(1, "aaaaaaaaaaa"))
    assert report.write_failures() is None
    assert not (tmp_path / "failed-downloads.json").exists()


def test_reported_files_map_only_covers_successes(tmp_path) -> None:
    report = make_report(tmp_path)
    report.add(success(1, "aaaaaaaaaaa", output_file="/music/001.opus"))
    report.add(TrackRecord(index=2, video_id="bbbbbbbbbbb", title="B", source_url="u",
                           status=STATUS_FAILED))
    report.write()
    assert load_reported_files(tmp_path) == {"aaaaaaaaaaa": "/music/001.opus"}


def test_corrupt_report_is_tolerated(tmp_path) -> None:
    (tmp_path / "download-report.json").write_text("{ not json")
    assert read_json(tmp_path / "download-report.json") is None
    assert load_reported_files(tmp_path) == {}
    assert load_failed_ids(tmp_path) == []
    make_report(tmp_path).write()  # must not raise


def test_atomic_write_leaves_no_temp_files(tmp_path) -> None:
    write_json_atomic(tmp_path / "x.json", {"a": 1})
    assert (tmp_path / "x.json").exists()
    assert not any(p.suffix == ".tmp" for p in tmp_path.iterdir())


def test_summary_counts_and_rendering(tmp_path) -> None:
    records = [
        success(1, "aaaaaaaaaaa", output_size_bytes=1024),
        TrackRecord(index=2, video_id="b", title="B", source_url="u", status=STATUS_ALREADY),
        TrackRecord(index=3, video_id="c", title="C", source_url="u", status=STATUS_FAILED),
        TrackRecord(index=4, video_id="d", title="D", source_url="u", status=STATUS_UNAVAILABLE),
    ]
    summary = Summary.from_records(
        records, playlist="My List", total_entries=4, elapsed=65.0, output_dir=tmp_path
    )
    assert (summary.downloaded, summary.already, summary.failed, summary.unavailable) == (1, 1, 1, 1)
    assert summary.total_bytes == 1024

    text = summary.render()
    for label in ("Playlist", "Total entries", "Downloaded", "Already downloaded",
                  "Unavailable", "Failed", "Skipped", "Total data", "Elapsed",
                  "Output directory"):
        assert label in text
    assert "1:05" in text


def test_resume_record_does_not_erase_the_known_output_file(tmp_path) -> None:
    """A later 'already downloaded' entry must not wipe the earlier details."""
    first = make_report(tmp_path)
    first.add(success(1, "aaaaaaaaaaa", output_file="/music/001.opus"))
    first.write()

    resumed = make_report(tmp_path)
    resumed.add(TrackRecord(index=1, video_id="aaaaaaaaaaa", title="Track 1",
                            source_url="u", status=STATUS_ALREADY))
    resumed.write()

    track = json.loads((tmp_path / "download-report.json").read_text())["tracks"][0]
    assert track["status"] == STATUS_ALREADY
    assert track["output_file"] == "/music/001.opus"      # preserved
    assert track["selected_format_id"] == "251"           # preserved
    # And reconciliation can still find the file it needs to check.
    assert load_reported_files(tmp_path) == {"aaaaaaaaaaa": "/music/001.opus"}
