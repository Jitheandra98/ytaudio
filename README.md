# ytaudio

Extract the **highest-quality audio YouTube actually serves** from single videos
and playlists you are authorized to download — without pretending that a
conversion can improve it.

> YouTube generally serves compressed audio. Converting that audio to FLAC/WAV
> or a higher nominal bitrate does not recreate information removed during
> compression. Source mode therefore preserves the best stream YouTube provides
> whenever possible.


> **Responsible use.** Download only content you own or are authorised to download, and follow YouTube's Terms
> of Service and copyright law where you live. This tool does not bypass DRM: protected streams are never selected.

---

## What it does

- Inspects every audio stream a video offers and picks the best one on
  **measured properties** (codec, bitrate, sample rate, channels, language,
  dynamic-range processing) — not on file size.
- **Never re-encodes by default.** Source mode is a stream copy; the compressed
  bitstream that arrives is the bitstream you keep.
- Organizes playlists into a clean, ordered, correctly numbered folder.
- **Resumes** large playlists by YouTube video id, not by filename.
- Survives private, deleted, region-locked and age-restricted entries — one bad
  track never stops a playlist.
- Verifies every finished file with `ffprobe`.
- Writes a structured `download-report.json` and a retryable
  `failed-downloads.json`.

## Requirements

| Component | Purpose | Notes |
|---|---|---|
| Python ≥ 3.11 | runtime | required |
| yt-dlp | all YouTube extraction | installed by pip |
| FFmpeg | remuxing, conversion, artwork | install separately |
| ffprobe | output verification | install separately |
| Deno (or Node ≥ 22) | solves YouTube's player challenges | install separately |
| certifi | CA bundle (macOS framework Python ships none) | installed by pip |

FFmpeg, ffprobe and Deno are discovered in this order: `--ffmpeg`/`--ffprobe`
flag → `YTAUDIO_FFMPEG`/`YTAUDIO_FFPROBE`/`YTAUDIO_JS_RUNTIME` env vars →
`vendor/bin/` → your `PATH`. If you later install Homebrew FFmpeg it is picked
up automatically.

## Installation

```bash
git clone https://github.com/Jitheandra98/ytaudio && cd ytaudio
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
```

FFmpeg, ffprobe and a JavaScript runtime (Deno or Node ≥ 22) must be on your `PATH`
or in `vendor/bin/`; they are not included in this repository.

## Quick start

Download a whole playlist at maximum source quality:

```bash
ytaudio "https://www.youtube.com/playlist?list=PLxxxxxxxxxxxx"
```

Files land in `~/Music/ytaudio/<Playlist Name>/` unless you pass `--output`.

## Playlist examples

```bash
ytaudio "PLAYLIST_URL" --output ~/Music
```

```bash
ytaudio "PLAYLIST_URL" --start 20 --end 50
```

```bash
ytaudio "PLAYLIST_URL" --embed-thumbnail
```

```bash
ytaudio "PLAYLIST_URL" --dry-run
```

## Single-video examples

```bash
ytaudio "https://youtu.be/VIDEO_ID"
```

A URL like `watch?v=VIDEO&list=PLAYLIST` downloads the **whole playlist** (yt-dlp's
behaviour). To fetch only that one video:

```bash
ytaudio "https://www.youtube.com/watch?v=VIDEO&list=PLAYLIST" --no-playlist
```

## Quality explanation

### How the best stream is chosen

Only audio-only streams are considered (a video stream would just be discarded).
They are then ranked by:

1. **Original language** over dubbed audio tracks.
2. **Non-DRC** over YouTube's dynamic-range-compressed duplicate (`251-drc`).
   The compressed duplicate has the same bitrate but less dynamic range.
3. **Codec-weighted bitrate**, so codecs can be compared fairly. Opus is
   weighted ×1.5 against AAC — a widely used listening-test rule of thumb, not a
   measurement. In practice: Opus 160 k beats AAC 128 k; YouTube Music's AAC
   256 k beats Opus 160 k.
4. **Raw bitrate**, then yt-dlp's own quality signals, then codec, sample rate
   and known size.

