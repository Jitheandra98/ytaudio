"""Argument parsing, table rendering and non-network CLI paths."""

from __future__ import annotations

import json

import pytest

from ytaudio.cli import build_parser, collect_cli_values, main, render_table
from ytaudio.config import build_settings


def parse(*argv):
    return build_parser().parse_args(list(argv))


def settings_for(*argv, config=None):
    return build_settings(config or {}, collect_cli_values(parse(*argv)))


def test_defaults_are_source_mode() -> None:
    assert settings_for("URL").format == "source"
    assert settings_for("URL").container == "auto"


def test_documented_usage_examples_all_parse() -> None:
    examples = [
        ("URL",),
        ("URL", "--output", "/tmp/Music"),
        ("URL", "--format", "source"),
        ("URL", "--format", "mp3", "--bitrate", "320k"),
        ("URL", "--format", "m4a"),
        ("URL", "--embed-thumbnail"),
        ("URL", "--cookies-from-browser", "chrome"),
        ("URL", "--start", "20", "--end", "50"),
        ("URL", "--retry-failed"),
        ("URL", "--dry-run"),
        ("URL", "--inspect"),
    ]
    for example in examples:
        assert parse(*example).url == "URL"


def test_flags_reach_settings() -> None:
    s = settings_for("URL", "--format", "mp3", "--bitrate", "192k", "--embed-thumbnail",
                     "--cookies-from-browser", "firefox", "--limit-rate", "2M")
    assert (s.format, s.bitrate, s.embed_thumbnail) == ("mp3", "192k", True)
    assert (s.cookies_browser, s.limit_rate) == ("firefox", "2M")


def test_unset_flags_do_not_override_config() -> None:
    s = settings_for("URL", config={"format": "flac", "embed_thumbnail": True})
    assert s.format == "flac" and s.embed_thumbnail is True


def test_negative_flags_work() -> None:
    assert settings_for("URL", "--no-embed-metadata").embed_metadata is False
    assert settings_for("URL", "--no-verify").verify is False
    assert settings_for("URL", "--no-reconcile").reconcile is False


def test_invalid_format_is_rejected_by_the_parser() -> None:
    with pytest.raises(SystemExit):
        parse("URL", "--format", "aiff")


def test_range_and_selection_flags() -> None:
    args = parse("URL", "--start", "20", "--end", "50", "--no-playlist", "--retry-failed")
    assert (args.start, args.end, args.no_playlist, args.retry_failed) == (20, 50, True, True)


def test_start_after_end_is_rejected(capsys) -> None:
    assert main(["URL", "--start", "50", "--end", "20"]) == 1
    assert "--start" in capsys.readouterr().err


def test_no_url_prints_help(capsys) -> None:
    assert main([]) == 1
    assert "usage: ytaudio" in capsys.readouterr().out


def test_version_flag(capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert "ytaudio" in capsys.readouterr().out


def test_doctor_runs_and_reports_the_toolchain(capsys) -> None:
    code = main(["doctor"])
    out = capsys.readouterr().out
    for label in ("Python", "yt-dlp", "FFmpeg", "ffprobe", "Architecture",
                  "Output directory", "Config file"):
        assert label in out
    assert code in (0, 1)


def test_doctor_flag_matches_the_subcommand(capsys) -> None:
    main(["--doctor"])
    assert "diagnostics" in capsys.readouterr().out


def test_write_config_creates_a_loadable_file(tmp_path, capsys) -> None:
    path = tmp_path / "config.toml"
    assert main(["--config", str(path), "--write-config"]) == 0
    assert path.exists()
    # Refuses to clobber an existing config.
    assert main(["--config", str(path), "--write-config"]) == 1
    assert "already exists" in capsys.readouterr().err


def test_help_explains_the_quality_philosophy(capsys) -> None:
    with pytest.raises(SystemExit):
        main(["--help"])
    out = capsys.readouterr().out
    assert "cannot recreate information" in out


def test_render_table_aligns_and_includes_all_rows() -> None:
    rows = [{"a": "1", "b": "longvalue"}, {"a": "22222", "b": "x"}]
    text = render_table(rows, [("a", "A"), ("b", "B")])
    lines = text.splitlines()
    assert len(lines) == 4              # header, rule, two rows
    assert len({len(line.rstrip()) > 0 for line in lines}) == 1
    assert "longvalue" in text


def test_render_table_handles_no_rows() -> None:
    assert render_table([], [("a", "A")]) == "(no rows)"


def test_dry_run_reflects_the_real_selection(tmp_path, capsys) -> None:
    """A dry run that ignores filters would be worse than useless."""
    from ytaudio.cli import cmd_dry_run
    from ytaudio.config import build_settings
    from ytaudio.deps import detect_toolchain
    from ytaudio.downloader import Downloader, Entry, Target

    entries = [
        Entry(position=1, video_id="a", title="short clip", url="u1", duration=20.0),
        Entry(position=2, video_id="b", title="real song", url="u2", duration=200.0),
        Entry(position=3, video_id="c", title="also a song", url="u3", duration=180.0),
    ]
    target = Target(url="u", is_playlist=True, playlist_title="Uploads",
                    playlist_id="P", entries=entries)
    downloader = Downloader(
        build_settings({}, {"output": str(tmp_path), "min_duration": 90}),
        detect_toolchain(),
    )
    cmd_dry_run(downloader, target, None, None, sample=0)
    out = capsys.readouterr().out
    assert "Entries in list  : 3" in out
    assert "Selected         : 2" in out       # the 20s clip is filtered out
    assert "short clip" not in out
