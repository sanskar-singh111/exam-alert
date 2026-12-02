"""Facts about the running service for the owner's /status: version, uptime, backups, disk."""

from __future__ import annotations

import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from . import PROJECT_ROOT


def code_version(root: Path = PROJECT_ROOT) -> str:
    """The git commit the app runs, e.g. '9d2485b (30 Nov 2026)', or 'unknown'.

    Read once at start: a deploy restarts the app, so it can't change while running.
    """
    try:
        out = subprocess.run(["git", "-C", str(root), "log", "-1", "--format=%h %cd", "--date=format:%d %b %Y"],
                             capture_output=True, text=True, timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            commit, _, day = out.stdout.strip().partition(" ")
            return f"{commit} ({day.lstrip('0')})" if day else commit
    except (OSError, subprocess.SubprocessError):
        pass
    return _version_from_git_files(root / ".git") or "unknown"


def _version_from_git_files(git: Path) -> str | None:
    """Fallback without the git program: follow .git/HEAD to the commit hash."""
    try:
        head = (git / "HEAD").read_text().strip()
        if not head.startswith("ref: "):
            return head[:7] or None
        ref = head[5:]
        loose = git / ref
        if loose.exists():
            return loose.read_text().strip()[:7] or None
        for line in (git / "packed-refs").read_text().splitlines():
            if line.endswith(" " + ref):
                return line.split()[0][:7]
    except OSError:
        pass
    return None


def machine_uptime() -> timedelta | None:
    """How long the computer has been up (Linux only)."""
    try:
        return timedelta(seconds=float(Path("/proc/uptime").read_text().split()[0]))
    except (OSError, ValueError, IndexError):
        return None


def fmt_duration(d: timedelta) -> str:
    """e.g. '2 d 3 h', '3 h 5 min', '42 min'."""
    minutes = int(d.total_seconds() // 60)
    days, rest = divmod(minutes, 24 * 60)
    hours, minutes = divmod(rest, 60)
    if days:
        return f"{days} d {hours} h"
    if hours:
        return f"{hours} h {minutes} min"
    return f"{minutes} min"


def fmt_size(n: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} bytes"


def latest_backup(backup_dir: Path) -> tuple[str, int, datetime] | None:
    """(file name, size, modified time) of the newest daily backup. Names sort by date."""
    try:
        files = sorted(backup_dir.glob("notices-*.db.gz"))
    except OSError:
        return None
    if not files:
        return None
    st = files[-1].stat()
    return files[-1].name, st.st_size, datetime.fromtimestamp(st.st_mtime).astimezone()


def disk_free(path: Path) -> tuple[int, int] | None:
    """(free bytes, total bytes) of the disk holding `path`."""
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return usage.free, usage.total
