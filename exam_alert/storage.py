"""SQLite storage: seen notices, alert delivery state, source health, outbox."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable

from .models import Notice, group_key, utc_now

SCHEMA_VERSION = 3

# Alert status of a notice row:
#   baseline  recorded silently on a source's first check; never alerted
#   pending   new, waiting to be sent to Telegram
#   sent      included in a message Telegram confirmed
#   merged    same title as a notice that was already sent or baselined, so it
#             is tracked here but never alerted again (e.g. a national notice
#             that one more region posted later; its region is added to the
#             existing Telegram message by an edit, if that is still allowed)
#   legacy    reported on the console before Telegram existed (phase 1)
STATUSES = ("baseline", "pending", "sent", "merged", "legacy")

_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS notices (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    hash        TEXT    NOT NULL UNIQUE,   -- sha256(normalised title + url)
    source      TEXT    NOT NULL,
    title       TEXT    NOT NULL,
    url         TEXT    NOT NULL,
    seen_at     TEXT    NOT NULL,          -- ISO-8601 UTC, first time we saw it
    is_baseline INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_notices_source ON notices(source);

CREATE TABLE IF NOT EXISTS sources (
    name             TEXT PRIMARY KEY,
    baseline_done    INTEGER NOT NULL DEFAULT 0,
    last_checked_at  TEXT,
    last_status      TEXT,
    last_error       TEXT
);
"""

_MIGRATE_TO_V2 = """
ALTER TABLE notices ADD COLUMN category   TEXT;
ALTER TABLE notices ADD COLUMN group_key  TEXT;
ALTER TABLE notices ADD COLUMN status     TEXT NOT NULL DEFAULT 'pending';
ALTER TABLE notices ADD COLUMN alerted_at TEXT;
ALTER TABLE notices ADD COLUMN message_id INTEGER;
UPDATE notices SET status = CASE WHEN is_baseline = 1 THEN 'baseline' ELSE 'legacy' END;
CREATE INDEX IF NOT EXISTS idx_notices_status ON notices(status);
CREATE INDEX IF NOT EXISTS idx_notices_group  ON notices(group_key);

ALTER TABLE sources ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0;
ALTER TABLE sources ADD COLUMN failing_since        TEXT;
ALTER TABLE sources ADD COLUMN health_alert_sent    INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS checks (            -- one row per check, for the daily heartbeat
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL,
    checked_at  TEXT NOT NULL,
    ok          INTEGER NOT NULL,
    on_page     INTEGER NOT NULL DEFAULT 0,
    new_count   INTEGER NOT NULL DEFAULT 0,
    error       TEXT
);
CREATE INDEX IF NOT EXISTS idx_checks_time ON checks(checked_at);

CREATE TABLE IF NOT EXISTS outbox (            -- health/heartbeat messages waiting to be sent
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,   -- source_down | source_recovered | heartbeat
    source      TEXT,
    detail      TEXT,
    created_at  TEXT NOT NULL,
    wait_for_cycle INTEGER NOT NULL DEFAULT 1, -- 1 = batch with the rest of this check cycle
    sent_at     TEXT,
    message_id  INTEGER
);
"""


_MIGRATE_TO_V3 = """
CREATE TABLE IF NOT EXISTS alert_messages (    -- one row per Telegram message that carries notices
    message_id      INTEGER PRIMARY KEY,
    header          TEXT NOT NULL,             -- first line, kept as sent
    group_keys      TEXT NOT NULL,             -- JSON list of the notice titles (group keys) in it
    sent_at         TEXT NOT NULL,
    last_text       TEXT NOT NULL,             -- what the message says now (after the last good edit)
    last_edit_at    TEXT,                      -- last edit attempt, good or failed
    next_edit_after TEXT,                      -- set after a rate limit
    edit_count      INTEGER NOT NULL DEFAULT 0,
    closed          INTEGER NOT NULL DEFAULT 0,  -- 1 = never edit again (permanent failure)
    last_error      TEXT
);
CREATE INDEX IF NOT EXISTS idx_alert_messages_sent ON alert_messages(sent_at)
"""


@dataclass
class AlertMessage:
    message_id: int
    header: str
    group_keys: list[str]
    sent_at: datetime
    last_text: str
    last_edit_at: datetime | None
    next_edit_after: datetime | None
    edit_count: int


@dataclass
class StoredNotice:
    id: int
    source: str
    title: str
    url: str
    category: str | None
    group_key: str
    seen_at: datetime
    status: str
    message_id: int | None = None
    alerted_at: datetime | None = None


