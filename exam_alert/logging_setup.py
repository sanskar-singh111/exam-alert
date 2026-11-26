"""Logging: rotating UTF-8 file in logs/app.log plus a short console format."""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path


def setup_logging(log_dir: Path, verbose: bool = False, quiet: bool = False) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)

    # Windows consoles/redirects may not be UTF-8; never crash on Hindi text.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    for h in list(root.handlers):
        root.removeHandler(h)

    file_handler = RotatingFileHandler(
        log_dir / "app.log", maxBytes=1_000_000, backupCount=5, encoding="utf-8"
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)s: %(message)s"))

    console = logging.StreamHandler(sys.stderr)
    console.setLevel(logging.DEBUG if verbose else logging.WARNING if quiet else logging.INFO)
    console.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))

    root.addHandler(file_handler)
    root.addHandler(console)
    # Quiet chatty libraries.
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    for name in ("apscheduler.executors.default", "apscheduler.scheduler"):
        lg = logging.getLogger(name)
        if not any(isinstance(f, SleepNoiseFilter) for f in lg.filters):
            lg.addFilter(SleepNoiseFilter())


class SleepNoiseFilter(logging.Filter):
    """APScheduler warns for every job that was due while the computer slept.

    "Run time of job ... was missed by" is dropped (the scheduler logs one
    "Resumed after N min" line instead). "maximum number of running instances
    reached" after a wake is lowered to INFO, so it stays in app.log but not in
    launchd.err.log.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno != logging.WARNING:
            return True
        message = record.getMessage()
        if "was missed by" in message:
            return False
        if "maximum number of running instances reached" in message:
            record.levelno, record.levelname = logging.INFO, "INFO"
        return True


class RedactFilter(logging.Filter):
    """Replaces a secret (the bot token) everywhere in a log record."""

    def __init__(self, secret: str):
        super().__init__()
        self.secret = secret

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if record.exc_info:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
            record.exc_info = None
        if record.exc_text:
            record.exc_text = record.exc_text.replace(self.secret, "***")
        record.msg, record.args = message.replace(self.secret, "***"), None
        return True


def redact_secret(secret: str) -> None:
    if not secret:
        return
    for handler in logging.getLogger().handlers:
        handler.addFilter(RedactFilter(secret))
