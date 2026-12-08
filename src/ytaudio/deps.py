"""Discovery and health-checking of external dependencies."""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import __version__

# <project>/src/ytaudio/deps.py -> <project>
PROJECT_ROOT = Path(__file__).resolve().parents[2]
VENDOR_BIN = PROJECT_ROOT / "vendor" / "bin"


#: JavaScript runtimes yt-dlp can use to solve YouTube's player challenges,
#: in the order we prefer them. Without one, some formats are unavailable.
#: Minimums mirror yt_dlp.utils._jsruntime; an older build is rejected rather
#: than handed over, because yt-dlp would silently ignore it.
JS_RUNTIMES: tuple[tuple[str, str, tuple[int, ...]], ...] = (
    ("deno", "deno", (2, 3, 0)),
    ("node", "node", (22, 0, 0)),
    ("bun", "bun", (1, 2, 11)),
    ("qjs", "quickjs", (2023, 12, 9)),
)


class DependencyError(RuntimeError):
    """Raised when a required external tool is missing or unusable."""


def _executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _find_tool(name: str, explicit: str | None = None) -> Path | None:
    """Locate a tool: explicit path -> env override -> vendored -> PATH."""
    if explicit:
        candidate = Path(explicit).expanduser()
        if _executable(candidate):
            return candidate.resolve()
        found = shutil.which(explicit)
        if found:
            return Path(found).resolve()
        raise DependencyError(f"{name}: configured path is not executable: {explicit}")

    env_override = os.environ.get(f"YTAUDIO_{name.upper()}")
    if env_override:
        candidate = Path(env_override).expanduser()
        if _executable(candidate):
            return candidate.resolve()

    vendor_dir = Path(os.environ.get("YTAUDIO_VENDOR_DIR") or VENDOR_BIN)
    vendored = vendor_dir / name
    if _executable(vendored):
        return vendored.resolve()

    found = shutil.which(name)
    return Path(found).resolve() if found else None


