"""Optional TOML configuration. The tool works with no config file at all."""

from __future__ import annotations

import os
import tomllib
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

OUTPUT_MODES = ("source", "opus", "m4a", "mp3", "flac", "wav")
CONTAINER_MODES = ("auto", "original")
MP3_BITRATES = ("320k", "256k", "192k", "160k", "128k", "V0", "V2")

#: Modes that necessarily re-encode a lossy YouTube source.
TRANSCODING_MODES = {"mp3", "flac", "wav"}


@dataclass(slots=True)
class Settings:
    """Effective settings after merging defaults, config file and CLI flags."""

    output: str = str(Path.home() / "Music" / "ytaudio")
    format: str = "source"
    container: str = "auto"
    bitrate: str = "320k"
    embed_thumbnail: bool = False
    embed_metadata: bool = True
    write_thumbnail: bool = False
    write_info_json: bool = False
    write_description: bool = False
    cookies_browser: str | None = None
    cookies_file: str | None = None
    retries: int = 10
    fragment_retries: int = 10
    concurrent_fragments: int = 4
    socket_timeout: int = 30
    sleep_interval: float = 0.0
    limit_rate: str | None = None
    min_duration: int = 0
    ascii_filenames: bool = False
    verify: bool = True
    reconcile: bool = True
    ffmpeg: str | None = None
    ffprobe: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def config_path(explicit: str | None = None) -> Path:
    """Resolve the configuration file location without requiring it to exist."""
    if explicit:
        return Path(explicit).expanduser()
    env = os.environ.get("YTAUDIO_CONFIG")
    if env:
        return Path(env).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base).expanduser() / "ytaudio" / "config.toml"


class ConfigError(ValueError):
    """Raised for a malformed or invalid configuration file."""


_VALID_KEYS = {f.name for f in fields(Settings)}
# Friendly aliases so the documented names in the README also work.
_ALIASES = {
    "default_output": "output",
    "default_format": "format",
    "retry_count": "retries",
    "default_bitrate": "bitrate",
}


def load_config(explicit: str | None = None) -> tuple[dict[str, Any], Path, list[str]]:
    """Load config values.

    Returns ``(values, path, warnings)``.  A missing file is not an error.
    """
    path = config_path(explicit)
    warnings: list[str] = []
    if not path.is_file():
        return {}, path, warnings

    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Could not read config {path}: {exc}") from exc

    # Accept both a flat table and a [ytaudio] section.
    if isinstance(raw.get("ytaudio"), dict):
        raw = {**{k: v for k, v in raw.items() if k != "ytaudio"}, **raw["ytaudio"]}

    values: dict[str, Any] = {}
    for key, value in raw.items():
        name = _ALIASES.get(key, key)
        if name not in _VALID_KEYS:
            warnings.append(f"Unknown config key ignored: {key!r}")
            continue
        values[name] = value

    return values, path, warnings


def build_settings(
    config_values: dict[str, Any], cli_values: dict[str, Any]
) -> Settings:
    """Merge defaults < config file < CLI. ``None`` CLI values do not override."""
    settings = Settings()
    for source in (config_values, cli_values):
        for key, value in source.items():
            if value is None or key not in _VALID_KEYS:
                continue
            setattr(settings, key, value)

    settings.output = str(Path(settings.output).expanduser())
    if settings.format not in OUTPUT_MODES:
        raise ConfigError(
            f"Unknown format {settings.format!r}. Choose one of: {', '.join(OUTPUT_MODES)}"
        )
    if settings.container not in CONTAINER_MODES:
        raise ConfigError(
            f"Unknown container mode {settings.container!r}. "
            f"Choose one of: {', '.join(CONTAINER_MODES)}"
        )
    settings.concurrent_fragments = max(1, min(16, int(settings.concurrent_fragments)))
    settings.retries = max(0, int(settings.retries))
    settings.fragment_retries = max(0, int(settings.fragment_retries))
    settings.socket_timeout = max(5, int(settings.socket_timeout))
    settings.sleep_interval = max(0.0, float(settings.sleep_interval))
    settings.min_duration = max(0, int(settings.min_duration))
    return settings


SAMPLE_CONFIG = """\
# ytaudio configuration - every key is optional.
# CLI flags always override what is written here.

output          = "~/Music/ytaudio"
format          = "source"   # source | opus | m4a | mp3 | flac | wav
container       = "auto"     # auto = lossless remux to a native container
bitrate         = "320k"     # only used when format = "mp3"
embed_metadata  = true
embed_thumbnail = false
verify          = true       # ffprobe-verify every finished file
# min_duration  = 90         # skip Shorts/clips shorter than this many seconds

# cookies_browser = "chrome" # chrome | firefox | safari | edge | brave | ...
# limit_rate      = "2M"
# retries         = 10
# concurrent_fragments = 4
"""
