"""SQLite storage: which notices we've already seen, and per-source state."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Iterable

from .models import Notice, utc_now

_SCHEMA = """
CREATE TABLE IF NOT EXISTS notices (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    hash        TEXT    NOT NULL UNIQUE,   -- sha256(normalised title + url)
    source      TEXT    NOT NULL,
    title       TEXT    NOT NULL,
    url         TEXT    NOT NULL,
    seen_at     TEXT    NOT NULL,          -- ISO-8601 UTC, first time we saw it
    is_baseline INTEGER NOT NULL DEFAULT 0 -- 1 = recorded silently on first run
);
CREATE INDEX IF NOT EXISTS idx_notices_source ON notices(source);

CREATE TABLE IF NOT EXISTS sources (
    name             TEXT PRIMARY KEY,
    baseline_done    INTEGER NOT NULL DEFAULT 0,
    last_checked_at  TEXT,
    last_status      TEXT,   -- 'ok' or 'error'
    last_error       TEXT
);
"""


class NoticeStore:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # --- notices ---------------------------------------------------------

    def add_new(self, notices: Iterable[Notice], is_baseline: bool = False) -> list[Notice]:
        """Insert notices we haven't seen before; return only the new ones."""
        new: list[Notice] = []
        with self.conn:  # one transaction
            for n in notices:
                cur = self.conn.execute(
                    "INSERT OR IGNORE INTO notices (hash, source, title, url, seen_at, is_baseline) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (n.hash, n.source, n.title, n.url, n.seen_at.isoformat(), int(is_baseline)),
                )
                if cur.rowcount == 1:
                    new.append(n)
        return new

    def has(self, notice: Notice) -> bool:
        row = self.conn.execute("SELECT 1 FROM notices WHERE hash = ?", (notice.hash,)).fetchone()
        return row is not None

    def count(self, source: str | None = None) -> int:
        if source is None:
            return self.conn.execute("SELECT COUNT(*) FROM notices").fetchone()[0]
        return self.conn.execute("SELECT COUNT(*) FROM notices WHERE source = ?", (source,)).fetchone()[0]

    # --- per-source state ------------------------------------------------

    def is_baselined(self, source: str) -> bool:
        row = self.conn.execute("SELECT baseline_done FROM sources WHERE name = ?", (source,)).fetchone()
        return bool(row and row["baseline_done"])

    def mark_baselined(self, source: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO sources (name, baseline_done) VALUES (?, 1) "
                "ON CONFLICT(name) DO UPDATE SET baseline_done = 1",
                (source,),
            )

    def record_check(self, source: str, ok: bool, error: str | None = None,
                     when: datetime | None = None) -> None:
        when = when or utc_now()
        with self.conn:
            self.conn.execute(
                "INSERT INTO sources (name, last_checked_at, last_status, last_error) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET last_checked_at = excluded.last_checked_at, "
                "last_status = excluded.last_status, last_error = excluded.last_error",
                (source, when.isoformat(), "ok" if ok else "error", error),
            )

    def last_checked(self, source: str) -> datetime | None:
        row = self.conn.execute("SELECT last_checked_at FROM sources WHERE name = ?", (source,)).fetchone()
        if row and row["last_checked_at"]:
            return datetime.fromisoformat(row["last_checked_at"])
        return None