def _tool_version(path: Path) -> str | None:
    try:
        proc = subprocess.run(
            [str(path), "-version"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    line = (proc.stdout or proc.stderr or "").splitlines()
    if not line:
        return None
    parts = line[0].split()
    return parts[2] if len(parts) > 2 else line[0].strip()


def _runtime_version(path: Path) -> tuple[int, ...] | None:
    """Parse the leading numeric version from ``<runtime> --version``."""
    try:
        proc = subprocess.run(
            [str(path), "--version"], capture_output=True, text=True, timeout=20, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = (proc.stdout or "") + (proc.stderr or "")
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", text)
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def find_js_runtime() -> tuple[str, Path, tuple[int, ...] | None] | None:
    """Locate a *supported* JavaScript runtime, preferring Deno.

    Returns ``(yt_dlp_key, path, version)``.  Runtimes older than yt-dlp's
    minimum are skipped: yt-dlp marks them unsupported and ignores them.
    """
    override = os.environ.get("YTAUDIO_JS_RUNTIME")
    if override:
        candidate = Path(override).expanduser()
        if _executable(candidate):
            key = next(
                (k for exe, k, _ in JS_RUNTIMES if exe == candidate.name), candidate.name
            )
            return key, candidate.resolve(), _runtime_version(candidate)

    for exe, key, minimum in JS_RUNTIMES:
        found = _find_tool(exe)
        if not found:
            continue
        version = _runtime_version(found)
        if version is not None and version < minimum:
            continue
        return key, found, version
    return None


@dataclass(slots=True)
class Toolchain:
    """Resolved paths and versions for the external tools we depend on."""

    ffmpeg: Path | None
    ffprobe: Path | None
    ffmpeg_version: str | None
    ffprobe_version: str | None
    ytdlp_version: str | None
    ytdlp_error: str | None
    js_runtime: str | None = None
    js_runtime_path: Path | None = None
    js_runtime_version: str | None = None

    @property
    def js_runtimes_option(self) -> dict[str, dict[str, str]] | None:
        """The ``js_runtimes`` value to hand yt-dlp, or ``None`` if we found none."""
        if not self.js_runtime or not self.js_runtime_path:
            return None
        return {self.js_runtime: {"path": str(self.js_runtime_path)}}

    @property
    def ffmpeg_dir(self) -> str | None:
        """Directory handed to yt-dlp's ``ffmpeg_location``."""
        return str(self.ffmpeg.parent) if self.ffmpeg else None

    def require_ffmpeg(self, reason: str) -> Path:
        if not self.ffmpeg:
            raise DependencyError(
                f"FFmpeg is required for {reason} but was not found.\n"
                f"{install_hint()}"
            )
        return self.ffmpeg

    def require_ffprobe(self, reason: str) -> Path:
        if not self.ffprobe:
            raise DependencyError(
                f"ffprobe is required for {reason} but was not found.\n"
                f"{install_hint()}"
            )
        return self.ffprobe


def detect_toolchain(
    ffmpeg: str | None = None, ffprobe: str | None = None
) -> Toolchain:
    """Resolve FFmpeg/ffprobe/yt-dlp without raising for missing optional tools."""
    ffmpeg_path = _find_tool("ffmpeg", ffmpeg)
    ffprobe_path = _find_tool("ffprobe", ffprobe)

    ytdlp_version: str | None = None
    ytdlp_error: str | None = None
    try:
        import yt_dlp  # noqa: PLC0415  (deliberately lazy)

        ytdlp_version = getattr(yt_dlp.version, "__version__", None) or "unknown"
    except Exception as exc:  # pragma: no cover - only on a broken install
        ytdlp_error = f"{type(exc).__name__}: {exc}"

    js_runtime = find_js_runtime()

    return Toolchain(
        ffmpeg=ffmpeg_path,
        ffprobe=ffprobe_path,
        ffmpeg_version=_tool_version(ffmpeg_path) if ffmpeg_path else None,
        ffprobe_version=_tool_version(ffprobe_path) if ffprobe_path else None,
        ytdlp_version=ytdlp_version,
        ytdlp_error=ytdlp_error,
        js_runtime=js_runtime[0] if js_runtime else None,
        js_runtime_path=js_runtime[1] if js_runtime else None,
        js_runtime_version=(
            ".".join(str(n) for n in js_runtime[2]) if js_runtime and js_runtime[2] else None
        ),
    )


def _certifi_status() -> str:
    """Report the CA bundle, which macOS framework Python does not provide."""
    try:
        import certifi  # noqa: PLC0415

        return f"certifi {getattr(certifi, '__version__', '?')}"
    except Exception:
        import ssl  # noqa: PLC0415

        paths = ssl.get_default_verify_paths()
        if paths.cafile or paths.openssl_cafile:
            return "system trust store"
        return "MISSING (HTTPS requests will fail)"


def install_hint() -> str:
    """Platform-appropriate installation guidance for FFmpeg."""
    system = platform.system()
    if system == "Darwin":
        if shutil.which("brew"):
            return "Install it with:  brew install ffmpeg"
        return (
            "Homebrew was not found. Either install Homebrew from https://brew.sh\n"
            "then run 'brew install ffmpeg', or place static 'ffmpeg' and 'ffprobe'\n"
            f"binaries in {VENDOR_BIN} (this project ships them there by default)."
        )
    if system == "Linux":
        return "Install it with your package manager, e.g.  sudo apt install ffmpeg"
    if system == "Windows":
        return "Install it with:  winget install Gyan.FFmpeg"
    return "Install FFmpeg from https://ffmpeg.org/download.html"


def doctor_report(toolchain: Toolchain, config_path: Path | None, output_dir: Path) -> str:
    """Human-readable diagnostics for ``ytaudio doctor``."""
    from .utils import free_disk_bytes, human_bytes

    ok = "OK"
    missing = "MISSING"

    def line(label: str, value: str) -> str:
        return f"  {label:<22} {value}"

    free = free_disk_bytes(output_dir)
    lines = [
        f"ytaudio {__version__} - diagnostics",
        "",
        "Environment",
        line("OS", f"{platform.system()} {platform.release()} ({platform.mac_ver()[0] or 'n/a'})"),
        line("Architecture", platform.machine()),
        line("Python", f"{platform.python_version()} ({sys.executable})"),
        "",
        "Dependencies",
        line(
            "yt-dlp",
            toolchain.ytdlp_version or f"{missing} ({toolchain.ytdlp_error})",
        ),
        line(
            "FFmpeg",
            f"{toolchain.ffmpeg_version or ok} -> {toolchain.ffmpeg}"
            if toolchain.ffmpeg
            else missing,
        ),
        line(
            "ffprobe",
            f"{toolchain.ffprobe_version or ok} -> {toolchain.ffprobe}"
            if toolchain.ffprobe
            else missing,
        ),
        line(
            "JS runtime",
            f"{toolchain.js_runtime} {toolchain.js_runtime_version or ''} "
            f"-> {toolchain.js_runtime_path}"
            if toolchain.js_runtime
            else "MISSING (some YouTube formats will be unavailable)",
        ),
        line("CA certificates", _certifi_status()),
        "",
        "Configuration",
        line(
            "Config file",
            str(config_path) if config_path and config_path.exists() else "(none - using defaults)",
        ),
        line("Output directory", str(output_dir)),
        line("Free disk space", human_bytes(free)),
        line("Vendored binaries", str(VENDOR_BIN) if VENDOR_BIN.is_dir() else "(none)"),
        "",
        "Updating yt-dlp (YouTube changes often; update when downloads start failing)",
        f"  {sys.executable} -m pip install --upgrade yt-dlp",
        "",
    ]

    problems: list[str] = []
    if not toolchain.ytdlp_version:
        problems.append("yt-dlp is not importable - reinstall the virtual environment.")
    if not toolchain.ffmpeg:
        problems.append(f"FFmpeg is missing. {install_hint()}")
    if not toolchain.ffprobe:
        problems.append(f"ffprobe is missing. {install_hint()}")
    if not toolchain.js_runtime:
        problems.append(
            "No JavaScript runtime found. YouTube needs one to solve player "
            "challenges, and some formats will be missing without it. Install "
            "Deno (https://deno.com) or Node.js and it will be picked up "
            "automatically."
        )
    if free is not None and free < 2 * 1024**3:
        problems.append(
            f"Low free disk space ({human_bytes(free)}). Large playlists may fail."
        )

    if problems:
        lines.append("Warnings")
        lines.extend(f"  ! {p}" for p in problems)
    else:
        lines.append("All checks passed.")
    return "\n".join(lines)