DRM-protected streams are never selected.

### SOURCE vs MP3 / M4A / FLAC

| `--format` | What happens | Lossless step? |
|---|---|---|
| `source` *(default)* | Best stream kept as-is. WebM/Opus is **remuxed** to `.opus` (`--container auto`), an AAC stream stays `.m4a`. | Yes — stream copy |
| `opus` | Stream copy if the source is Opus; otherwise a lossy→lossy re-encode (warned). | Usually |
| `m4a` | Stream copy if the source is AAC; otherwise a lossy→lossy re-encode (warned). | Usually |
| `mp3` | **Always re-encodes.** `--bitrate 320k`, `256k`, `192k`, or `V0`/`V2` for VBR. | No |
| `flac` | Lossless container around already-lossy audio. For editing, not fidelity. | No gain |
| `wav` | Same as FLAC, uncompressed. For DAW workflows. | No gain |

`320 kbps MP3` made from a 128 kbps AAC source is **not** better than that
source — it is the same information in a larger, additionally-degraded file.
FLAC and WAV preserve the *decoded* audio perfectly but cannot recover anything
YouTube's encoder already discarded. Sample rate and channel count are never
increased to make the numbers look better.

### About the default remux

`--container auto` converts WebM/Opus to `.opus` by copying the compressed
stream — verified bit-for-bit identical (same packet count, same per-packet
hashes, same total bytes). It exists because `.webm` cannot carry standard tags
or cover art.

The one side effect: WebM and Ogg signal Opus encoder pre-skip differently, so
the remuxed file may decode ~13 ms of encoder priming at the very start. If you
want the delivered bytes untouched, use:

```bash
ytaudio "PLAYLIST_URL" --container original
```

## Output layout

```
~/Music/ytaudio/
└── Playlist Name/
    ├── 001 - Artist - Title.opus
    ├── 002 - Artist - Title.opus
    ├── playlist-info.json
    ├── download-report.json
    ├── failed-downloads.json      (only when something failed)
    ├── downloaded.txt             (resume archive)
    └── logs/download.log
```

Numbering widens automatically (`001` … `0001` for playlists of 1000+).
Filenames keep Unicode but are valid on macOS, Linux and Windows; use
`--ascii-filenames` to transliterate. Two different videos never overwrite each
other, even with identical titles.

For **single videos** the audio goes straight into `--output` and the
bookkeeping lives in a hidden `.ytaudio/` subfolder, so a plain music folder
stays clean.

## Resume behaviour

Identity is the **YouTube video id**, recorded in `downloaded.txt`. Re-running
the same command:

- skips tracks already completed,
- downloads newly added playlist items,
- tolerates reordering (numbering follows the current playlist order),
- resumes interrupted `.part` files instead of restarting them,
- re-downloads a track whose file you deleted, because the archive is
  reconciled against `download-report.json` (disable with `--no-reconcile`).

```bash
ytaudio "PLAYLIST_URL"
```

Retry only the failures:

```bash
ytaudio "PLAYLIST_URL" --retry-failed
```

`--retry-failed` retries only transient failures. Permanently unavailable
videos (private, deleted, geo-blocked) are not retried.

## Authentication / cookies

For age-restricted, members-only or private content **you are permitted to
access**, use your signed-in browser session:

```bash
ytaudio "PLAYLIST_URL" --cookies-from-browser chrome
```

Supported: `chrome`, `firefox`, `safari`, `edge`, `brave`, `chromium`, `opera`,
`vivaldi`, `whale`. A `--cookies-file` (Netscape format) also works. No password
is ever requested, and cookie values are redacted from the terminal and the log
file.

### Pick a specific browser profile

The bare browser name uses its **default** profile. To target another, use
yt-dlp's `BROWSER[+KEYRING][:PROFILE][::CONTAINER]` syntax:

```bash
ytaudio "PLAYLIST_URL" --cookies-from-browser "chrome:Profile 4"
```

Chrome's profile directory names (`Default`, `Profile 3`, ...) are not the names
shown in its UI. To list which account each one holds:

```bash
python3 -c "import json,pathlib;c=json.loads((pathlib.Path.home()/'Library/Application Support/Google/Chrome/Local State').read_text())['profile']['info_cache'];[print(f'{k:12} {v.get(\"user_name\")}') for k,v in sorted(c.items())]"
```

### Cookies keep getting rejected as "rotated"

YouTube rotates session cookies while a browser is actively using them, which
invalidates any copy exported mid-session. The reliable fix is to sign into
YouTube in a **browser profile you do not browse with**, and point ytaudio at
that profile. Quitting the browser entirely before running also helps.

## Troubleshooting

**`Sign in to confirm you're not a bot`**
YouTube is challenging unauthenticated requests from your network. Use
`--cookies-from-browser`. If your busiest browser profile still fails, try a
profile you rarely browse in — see "Cookies keep getting rejected" above. A
`cookies are no longer valid` warning on its own is not fatal; only the bot-check
error is.

**`No JavaScript runtime` / missing formats**
YouTube needs a JS runtime to solve player challenges. Install Deno or Node ≥ 22 (or place it in
`vendor/bin/`). Check with `ytaudio doctor`.

**`HTTP Error 429 / Too Many Requests`**
Slow down and retry later:

```bash
ytaudio "PLAYLIST_URL" --sleep 5 --concurrent-fragments 1
```

**`certificate verify failed`**
The CA bundle is missing; `certifi` in the venv provides it. `ytaudio doctor`
reports its status.

**Downloads suddenly fail across the board**
YouTube changed something. Update yt-dlp (below) before anything else.

**A track failed mid-playlist**
Nothing else was affected. See `failed-downloads.json` and run `--retry-failed`.

## Concurrency and network behaviour

Fragments *within* one track download in parallel (`--concurrent-fragments`,
default 4). Whole videos are deliberately **not** downloaded in parallel: it
provokes throttling and 429s without meaningfully improving throughput. Retries
(10), fragment retries (10), a 30 s socket timeout, exponential backoff and
`--limit-rate` are all configurable.

## Updating yt-dlp

YouTube changes often, so yt-dlp is intentionally not version-pinned:

```bash
~/youtube-audio-extractor/.venv/bin/python -m pip install --upgrade yt-dlp
```

There is no automatic self-update: an unattended binary replacement is not
something this tool should do behind your back.

## `ytaudio doctor`

```bash
ytaudio doctor
```

Reports OS, architecture, Python, yt-dlp, FFmpeg, ffprobe, the JS runtime, the
CA bundle, your config file, the output directory and free disk space, and
warns about anything missing.

## Configuration

Optional; the tool works fine without it. Create a starter file:

```bash
ytaudio --write-config
```

It is written to `~/.config/ytaudio/config.toml`:

```toml
output          = "~/Music/ytaudio"
format          = "source"
container       = "auto"
bitrate         = "320k"
embed_metadata  = true
embed_thumbnail = false
verify          = true
# cookies_browser = "chrome"
# limit_rate      = "2M"
```

CLI flags always override the config file.

## Development

```bash
cd ytaudio && .venv/bin/python -m pytest
```

The suite covers filename sanitization, playlist numbering, format selection,
metadata mapping, duplicate handling, report generation, config parsing, error
classification, artwork embedding, and full end-to-end playlist runs against a
local HTTP server (download, resume, retry, failure isolation). It also proves
bit-for-bit that source mode does not transcode. No test touches YouTube.

## Uninstall

```bash
pip uninstall ytaudio && rm -rf ytaudio
```

Optionally remove the config and downloaded music:

```bash
rm -rf ~/.config/ytaudio
```

Nothing else on your system was modified: no Homebrew install, no changes to
your Anaconda environment, and no shell configuration edits.

## Legal

Use this only for content you are authorized to download. It implements no DRM
circumvention and no paywall bypassing; it operates on normally accessible
content or content you can reach with your own credentials.

---
© 2026 Jitheandra Subramaniam. All rights reserved. Shared for viewing as part of a portfolio; no licence is granted
for reuse.
