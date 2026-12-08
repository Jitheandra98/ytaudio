"""Console and file logging with secret redaction."""

from __future__ import annotations

import logging
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOGGER_NAME = "ytaudio"
LOG_DIR_NAME = "logs"
LOG_FILE_NAME = "download.log"

#: Patterns whose *values* must never reach the terminal or the log file.
_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Header-shaped secrets run to the end of the line and may carry a scheme
    # word ('Bearer <token>'), so redact the whole value, not one token.
    (re.compile(r"(?i)\b((?:set-)?cookie2?|(?:proxy-)?authorization)\s*[:=].*"),
     r"\1: [redacted]"),
    # Individual credential-shaped key/value pairs.
    (re.compile(
        r"(?i)\b(x-goog-authuser|sapisid|hsid|ssid|apisid|sid|psid|login_info"
        r"|__secure-[\w-]+|access_token|refresh_token|id_token|api[_-]?key"
        r"|password|passwd|token)\s*[:=]\s*[^\s,;]+"),
     r"\1=[redacted]"),
)


class RedactingFilter(logging.Filter):
    """Scrub credential-shaped values from every record before it is emitted."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - defensive
            return True
        cleaned = message
        for pattern, replacement in _REDACTIONS:
            cleaned = pattern.sub(replacement, cleaned)
        if cleaned != message:
            record.msg = cleaned
            record.args = ()
        return True


class _ConsoleFormatter(logging.Formatter):
    """Compact, level-prefixed console output."""

    PREFIX = {
        logging.DEBUG: "DEBUG",
        logging.INFO: "INFO ",
        logging.WARNING: "WARN ",
        logging.ERROR: "ERROR",
        logging.CRITICAL: "FATAL",
    }

    def format(self, record: logging.LogRecord) -> str:
        prefix = self.PREFIX.get(record.levelno, "INFO ")
        message = record.getMessage()
        if record.exc_info:
            message = f"{message}\n{self.formatException(record.exc_info)}"
        return "\n".join(
            f"[{prefix}] {line}" if line.strip() else line
            for line in message.splitlines()
        ) or f"[{prefix}]"


def setup_logging(
    log_dir: Path | None = None,
    *,
    verbose: bool = False,
    quiet: bool = False,
) -> logging.Logger:
    """Configure the ``ytaudio`` logger. Safe to call more than once."""
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    console_level = logging.DEBUG if verbose else logging.WARNING if quiet else logging.INFO
    console = logging.StreamHandler(stream=sys.stderr)
    console.setLevel(console_level)
    console.setFormatter(_ConsoleFormatter())
    console.addFilter(RedactingFilter())
    logger.addHandler(console)

    if log_dir is not None:
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                log_dir / LOG_FILE_NAME,
                maxBytes=5 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
            file_handler.setLevel(logging.DEBUG)
            file_handler.setFormatter(
                logging.Formatter(
                    "%(asctime)s %(levelname)-8s %(message)s", "%Y-%m-%d %H:%M:%S"
                )
            )
            file_handler.addFilter(RedactingFilter())
            logger.addHandler(file_handler)
        except OSError as exc:
            logger.warning("Could not open log file in %s: %s", log_dir, exc)

    return logger


def get_logger() -> logging.Logger:
    return logging.getLogger(LOGGER_NAME)


class YtdlpLogBridge:
    """Adapter that routes yt-dlp's own messages into our logger.

    Identical warnings are collapsed: yt-dlp can emit the same message once per
    cookie or per fragment, which buries everything useful in the scrollback.
    """

    #: How many copies of one warning to print before suppressing the rest.
    REPEAT_LIMIT = 3

    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger
        self._seen: dict[str, int] = {}

    @staticmethod
    def _signature(text: str) -> str:
        """Collapse digits so 'fragment 1/2/3' variants count as one warning."""
        return re.sub(r"\d+", "N", text)[:200]

    def debug(self, msg: str) -> None:
        # yt-dlp routes normal '[download] ...' output through debug().
        text = str(msg)
        if text.startswith("[debug] "):
            self._logger.debug(text[8:])
        else:
            self._logger.debug(text)

    def info(self, msg: str) -> None:
        self._logger.debug(str(msg))

    def warning(self, msg: str) -> None:
        text = str(msg).removeprefix("WARNING: ").strip()
        key = self._signature(text)
        count = self._seen[key] = self._seen.get(key, 0) + 1

        if count <= self.REPEAT_LIMIT:
            self._logger.warning("yt-dlp: %s", text)
        elif count == self.REPEAT_LIMIT + 1:
            self._logger.warning(
                "yt-dlp: further identical warnings suppressed (%s...)", text[:70]
            )
        else:
            self._logger.debug("yt-dlp (repeat %d): %s", count, text)

    def suppressed_counts(self) -> dict[str, int]:
        """Warnings that repeated past the limit, for an end-of-run note."""
        return {
            key: count
            for key, count in self._seen.items()
            if count > self.REPEAT_LIMIT
        }

    def error(self, msg: str) -> None:
        self._logger.debug("yt-dlp: %s", str(msg).removeprefix("ERROR: "))