@dataclass
class OutboxItem:
    id: int
    kind: str
    source: str | None
    detail: str | None
    created_at: datetime
    wait_for_cycle: bool


@dataclass
class HealthChange:
    failures_before: int
    failures_now: int
    alert_sent: bool          # a "source down" warning is outstanding
    failing_since: datetime | None


class NoticeStore:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # The scheduler runs jobs one at a time, but not on the thread that
        # opened the connection.
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._migrate()

    def _migrate(self) -> None:
        self.conn.executescript(_SCHEMA_V1)
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version < 2:
            with self.conn:
                for stmt in _MIGRATE_TO_V2.split(";"):
                    if stmt.strip():
                        self.conn.execute(stmt)
                rows = self.conn.execute("SELECT id, title FROM notices").fetchall()
                self.conn.executemany("UPDATE notices SET group_key = ? WHERE id = ?",
                                      [(group_key(r["title"]), r["id"]) for r in rows])
                self.conn.execute("PRAGMA user_version = 2")
            version = 2
        if version < 3:
            with self.conn:
                for stmt in _MIGRATE_TO_V3.split(";"):
                    if stmt.strip():
                        self.conn.execute(stmt)
                self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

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
        status = "baseline" if is_baseline else "pending"
        with self.conn:
            for n in notices:
                cur = self.conn.execute(
                    "INSERT OR IGNORE INTO notices (hash, source, title, url, seen_at, is_baseline,"
                    " category, group_key, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (n.hash, n.source, n.title, n.url, n.seen_at.isoformat(), int(is_baseline),
                     n.category, n.group_key, status),
                )
                if cur.rowcount == 1:
                    new.append(n)
        return new

    def has(self, notice: Notice) -> bool:
        row = self.conn.execute("SELECT 1 FROM notices WHERE hash = ?", (notice.hash,)).fetchone()
        return row is not None

    def count(self, source: str | None = None, status: str | None = None) -> int:
        sql, args = "SELECT COUNT(*) FROM notices WHERE 1=1", []
        if source is not None:
            sql, args = sql + " AND source = ?", args + [source]
        if status is not None:
            sql, args = sql + " AND status = ?", args + [status]
        return self.conn.execute(sql, args).fetchone()[0]

    def pending_notices(self) -> list[StoredNotice]:
        rows = self.conn.execute(
            "SELECT * FROM notices WHERE status = 'pending' ORDER BY seen_at, id").fetchall()
        return [_stored(r) for r in rows]

    def known_group_keys(self, keys: Iterable[str]) -> set[str]:
        """Which of these titles were already sent/baselined (anything but pending)?"""
        keys = list(set(keys))
        found: set[str] = set()
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            marks = ",".join("?" * len(chunk))
            found |= {r[0] for r in self.conn.execute(
                f"SELECT DISTINCT group_key FROM notices WHERE status != 'pending' "
                f"AND group_key IN ({marks})", chunk)}
        return found

    def set_status(self, ids: Iterable[int], status: str, message_id: int | None = None,
                   when: datetime | None = None) -> None:
        assert status in STATUSES
        ids = list(ids)
        when_s = (when or utc_now()).isoformat() if status == "sent" else None
        with self.conn:
            self.conn.executemany(
                "UPDATE notices SET status = ?, alerted_at = ?, message_id = ? WHERE id = ?",
                [(status, when_s, message_id, i) for i in ids])

    def _rows_with_keys(self, keys: Iterable[str], where: str, args: list) -> list[StoredNotice]:
        keys = list(set(keys))
        rows: list[StoredNotice] = []
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            marks = ",".join("?" * len(chunk))
            rows += [_stored(r) for r in self.conn.execute(
                f"SELECT * FROM notices WHERE group_key IN ({marks}) AND {where} ORDER BY seen_at, id",
                chunk + args)]
        return rows

    def rows_for_message(self, message_id: int, keys: Iterable[str]) -> list[StoredNotice]:
        """The rows shown in one alert message: the ones it was sent for plus regions added by edits."""
        return self._rows_with_keys(keys, "status IN ('sent', 'merged') AND message_id = ?", [message_id])

    def recorded_rows(self, keys: Iterable[str]) -> list[StoredNotice]:
        """Every row with one of these titles that is no longer pending (sent, merged, baseline...)."""
        return self._rows_with_keys(keys, "status != 'pending'", [])

    def other_titles_with_url(self, source: str, url: str, exclude_id: int) -> list[str]:
        """Titles of other lines on the same page that use exactly this link."""
        return [r[0] for r in self.conn.execute(
            "SELECT title FROM notices WHERE source = ? AND url = ? AND id != ?", (source, url, exclude_id))]

    # --- Telegram messages that carry notices -----------------------------

    def record_alert_message(self, message_id: int, header: str, group_keys: list[str], text: str,
                             notice_ids: Iterable[int], when: datetime | None = None) -> None:
        """After Telegram confirmed a message: mark its rows sent and remember it for edits.

        One transaction, so a notice is never "sent" without its message (or the reverse).
        """
        when_s = (when or utc_now()).isoformat()
        with self.conn:
            self.conn.executemany(
                "UPDATE notices SET status = 'sent', alerted_at = ?, message_id = ? WHERE id = ?",
                [(when_s, message_id, i) for i in notice_ids])
            self.conn.execute(
                "INSERT OR REPLACE INTO alert_messages (message_id, header, group_keys, sent_at, last_text) "
                "VALUES (?, ?, ?, ?, ?)", (message_id, header, json.dumps(group_keys), when_s, text))

    def editable_alert_messages(self, sent_after: datetime) -> list[AlertMessage]:
        rows = self.conn.execute(
            "SELECT * FROM alert_messages WHERE closed = 0 AND sent_at > ? ORDER BY sent_at",
            (sent_after.isoformat(),)).fetchall()
        dt = lambda v: datetime.fromisoformat(v) if v else None
        return [AlertMessage(message_id=r["message_id"], header=r["header"],
                             group_keys=json.loads(r["group_keys"]), sent_at=dt(r["sent_at"]),
                             last_text=r["last_text"], last_edit_at=dt(r["last_edit_at"]),
                             next_edit_after=dt(r["next_edit_after"]), edit_count=r["edit_count"])
                for r in rows]

    def record_edit(self, message_id: int, ok: bool, when: datetime, text: str | None = None,
                    error: str | None = None, close: bool = False,
                    next_edit_after: datetime | None = None) -> None:
        with self.conn:
            if ok:
                self.conn.execute(
                    "UPDATE alert_messages SET last_text = ?, last_edit_at = ?, edit_count = edit_count + 1, "
                    "next_edit_after = NULL, last_error = NULL WHERE message_id = ?",
                    (text, when.isoformat(), message_id))
            else:
                self.conn.execute(
                    "UPDATE alert_messages SET last_edit_at = ?, last_error = ?, closed = ?, "
                    "next_edit_after = ? WHERE message_id = ?",
                    (when.isoformat(), error, int(close),
                     next_edit_after.isoformat() if next_edit_after else None, message_id))

    # --- per-source state ------------------------------------------------

    def is_baselined(self, source: str) -> bool:
        row = self.conn.execute("SELECT baseline_done FROM sources WHERE name = ?", (source,)).fetchone()
        return bool(row and row["baseline_done"])

    def mark_baselined(self, source: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO sources (name, baseline_done) VALUES (?, 1) "
                "ON CONFLICT(name) DO UPDATE SET baseline_done = 1", (source,))

    def record_check(self, source: str, ok: bool, error: str | None = None,
                     when: datetime | None = None, on_page: int = 0, new_count: int = 0) -> HealthChange:
        """Store a check's outcome and update the consecutive-failure counter."""
        when = when or utc_now()
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO sources (name) VALUES (?)", (source,))
            row = self.conn.execute(
                "SELECT consecutive_failures, failing_since, health_alert_sent FROM sources WHERE name = ?",
                (source,)).fetchone()
            before = row["consecutive_failures"]
            now_failures = 0 if ok else before + 1
            failing_since = None if ok else (row["failing_since"] or when.isoformat())
            self.conn.execute(
                "UPDATE sources SET last_checked_at = ?, last_status = ?, last_error = ?, "
                "consecutive_failures = ?, failing_since = ? WHERE name = ?",
                (when.isoformat(), "ok" if ok else "error", error, now_failures, failing_since, source))
            self.conn.execute(
                "INSERT INTO checks (source, checked_at, ok, on_page, new_count, error) VALUES (?, ?, ?, ?, ?, ?)",
                (source, when.isoformat(), int(ok), on_page, new_count, error))
        return HealthChange(
            failures_before=before, failures_now=now_failures,
            alert_sent=bool(row["health_alert_sent"]),
            failing_since=datetime.fromisoformat(failing_since) if failing_since else
            (datetime.fromisoformat(row["failing_since"]) if row["failing_since"] else None))

    def set_health_alert(self, source: str, sent: bool) -> None:
        with self.conn:
            self.conn.execute("UPDATE sources SET health_alert_sent = ? WHERE name = ?", (int(sent), source))

    def last_checked(self, source: str) -> datetime | None:
        row = self.conn.execute("SELECT last_checked_at FROM sources WHERE name = ?", (source,)).fetchone()
        if row and row["last_checked_at"]:
            return datetime.fromisoformat(row["last_checked_at"])
        return None

    def failing_sources(self) -> list[str]:
        return [r[0] for r in self.conn.execute(
            "SELECT name FROM sources WHERE consecutive_failures > 0 ORDER BY name")]

    # --- outbox (health + heartbeat messages) ----------------------------

    def enqueue(self, kind: str, source: str | None = None, detail: str | None = None,
                wait_for_cycle: bool = True, when: datetime | None = None) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO outbox (kind, source, detail, created_at, wait_for_cycle) VALUES (?, ?, ?, ?, ?)",
                (kind, source, detail, (when or utc_now()).isoformat(), int(wait_for_cycle)))

    def cancel_unsent(self, kind: str, source: str) -> int:
        """Delete not-yet-sent outbox messages of this kind for a source."""
        with self.conn:
            cur = self.conn.execute(
                "DELETE FROM outbox WHERE kind = ? AND source = ? AND sent_at IS NULL", (kind, source))
        return cur.rowcount

    def pending_outbox(self) -> list[OutboxItem]:
        rows = self.conn.execute("SELECT * FROM outbox WHERE sent_at IS NULL ORDER BY id").fetchall()
        return [OutboxItem(id=r["id"], kind=r["kind"], source=r["source"], detail=r["detail"],
                           created_at=datetime.fromisoformat(r["created_at"]),
                           wait_for_cycle=bool(r["wait_for_cycle"])) for r in rows]

    def last_heartbeat_at(self) -> datetime | None:
        row = self.conn.execute("SELECT MAX(created_at) FROM outbox WHERE kind = 'heartbeat'").fetchone()
        return datetime.fromisoformat(row[0]) if row and row[0] else None

    def mark_outbox_sent(self, ids: Iterable[int], message_id: int | None) -> None:
        when = utc_now().isoformat()
        with self.conn:
            self.conn.executemany("UPDATE outbox SET sent_at = ?, message_id = ? WHERE id = ?",
                                  [(when, message_id, i) for i in ids])

    # --- stats for the heartbeat -----------------------------------------

    def stats_since(self, since: datetime) -> dict[str, int]:
        s = since.isoformat()
        checks = self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(ok), 0) FROM checks WHERE checked_at >= ?", (s,)).fetchone()
        found = self.conn.execute(
            "SELECT COUNT(DISTINCT group_key) FROM notices WHERE seen_at >= ? "
            "AND status IN ('pending', 'sent')", (s,)).fetchone()[0]
        alerted = self.conn.execute(
            "SELECT COUNT(DISTINCT group_key) FROM notices WHERE alerted_at >= ? AND status = 'sent'",
            (s,)).fetchone()[0]
        return {"checks": checks[0], "checks_ok": checks[1], "checks_failed": checks[0] - checks[1],
                "notices_found": found, "notices_alerted": alerted}

    def prune_checks(self, keep_days: int = 30) -> None:
        cutoff = (utc_now() - timedelta(days=keep_days)).isoformat()
        with self.conn:
            self.conn.execute("DELETE FROM checks WHERE checked_at < ?", (cutoff,))
            self.conn.execute("DELETE FROM outbox WHERE sent_at IS NOT NULL AND sent_at < ?", (cutoff,))
            self.conn.execute("DELETE FROM alert_messages WHERE sent_at < ?", (cutoff,))


def _stored(r: sqlite3.Row) -> StoredNotice:
    return StoredNotice(id=r["id"], source=r["source"], title=r["title"], url=r["url"],
                        category=r["category"], group_key=r["group_key"] or group_key(r["title"]),
                        seen_at=datetime.fromisoformat(r["seen_at"]), status=r["status"],
                        message_id=r["message_id"],
                        alerted_at=datetime.fromisoformat(r["alerted_at"]) if r["alerted_at"] else None)
