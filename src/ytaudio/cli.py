"""Command-line interface for ytaudio."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Sequence

from . import __version__
from .config import (
    CONTAINER_MODES,
    MP3_BITRATES,
    OUTPUT_MODES,
    SAMPLE_CONFIG,
    ConfigError,
    Settings,
    build_settings,
    config_path,
    load_config,
)
from .deps import DependencyError, detect_toolchain, doctor_report
from .downloader import Downloader, Target, parse_cookies_browser
from .formats import estimated_size, format_table_rows, parse_formats, select_best_audio
from .logging_setup import setup_logging
from .naming import build_track_stem, index_width
from .reporting import STATUS_FAILED, STATUS_UNAVAILABLE
from .utils import human_bytes, human_duration, normalize_text

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_PARTIAL = 3
EXIT_INTERRUPTED = 130

QUALITY_NOTE = (
    "YouTube serves compressed (lossy) audio. Converting it to FLAC/WAV or to a "
    "higher nominal bitrate cannot recreate information removed during that "
    "compression. Source mode therefore preserves the best stream YouTube "
    "provides, without re-encoding."
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ytaudio",
        description=(
            "Extract the highest-quality audio YouTube actually serves, for single "
            "videos and playlists you are authorized to download."
        ),
        epilog=(
            "Examples:\n"
            '  ytaudio "https://www.youtube.com/playlist?list=PL..."\n'
            '  ytaudio "https://youtu.be/VIDEO" --format mp3 --bitrate 320k\n'
            '  ytaudio "PLAYLIST_URL" --inspect\n'
            "  ytaudio doctor\n\n"
            f"{QUALITY_NOTE}"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "url",
        nargs="?",
        help="YouTube video or playlist URL (or the literal word 'doctor').",
    )
    parser.add_argument("--version", action="version", version=f"ytaudio {__version__}")

    out = parser.add_argument_group("output")
    out.add_argument("-o", "--output", help="Root output directory.")
    out.add_argument(
        "-f", "--format", choices=OUTPUT_MODES, dest="format",
        help="Output mode (default: source - no re-encoding).",
    )
    out.add_argument(
        "--container", choices=CONTAINER_MODES,
        help="source mode only: 'auto' losslessly remuxes webm/opus to .opus; "
             "'original' keeps exactly what YouTube delivered.",
    )
    out.add_argument(
        "--bitrate", metavar="RATE",
        help=f"MP3 bitrate, e.g. {', '.join(MP3_BITRATES)} (only used with --format mp3).",
    )
    out.add_argument("--ascii-filenames", action="store_true", default=None,
                     help="Transliterate filenames to ASCII (Unicode is preserved by default).")

    meta = parser.add_argument_group("metadata and artwork")
    meta.add_argument("--embed-thumbnail", action="store_true", default=None,
                      help="Embed cover art into the audio file.")
    meta.add_argument("--no-embed-thumbnail", action="store_false", dest="embed_thumbnail",
                      help=argparse.SUPPRESS)
    meta.add_argument("--embed-metadata", action="store_true", default=None,
                      help="Write title/artist/album/track tags (on by default).")
    meta.add_argument("--no-embed-metadata", action="store_false", dest="embed_metadata",
                      help="Do not write any tags.")
    meta.add_argument("--write-thumbnail", action="store_true", default=None,
                      help="Also keep the artwork as a separate image file.")
    meta.add_argument("--write-info-json", action="store_true", default=None,
                      help="Keep yt-dlp's full metadata JSON per track.")
    meta.add_argument("--write-description", action="store_true", default=None,
                      help="Keep each video's description as a .description file.")

    sel = parser.add_argument_group("selection")
    sel.add_argument("--start", type=int, metavar="N", help="First playlist position (1-based, inclusive).")
    sel.add_argument("--end", type=int, metavar="N", help="Last playlist position (inclusive).")
    sel.add_argument("--no-playlist", action="store_true",
                     help="For a watch URL that also carries a list=, download only the video.")
    sel.add_argument("--min-duration", type=int, dest="min_duration", metavar="SECONDS",
                     help="Skip entries shorter than this. Use 90 on artist "
                          "'uploads' playlists to drop Shorts and promo clips.")
    sel.add_argument("--retry-failed", action="store_true",
                     help="Retry only the tracks recorded in failed-downloads.json.")

    modes = parser.add_argument_group("modes")
    modes.add_argument("--inspect", action="store_true",
                       help="List available audio formats and the recommended pick; download nothing.")
    modes.add_argument("--dry-run", action="store_true",
                       help="Show the plan (folder, filenames, format decisions) without downloading.")
    modes.add_argument("--doctor", action="store_true", help="Run diagnostics and exit.")
    modes.add_argument("--write-config", action="store_true",
                       help="Write a starter config file and exit.")

    net = parser.add_argument_group("network and authentication")
    net.add_argument("--cookies-from-browser", dest="cookies_browser", metavar="BROWSER",
                     help="Use cookies from a signed-in browser (chrome, firefox, safari, edge, brave, ...).")
    net.add_argument("--cookies-file", dest="cookies_file", metavar="PATH",
                     help="Use a Netscape-format cookie file.")
    net.add_argument("--retries", type=int, metavar="N", help="Retries per download (default 10).")
    net.add_argument("--concurrent-fragments", type=int, dest="concurrent_fragments", metavar="N",
                     help="Parallel fragment downloads within one track (default 4).")
    net.add_argument("--limit-rate", dest="limit_rate", metavar="RATE",
                     help="Cap the download rate, e.g. 2M or 500K.")
    net.add_argument("--sleep", type=float, dest="sleep_interval", metavar="SECONDS",
                     help="Pause between tracks; raise this if YouTube rate-limits you.")

    misc = parser.add_argument_group("misc")
    misc.add_argument("--config", metavar="PATH", help="Use a specific config file.")
    misc.add_argument("--no-verify", action="store_false", dest="verify", default=None,
                      help="Skip the ffprobe check on finished files.")
    misc.add_argument("--no-reconcile", action="store_false", dest="reconcile", default=None,
                      help="Do not re-download archived tracks whose files are missing.")
    misc.add_argument("--ffmpeg", help="Path to a specific ffmpeg binary.")
    misc.add_argument("--ffprobe", help="Path to a specific ffprobe binary.")
    misc.add_argument("-v", "--verbose", action="store_true", help="Verbose logging.")
    misc.add_argument("-q", "--quiet", action="store_true", help="Only warnings and errors.")
    return parser


def render_table(rows: Sequence[dict[str, str]], columns: Sequence[tuple[str, str]]) -> str:
    """Render a simple fixed-width table. ``columns`` is (key, header)."""
    if not rows:
        return "(no rows)"
    widths = {
        key: max(len(header), *(len(str(row.get(key, ""))) for row in rows))
        for key, header in columns
    }
    header = "  ".join(f"{header:<{widths[key]}}" for key, header in columns)
    rule = "  ".join("-" * widths[key] for key, _ in columns)
    body = "\n".join(
        "  ".join(f"{str(row.get(key, '')):<{widths[key]}}" for key, _ in columns)
        for row in rows
    )
    return f"{header}\n{rule}\n{body}"


def cmd_inspect(downloader: Downloader, target: Target) -> int:
    """Print the audio formats YouTube offers, plus our recommendation."""
    entries = target.entries
    if target.is_playlist:
        print(f"Playlist: {target.playlist_title or '(untitled)'}  ({target.total} entries)")
        print("Inspecting the first available entry; other entries may differ.\n")
        entries = [e for e in entries if e.available][:1]
    if not entries:
        print("Nothing to inspect: no available entries.")
        return EXIT_ERROR

    entry = entries[0]
    info = downloader.extract_video(entry.url)
    duration = info.get("duration")
    formats = parse_formats(info.get("formats") or [])
    best, ranked = select_best_audio(formats)

    print(f"Video   : {normalize_text(info.get('title') or '(untitled)')}")
    print(f"ID      : {info.get('id')}")
    print(f"Duration: {human_duration(duration)}")
    print()

    if not ranked:
        print("No audio streams were reported for this video.")
        return EXIT_ERROR

    columns = [
        ("id", "ID"), ("ext", "EXT"), ("codec", "CODEC"), ("bitrate", "BITRATE"),
        ("asr", "SAMPLE RATE"), ("ch", "CH"), ("container", "CONTAINER"),
        ("size", "EST. SIZE"), ("note", "NOTES"),
    ]
    print("Audio-only formats (best first)")
    print(render_table(format_table_rows(ranked, duration), columns))
    print()

    if best is None:
        return EXIT_ERROR

    print("RECOMMENDED BEST SOURCE AUDIO")
    print(f"  Format ID   : {best.format_id}")
    print(f"  Codec       : {best.acodec} ({best.family})")
    print(f"  Bitrate     : {f'{best.best_bitrate:.0f} kbps' if best.best_bitrate else 'not reported'}")
    print(f"  Sample rate : {f'{best.asr} Hz' if best.asr else 'not reported'}")
    print(f"  Channels    : {best.channels if best.channels else 'not reported'}")
    print(f"  Container   : {best.ext}")
    print(f"  Est. size   : {human_bytes(estimated_size(best, duration))}")
    if best.is_drc:
        print("  Note        : this is a dynamic-range-compressed variant (no non-DRC stream offered)")
    print()

    settings = downloader.settings
    if settings.format == "source":
        target_container = (
            best.native_container() if settings.container == "auto" else best.ext
        )
        action = (
            "kept as-is"
            if target_container == best.ext
            else f"losslessly remuxed to .{target_container} (stream copy, no re-encode)"
        )
        print(f"With --format source this stream would be {action}.")
    else:
        print(f"With --format {settings.format} this stream would be converted; "
              "run without --inspect to see the exact warning.")
    print(f"\n{QUALITY_NOTE}")
    return EXIT_OK


def cmd_dry_run(
    downloader: Downloader, target: Target, start: int | None, end: int | None, sample: int = 3
) -> int:
    """Show the download plan without fetching any audio."""
    settings = downloader.settings
    media_dir, meta_dir, _log_dir = downloader.plan_directories(target)
    # Use the downloader's own selection so the dry run reflects exactly what a
    # real run would fetch (range limits, --min-duration, everything).
    entries = downloader._select_entries(target, start, end, False, meta_dir)

    width = index_width(target.total)
    print("DRY RUN - nothing will be downloaded\n")
    print(f"Source URL       : {target.url}")
    print(f"Playlist         : {target.playlist_title or '(single video)'}")
    print(f"Entries in list  : {target.total}")
    print(f"Selected         : {len(entries)}")
    print(f"Output directory : {media_dir}")
    print(f"Bookkeeping in   : {meta_dir}")
    print(f"Quality policy   : --format {settings.format}"
          + (f" --container {settings.container}" if settings.format == "source" else "")
          + (f" --bitrate {settings.bitrate}" if settings.format == "mp3" else ""))
    print(f"Metadata / cover : embed_metadata={settings.embed_metadata}, "
          f"embed_thumbnail={settings.embed_thumbnail}")
    print(f"Verification     : {'ffprobe after each track' if settings.verify else 'disabled'}")
    print()

    if not entries:
        print("No entries selected.")
        return EXIT_OK

    unavailable = [e for e in entries if not e.available]
    rows = []
    for entry in entries:
        stem = build_track_stem(
            entry.position if target.is_playlist else None,
            entry.title or "(title unknown)",
            None,
            width=width,
            ascii_only=settings.ascii_filenames,
        )
        rows.append({
            "idx": str(entry.position),
            "id": entry.video_id or "-",
            "name": f"{stem}.<ext>" if entry.available else "(skipped)",
            "state": "ok" if entry.available else (entry.reason or "unavailable"),
        })

    print("Planned files (extension is decided per track from the chosen stream)")
    print(render_table(rows, [("idx", "#"), ("id", "VIDEO ID"), ("name", "FILENAME"), ("state", "STATE")]))
    print()
    if unavailable:
        print(f"{len(unavailable)} entry/entries are already unavailable and would be skipped.\n")

    probes = [e for e in entries if e.available][:sample]
    if probes:
        print(f"Format decisions (sampled from the first {len(probes)} available entry/entries)")
        sample_rows = []
        for entry in probes:
            try:
                info = downloader.extract_video(entry.url)
            except Exception as exc:
                sample_rows.append({"idx": str(entry.position), "pick": "extraction failed",
                                    "detail": str(exc).splitlines()[0][:80]})
                continue
            best, _ = select_best_audio(parse_formats(info.get("formats") or []))
            if best is None:
                sample_rows.append({"idx": str(entry.position), "pick": "-", "detail": "no audio stream"})
                continue
            out_ext = (
                best.native_container() if settings.format == "source" and settings.container == "auto"
                else best.ext if settings.format == "source"
                else settings.format
            )
            sample_rows.append({
                "idx": str(entry.position),
                "pick": f"{best.format_id} {best.acodec} "
                        f"{f'{best.best_bitrate:.0f}k' if best.best_bitrate else '?k'}",
                "detail": f"-> .{out_ext} "
                          + ("(stream copy)" if settings.format == "source"
                             or (settings.format == "opus" and best.family == "opus")
                             or (settings.format == "m4a" and best.family in ("aac", "mp4a"))
                             else "(re-encoded)"),
            })
        print(render_table(sample_rows, [("idx", "#"), ("pick", "SELECTED STREAM"), ("detail", "OUTPUT")]))
        print()

    print(QUALITY_NOTE)
    return EXIT_OK


def collect_cli_values(args: argparse.Namespace) -> dict[str, Any]:
    """CLI flags that were actually supplied (``None`` means 'not given')."""
    keys = (
        "output", "format", "container", "bitrate", "embed_thumbnail", "embed_metadata",
        "write_thumbnail", "write_info_json", "write_description", "cookies_browser",
        "cookies_file", "retries", "concurrent_fragments", "limit_rate", "sleep_interval",
        "min_duration",
        "ascii_filenames", "verify", "reconcile", "ffmpeg", "ffprobe",
    )
    return {key: getattr(args, key, None) for key in keys}


def run_doctor(settings: Settings, cfg_path: Path, args: argparse.Namespace) -> int:
    toolchain = detect_toolchain(args.ffmpeg, args.ffprobe)
    print(doctor_report(toolchain, cfg_path, Path(settings.output).expanduser()))
    return EXIT_OK if (toolchain.ffmpeg and toolchain.ffprobe and toolchain.ytdlp_version) else EXIT_ERROR


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    wants_doctor = args.doctor or (args.url or "").strip().lower() == "doctor"

    try:
        config_values, cfg_path, warnings = load_config(args.config)
        settings = build_settings(config_values, collect_cli_values(args))
    except ConfigError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return EXIT_ERROR

    log = setup_logging(verbose=args.verbose, quiet=args.quiet)
    for warning in warnings:
        log.warning("%s", warning)

    if args.write_config:
        path = config_path(args.config)
        if path.exists():
            print(f"[ERROR] {path} already exists; not overwriting.", file=sys.stderr)
            return EXIT_ERROR
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(SAMPLE_CONFIG, encoding="utf-8")
        print(f"Wrote starter config to {path}")
        return EXIT_OK

    if wants_doctor:
        return run_doctor(settings, cfg_path, args)

    if not args.url:
        parser.print_help()
        return EXIT_ERROR

    if args.start is not None and args.end is not None and args.start > args.end:
        log.error("--start (%d) is after --end (%d).", args.start, args.end)
        return EXIT_ERROR

    try:
        toolchain = detect_toolchain(settings.ffmpeg, settings.ffprobe)
    except DependencyError as exc:
        log.error("%s", exc)
        return EXIT_ERROR

    if not toolchain.ytdlp_version:
        log.error("yt-dlp is not available: %s", toolchain.ytdlp_error)
        return EXIT_ERROR
    if settings.format != "source" and not toolchain.ffmpeg:
        log.error("--format %s requires FFmpeg. Run 'ytaudio doctor' for guidance.", settings.format)
        return EXIT_ERROR
    if not toolchain.ffmpeg:
        log.warning("FFmpeg not found: keeping original containers and skipping cover art.")
    if settings.verify and not toolchain.ffprobe:
        log.warning("ffprobe not found: output verification is disabled for this run.")

    if settings.cookies_browser:
        try:
            browser, profile, _keyring, _container = parse_cookies_browser(
                settings.cookies_browser
            )
        except ValueError as exc:
            log.error("%s", exc)
            return EXIT_ERROR
        log.info(
            "Using cookies from %s (%s profile). If YouTube reports rotated "
            "cookies, quit the browser fully and rerun.",
            browser, profile or "default",
        )

    downloader = Downloader(settings, toolchain)

    try:
        target = downloader.resolve_target(args.url, no_playlist=args.no_playlist)
    except KeyboardInterrupt:
        log.warning("Interrupted.")
        return EXIT_INTERRUPTED
    except Exception as exc:
        log.error("Could not read %s: %s", args.url, str(exc).splitlines()[0])
        return EXIT_ERROR

    if target.is_playlist and not args.no_playlist and "watch?v=" in args.url:
        log.info(
            "This URL points at a video inside a playlist; downloading the whole "
            "playlist (%d entries). Use --no-playlist for just the one video.",
            target.total,
        )

    try:
        if args.inspect:
            return cmd_inspect(downloader, target)
        if args.dry_run:
            return cmd_dry_run(downloader, target, args.start, args.end)
    except KeyboardInterrupt:
        log.warning("Interrupted.")
        return EXIT_INTERRUPTED
    except Exception as exc:
        log.error("%s", str(exc).splitlines()[0])
        return EXIT_ERROR

    # Real run: attach the file log inside the run's own bookkeeping folder.
    _media_dir, _meta_dir, log_dir = downloader.plan_directories(target)
    downloader.log = log = setup_logging(log_dir, verbose=args.verbose, quiet=args.quiet)

    removed = Downloader.cleanup_broken_temp(_media_dir)
    if removed:
        log.info("Removed %d empty temporary file(s).", removed)

    log.info(
        "%s | %d entr%s | mode=%s -> %s",
        target.playlist_title or "single video",
        target.total,
        "y" if target.total == 1 else "ies",
        settings.format,
        _media_dir,
    )

    try:
        summary, report = downloader.run(
            target, start=args.start, end=args.end, retry_failed=args.retry_failed
        )
    except KeyboardInterrupt:
        log.warning("Interrupted - completed tracks are kept and the run can be resumed.")
        return EXIT_INTERRUPTED
    except DependencyError as exc:
        log.error("%s", exc)
        return EXIT_ERROR

    print(summary.render())
    transcoded = sum(1 for r in report.records if r.transcoded)
    if transcoded:
        print(f"\n  {transcoded} track(s) were re-encoded. {QUALITY_NOTE}")

    failed = summary.failed + summary.unavailable
    if failed:
        print(f"\n  Retry the failures with:\n    ytaudio \"{target.url}\" --retry-failed")
        return EXIT_PARTIAL
    return EXIT_OK


def entrypoint() -> None:
    try:
        sys.exit(main())
    except KeyboardInterrupt:  # pragma: no cover
        sys.exit(EXIT_INTERRUPTED)


if __name__ == "__main__":  # pragma: no cover
    entrypoint()
