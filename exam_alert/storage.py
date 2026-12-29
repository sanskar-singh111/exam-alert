"""SQLite storage: seen notices, users, per-chat delivery state, source health, outbox."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable

from .models import Notice, group_key, utc_now
from .subscriptions import Filters

SCHEMA_VERSION = 7

# Status of a notice row (one row = one title + link on one region's page):
#   baseline  recorded silently on a source's first check; never alerted
#   pending   new, not yet handed out to the chats that want it
#   done      handed out: a row in `deliveries` per chat that wants it
#   silent    same title as a notice that existed before we started watching
#             (baseline), so it is tracked but never alerted
#   legacy    reported on the console before Telegram existed (phase 1)
STATUSES = ("baseline", "pending", "done", "silent", "legacy")

# State of a (notice row, chat) pair in `deliveries`:
#   pending   waiting to be sent to that chat
#   sent      included in a message Telegram confirmed for that chat
#   merged    same title as a notice that chat already got; its region is added
#             to that chat's message by an edit (if still allowed), never re-sent
DELIVERY_STATES = ("pending", "sent", "merged")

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

CREATE TABLE IF NOT EXISTS outbox (            -- health/heartbeat messages for the owner
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,   -- source_down | source_recovered | many_failing | many_recovered | heartbeat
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
    header          TEXT NOT NULL,
    group_keys      TEXT NOT NULL,
    sent_at         TEXT NOT NULL,
    last_text       TEXT NOT NULL,
    last_edit_at    TEXT,
    next_edit_after TEXT,
    edit_count      INTEGER NOT NULL DEFAULT 0,
    closed          INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT
);
CREATE INDEX IF NOT EXISTS idx_alert_messages_sent ON alert_messages(sent_at)
"""

# v4: several chats. Telegram message IDs are only unique within one chat, so
# alert_messages is keyed by (chat_id, message_id). Everything sent so far went
# to the owner, so existing history becomes the owner's deliveries.
_MIGRATE_TO_V4 = """
CREATE TABLE users (                           -- one row per person using the bot, nothing else about them
    chat_id     INTEGER PRIMARY KEY,
    filters     TEXT    NOT NULL DEFAULT '{}', -- JSON: all, cens, regions, categories (v6: boards, exams)
    created_at  TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL,              -- last change (also: when they blocked the bot)
    blocked     INTEGER NOT NULL DEFAULT 0     -- 1 = Telegram said 403: they blocked the bot
);

CREATE TABLE deliveries (                      -- one row per (notice row, chat that wants it)
    notice_id     INTEGER NOT NULL REFERENCES notices(id),
    chat_id       INTEGER NOT NULL,
    state         TEXT    NOT NULL,            -- pending | sent | merged
    message_id    INTEGER,                     -- the message it went out in (or was edited into)
    delivered_at  TEXT,                        -- when Telegram confirmed it (sent only)
    PRIMARY KEY (notice_id, chat_id)
);
CREATE INDEX idx_deliveries_chat_state ON deliveries(chat_id, state);
CREATE INDEX idx_deliveries_chat_msg   ON deliveries(chat_id, message_id);

CREATE TABLE bot_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE alert_messages_v4 (
    chat_id         INTEGER NOT NULL,
    message_id      INTEGER NOT NULL,
    header          TEXT NOT NULL,             -- first line, kept as sent
    group_keys      TEXT NOT NULL,             -- JSON list of the notice titles (group keys) in it
    sent_at         TEXT NOT NULL,
    last_text       TEXT NOT NULL,             -- what the message says now (after the last good edit)
    last_edit_at    TEXT,                      -- last edit attempt, good or failed
    next_edit_after TEXT,                      -- set after a rate limit
    edit_count      INTEGER NOT NULL DEFAULT 0,
    closed          INTEGER NOT NULL DEFAULT 0,  -- 1 = never edit again (permanent failure)
    last_error      TEXT,
    PRIMARY KEY (chat_id, message_id)
);
INSERT INTO alert_messages_v4 (chat_id, message_id, header, group_keys, sent_at, last_text, last_edit_at,
                               next_edit_after, edit_count, closed, last_error)
    SELECT :owner, message_id, header, group_keys, sent_at, last_text, last_edit_at,
           next_edit_after, edit_count, closed, last_error FROM alert_messages;
DROP TABLE alert_messages;
ALTER TABLE alert_messages_v4 RENAME TO alert_messages;
CREATE INDEX idx_alert_messages_sent ON alert_messages(sent_at);

INSERT INTO deliveries (notice_id, chat_id, state, message_id, delivered_at)
    SELECT id, :owner, 'sent', message_id, alerted_at FROM notices WHERE status = 'sent';
INSERT INTO deliveries (notice_id, chat_id, state, message_id, delivered_at)
    SELECT id, :owner, 'merged', message_id, NULL FROM notices WHERE status = 'merged' AND message_id IS NOT NULL;
UPDATE notices SET status = 'silent' WHERE status = 'merged' AND message_id IS NULL;
UPDATE notices SET status = 'done' WHERE status IN ('sent', 'merged')
"""

# v5: the owner's /allow and /deny, so access can change without editing .env and restarting.
_MIGRATE_TO_V5 = """
CREATE TABLE IF NOT EXISTS access_list (       -- one row per chat the owner allowed or denied
    chat_id     INTEGER PRIMARY KEY,
    allowed     INTEGER NOT NULL,              -- 1 = /allow; 0 = /deny of a chat .env would let in
    changed_at  TEXT    NOT NULL
)
"""

# v6: exam boards. Everyone who used the bot so far chose RRB notices, so their saved
# filters get "boards": ["rrb"] written in: nobody starts getting another board's
# notices because of an upgrade. Nothing else changes (RRB group keys stay as they are).
def _migrate_users_to_v6(conn: sqlite3.Connection) -> int:
    changed = 0
    for chat_id, text in conn.execute("SELECT chat_id, filters FROM users").fetchall():
        data = json.loads(text or "{}")
        if not isinstance(data.get("boards"), list):
            data["boards"] = ["rrb"]
            conn.execute("UPDATE users SET filters = ? WHERE chat_id = ?",
                         (json.dumps(data, separators=(",", ":")), chat_id))
            changed += 1
    return changed


# v7: one notice per message, in a new layout. Each alert message records the layout it
# was sent in; messages from before (layout 1) keep their text and are never edited
# again, so a deploy never rewrites alerts people already have.
_MIGRATE_TO_V7 = "ALTER TABLE alert_messages ADD COLUMN layout INTEGER NOT NULL DEFAULT 1"


class MigrationError(RuntimeError):
    pass


@dataclass
class AlertMessage:
    chat_id: int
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
    """A notice row. When read for one chat, status/message_id/alerted_at are that chat's delivery."""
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
class User:
    chat_id: int
    filters: Filters
    created_at: datetime
    updated_at: datetime
    blocked: bool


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


def _dt(v: str | None) -> datetime | None:
    return datetime.fromisoformat(v) if v else None


def _utc_iso(dt: datetime) -> str:
    """A time as stored (ISO-8601 UTC), so string comparisons with stored times are correct.

    A time in another zone (e.g. midnight IST) would otherwise compare by its local digits.
    """
    return dt.astimezone(timezone.utc).isoformat()


class NoticeStore:
    def __init__(self, path: Path | str, owner_chat_id: int | None = None):
        """`owner_chat_id` is needed once, to upgrade a database from before per-user alerts."""
        self.path = None if str(path) == ":memory:" else Path(path)   # for /status
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        # The scheduler runs jobs one at a time, but not on the thread that opened
        # the connection. The command poller has its own connection.
        self.conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.owner = owner_chat_id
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
                self.conn.execute("PRAGMA user_version = 3")
            version = 3
        if version < 4:
            history = self.conn.execute(
                "SELECT (SELECT COUNT(*) FROM notices WHERE status IN ('sent', 'merged'))"
                " + (SELECT COUNT(*) FROM alert_messages)").fetchone()[0]
            if history and self.owner is None:
                raise MigrationError("TELEGRAM_CHAT_ID is needed to upgrade the database: "
                                     "its alert history becomes the owner's")
            with self._tx():
                for stmt in _MIGRATE_TO_V4.split(";"):
                    if stmt.strip():
                        self.conn.execute(stmt, {"owner": self.owner} if ":owner" in stmt else {})
                self.conn.execute("PRAGMA user_version = 4")
            version = 4
        if version < 5:
            with self._tx():
                self.conn.execute(_MIGRATE_TO_V5)
                self.conn.execute("PRAGMA user_version = 5")
            version = 5
        if version < 6:
            with self._tx():
                _migrate_users_to_v6(self.conn)
                self.conn.execute("PRAGMA user_version = 6")
            version = 6
        if version < 7:
            with self._tx():
                columns = {r["name"] for r in self.conn.execute("PRAGMA table_info(alert_messages)")}
                if "layout" not in columns:
                    self.conn.execute(_MIGRATE_TO_V7)
                self.conn.execute("PRAGMA user_version = 7")

    @contextmanager
    def _tx(self):
        """One write transaction, taking the write lock up front (two connections share the file)."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.conn.rollback()
            raise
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
        status = "baseline" if is_baseline else "pending"
        with self._tx():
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

    def _keys_query(self, keys: Iterable[str], sql: str, args: list) -> list[sqlite3.Row]:
        """Run `sql` (with a {marks} placeholder for the group keys) in chunks."""
        keys = list(set(keys))
        rows: list[sqlite3.Row] = []
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            rows += self.conn.execute(sql.format(marks=",".join("?" * len(chunk))), chunk + args).fetchall()
        return rows

    def title_status(self, keys: Iterable[str]) -> dict[str, set[str]]:
        """For each title: the statuses of its rows that are no longer pending."""
        out: dict[str, set[str]] = {}
        for r in self._keys_query(keys, "SELECT DISTINCT group_key, status FROM notices "
                                        "WHERE status != 'pending' AND group_key IN ({marks})", []):
            out.setdefault(r[0], set()).add(r[1])
        return out

    def hand_out(self, decide: Callable[[list[StoredNotice], list[User]],
                                        tuple[list[int], dict[int, list[int]]]]) -> tuple[int, int, int]:
        """Resolve every pending row in one transaction.

        `decide(pending_rows, users)` returns (silent row ids, {row id: [chat ids]}).
        Users are read inside the transaction, so a /stop can't slip in between.
        Returns (rows handed out, rows made silent, deliveries created).
        """
        with self._tx():
            rows = [_stored(r) for r in self.conn.execute(
                "SELECT * FROM notices WHERE status = 'pending' ORDER BY seen_at, id")]
            if not rows:
                return 0, 0, 0
            silent, deliver = decide(rows, self._users())
            self.conn.executemany("UPDATE notices SET status = 'silent' WHERE id = ?", [(i,) for i in silent])
            self.conn.executemany("UPDATE notices SET status = 'done' WHERE id = ?", [(i,) for i in deliver])
            pairs = [(nid, chat) for nid, chats in deliver.items() for chat in chats]
            self.conn.executemany(
                "INSERT OR IGNORE INTO deliveries (notice_id, chat_id, state) VALUES (?, ?, 'pending')", pairs)
        return len(deliver), len(silent), len(pairs)

    def other_titles_with_url(self, source: str, url: str, exclude_id: int) -> list[str]:
        """Titles of other lines on the same page that use exactly this link."""
        return [r[0] for r in self.conn.execute(
            "SELECT title FROM notices WHERE source = ? AND url = ? AND id != ?", (source, url, exclude_id))]

    # --- deliveries (per chat) -------------------------------------------

    _DELIVERY_SELECT = ("SELECT n.id, n.source, n.title, n.url, n.category, n.group_key, n.seen_at, "
                        "d.state AS status, d.message_id, d.delivered_at AS alerted_at "
                        "FROM deliveries d JOIN notices n ON n.id = d.notice_id ")

    def chats_with_pending(self) -> list[int]:
        """Chats that have something waiting, owner first."""
        chats = [r[0] for r in self.conn.execute(
            "SELECT DISTINCT chat_id FROM deliveries WHERE state = 'pending' ORDER BY chat_id")]
        return sorted(chats, key=lambda c: c != self.owner)

    def pending_deliveries(self, chat_id: int) -> list[StoredNotice]:
        return [_stored(r) for r in self.conn.execute(
            self._DELIVERY_SELECT + "WHERE d.chat_id = ? AND d.state = 'pending' ORDER BY n.seen_at, n.id",
            (chat_id,))]

    def delivered_rows(self, chat_id: int, keys: Iterable[str]) -> list[StoredNotice]:
        """This chat's sent and merged rows for these titles."""
        return [_stored(r) for r in self._keys_query(
            keys, self._DELIVERY_SELECT + "WHERE n.group_key IN ({marks}) AND d.chat_id = ? "
                                          "AND d.state != 'pending' ORDER BY n.seen_at, n.id", [chat_id])]

    def rows_for_message(self, chat_id: int, message_id: int, keys: Iterable[str]) -> list[StoredNotice]:
        """The rows shown in one alert message: the ones it was sent for plus regions added by edits."""
        return [_stored(r) for r in self._keys_query(
            keys, self._DELIVERY_SELECT + "WHERE n.group_key IN ({marks}) AND d.chat_id = ? "
                                          "AND d.message_id = ? AND d.state IN ('sent', 'merged') "
                                          "ORDER BY n.seen_at, n.id", [chat_id, message_id])]

    def merge_deliveries(self, chat_id: int, ids: Iterable[int], message_id: int | None) -> None:
        with self._tx():
            self.conn.executemany(
                "UPDATE deliveries SET state = 'merged', message_id = ? "
                "WHERE notice_id = ? AND chat_id = ? AND state = 'pending'",
                [(message_id, i, chat_id) for i in ids])

    def drop_pending(self, chat_id: int) -> None:
        with self._tx():
            self.conn.execute("DELETE FROM deliveries WHERE chat_id = ? AND state = 'pending'", (chat_id,))

    def count_deliveries(self, chat_id: int | None = None, state: str | None = None) -> int:
        sql, args = "SELECT COUNT(*) FROM deliveries WHERE 1=1", []
        if chat_id is not None:
            sql, args = sql + " AND chat_id = ?", args + [chat_id]
        if state is not None:
            sql, args = sql + " AND state = ?", args + [state]
        return self.conn.execute(sql, args).fetchone()[0]

    # --- Telegram messages that carry notices -----------------------------

    def record_alert_message(self, chat_id: int, message_id: int, header: str, group_keys: list[str],
                             text: str, notice_ids: Iterable[int], when: datetime | None = None,
                             layout: int = 1) -> bool:
        """After Telegram confirmed a message: mark its rows sent and remember it for edits.

        One transaction, so a row is never "sent" without its message (or the reverse).
        Returns False (and stores nothing) if the user did /stop meanwhile.
        """
        when_s = (when or utc_now()).isoformat()
        with self._tx():
            if chat_id != self.owner and not self.conn.execute(
                    "SELECT 1 FROM users WHERE chat_id = ?", (chat_id,)).fetchone():
                return False
            self.conn.executemany(
                "UPDATE deliveries SET state = 'sent', delivered_at = ?, message_id = ? "
                "WHERE notice_id = ? AND chat_id = ?",
                [(when_s, message_id, i, chat_id) for i in notice_ids])
            self.conn.execute(
                "INSERT OR REPLACE INTO alert_messages (chat_id, message_id, header, group_keys, sent_at, last_text,"
                " layout) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (chat_id, message_id, header, json.dumps(group_keys), when_s, text, layout))
        return True

    def editable_alert_messages(self, sent_after: datetime, layout: int) -> list[AlertMessage]:
        """Recent alert messages that may still be edited: only those sent in `layout`."""
        rows = self.conn.execute(
            "SELECT m.* FROM alert_messages m LEFT JOIN users u ON u.chat_id = m.chat_id "
            "WHERE m.closed = 0 AND m.sent_at > ? AND m.layout = ? AND COALESCE(u.blocked, 0) = 0 "
            "ORDER BY m.sent_at", (_utc_iso(sent_after), layout)).fetchall()
        return [AlertMessage(chat_id=r["chat_id"], message_id=r["message_id"], header=r["header"],
                             group_keys=json.loads(r["group_keys"]), sent_at=_dt(r["sent_at"]),
                             last_text=r["last_text"], last_edit_at=_dt(r["last_edit_at"]),
                             next_edit_after=_dt(r["next_edit_after"]), edit_count=r["edit_count"])
                for r in rows]

    def record_edit(self, chat_id: int, message_id: int, ok: bool, when: datetime, text: str | None = None,
                    error: str | None = None, close: bool = False,
                    next_edit_after: datetime | None = None) -> None:
        with self._tx():
            if ok:
                self.conn.execute(
                    "UPDATE alert_messages SET last_text = ?, last_edit_at = ?, edit_count = edit_count + 1, "
                    "next_edit_after = NULL, last_error = NULL WHERE chat_id = ? AND message_id = ?",
                    (text, when.isoformat(), chat_id, message_id))
            else:
                self.conn.execute(
                    "UPDATE alert_messages SET last_edit_at = ?, last_error = ?, closed = ?, "
                    "next_edit_after = ? WHERE chat_id = ? AND message_id = ?",
                    (when.isoformat(), error, int(close),
                     next_edit_after.isoformat() if next_edit_after else None, chat_id, message_id))

    # --- users -----------------------------------------------------------

    def _users(self) -> list[User]:
        return [_user(r) for r in self.conn.execute("SELECT * FROM users ORDER BY chat_id")]

    def users(self) -> list[User]:
        return self._users()

    def get_user(self, chat_id: int) -> User | None:
        row = self.conn.execute("SELECT * FROM users WHERE chat_id = ?", (chat_id,)).fetchone()
        return _user(row) if row else None

    def save_user(self, chat_id: int, filters: Filters, when: datetime | None = None) -> None:
        """Create or update a user. Hearing from them also means they unblocked the bot."""
        when_s = (when or utc_now()).isoformat()
        with self._tx():
            self.conn.execute(
                "INSERT INTO users (chat_id, filters, created_at, updated_at, blocked) VALUES (?, ?, ?, ?, 0) "
                "ON CONFLICT(chat_id) DO UPDATE SET filters = excluded.filters, updated_at = excluded.updated_at, "
                "blocked = 0", (chat_id, filters.to_json(), when_s, when_s))

    def user_count(self) -> int:
        """People who use the bot, not counting the owner (blocked ones included until purged)."""
        return self.conn.execute("SELECT COUNT(*) FROM users WHERE chat_id != ?",
                                 (self.owner if self.owner is not None else -1,)).fetchone()[0]

    def delete_user(self, chat_id: int) -> None:
        """Remove everything stored for this chat (/stop, or blocked for 30 days)."""
        with self._tx():
            self._delete_chat(chat_id)

    def forget_filters(self, chat_id: int) -> None:
        """Remove only the users row (the owner: their alert history must stay)."""
        with self._tx():
            self.conn.execute("DELETE FROM users WHERE chat_id = ?", (chat_id,))

    def _delete_chat(self, chat_id: int) -> None:
        self.conn.execute("DELETE FROM users WHERE chat_id = ?", (chat_id,))
        self.conn.execute("DELETE FROM deliveries WHERE chat_id = ?", (chat_id,))
        self.conn.execute("DELETE FROM alert_messages WHERE chat_id = ?", (chat_id,))

    # --- the owner's /allow and /deny ------------------------------------

    def access_entries(self) -> dict[int, bool]:
        """chat ID -> True (allowed with /allow) or False (denied with /deny, overriding .env)."""
        return {r[0]: bool(r[1]) for r in self.conn.execute("SELECT chat_id, allowed FROM access_list")}

    def allow_chat(self, chat_id: int, when: datetime | None = None) -> None:
        with self._tx():
            self.conn.execute(
                "INSERT INTO access_list (chat_id, allowed, changed_at) VALUES (?, 1, ?) "
                "ON CONFLICT(chat_id) DO UPDATE SET allowed = 1, changed_at = excluded.changed_at",
                (chat_id, (when or utc_now()).isoformat()))

    def deny_chat(self, chat_id: int, keep_entry: bool, when: datetime | None = None) -> None:
        """Delete everything about this chat (like /stop) and take away its access, in one transaction.

        `keep_entry`: store a 'denied' row, needed only when .env or public mode would
        otherwise let the chat in. Otherwise nothing at all is kept about it.
        """
        with self._tx():
            self._delete_chat(chat_id)
            if keep_entry:
                self.conn.execute(
                    "INSERT INTO access_list (chat_id, allowed, changed_at) VALUES (?, 0, ?) "
                    "ON CONFLICT(chat_id) DO UPDATE SET allowed = 0, changed_at = excluded.changed_at",
                    (chat_id, (when or utc_now()).isoformat()))
            else:
                self.conn.execute("DELETE FROM access_list WHERE chat_id = ?", (chat_id,))

    def mark_blocked(self, chat_id: int, when: datetime | None = None) -> None:
        """Telegram said 403: stop sending to them. Their filters are kept (until /stop or 30 days)."""
        with self._tx():
            self.conn.execute("UPDATE users SET blocked = 1, updated_at = ? WHERE chat_id = ?",
                              ((when or utc_now()).isoformat(), chat_id))
            # What was waiting for them can't be delivered; don't pile it up.
            self.conn.execute("DELETE FROM deliveries WHERE chat_id = ? AND state = 'pending'", (chat_id,))

    def purge_blocked(self, days: int = 30, now: datetime | None = None) -> int:
        cutoff = ((now or utc_now()) - timedelta(days=days)).isoformat()
        with self._tx():
            chats = [r[0] for r in self.conn.execute(
                "SELECT chat_id FROM users WHERE blocked = 1 AND updated_at < ?", (cutoff,))]
            for chat in chats:
                self._delete_chat(chat)
        return len(chats)

    def drop_orphan_deliveries(self) -> int:
        """Deliveries for a chat that is neither the owner nor a user (e.g. after a /stop race)."""
        with self._tx():
            cur = self.conn.execute(
                "DELETE FROM deliveries WHERE chat_id != ? AND chat_id NOT IN (SELECT chat_id FROM users)",
                (self.owner if self.owner is not None else -1,))
        return cur.rowcount

    def get_state(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM bot_state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_state(self, key: str, value: str) -> None:
        with self._tx():
            self.conn.execute("INSERT INTO bot_state (key, value) VALUES (?, ?) "
                              "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    # --- per-source state ------------------------------------------------

    def is_baselined(self, source: str) -> bool:
        row = self.conn.execute("SELECT baseline_done FROM sources WHERE name = ?", (source,)).fetchone()
        return bool(row and row["baseline_done"])

    def mark_baselined(self, source: str) -> None:
        with self._tx():
            self.conn.execute(
                "INSERT INTO sources (name, baseline_done) VALUES (?, 1) "
                "ON CONFLICT(name) DO UPDATE SET baseline_done = 1", (source,))

    def record_check(self, source: str, ok: bool, error: str | None = None,
                     when: datetime | None = None, on_page: int = 0, new_count: int = 0) -> HealthChange:
        """Store a check's outcome and update the consecutive-failure counter."""
        when = when or utc_now()
        with self._tx():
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
            failing_since=_dt(failing_since) or _dt(row["failing_since"]))

    def set_health_alert(self, source: str, sent: bool) -> None:
        with self._tx():
            self.conn.execute("UPDATE sources SET health_alert_sent = ? WHERE name = ?", (int(sent), source))

    def last_checked(self, source: str) -> datetime | None:
        row = self.conn.execute("SELECT last_checked_at FROM sources WHERE name = ?", (source,)).fetchone()
        return _dt(row["last_checked_at"]) if row else None

    def failing_sources(self) -> list[str]:
        return [r[0] for r in self.conn.execute(
            "SELECT name FROM sources WHERE consecutive_failures > 0 ORDER BY name")]

    def failures_since(self, since: datetime) -> tuple[list[str], int, str | None]:
        """(sources with a failed check since then, in order of failing; sources checked; last error)."""
        s = _utc_iso(since)
        failed = self.conn.execute("SELECT source, error FROM checks WHERE checked_at >= ? AND ok = 0 "
                                   "ORDER BY checked_at, id", (s,)).fetchall()
        checked = self.conn.execute("SELECT COUNT(DISTINCT source) FROM checks WHERE checked_at >= ?",
                                    (s,)).fetchone()[0]
        return list(dict.fromkeys(r["source"] for r in failed)), checked, failed[-1]["error"] if failed else None

    # --- outbox (health + heartbeat messages, owner only) ----------------

    def enqueue(self, kind: str, source: str | None = None, detail: str | None = None,
                wait_for_cycle: bool = True, when: datetime | None = None) -> None:
        with self._tx():
            self.conn.execute(
                "INSERT INTO outbox (kind, source, detail, created_at, wait_for_cycle) VALUES (?, ?, ?, ?, ?)",
                (kind, source, detail, (when or utc_now()).isoformat(), int(wait_for_cycle)))

    def cancel_unsent(self, kind: str, source: str) -> int:
        """Delete not-yet-sent outbox messages of this kind for a source."""
        with self._tx():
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
        return _dt(row[0]) if row else None

    def mark_outbox_sent(self, ids: Iterable[int], message_id: int | None) -> None:
        when = utc_now().isoformat()
        with self._tx():
            self.conn.executemany("UPDATE outbox SET sent_at = ?, message_id = ? WHERE id = ?",
                                  [(when, message_id, i) for i in ids])

    # --- stats for the heartbeat -----------------------------------------

    def stats_since(self, since: datetime) -> dict[str, int]:
        s = _utc_iso(since)
        checks = self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(ok), 0) FROM checks WHERE checked_at >= ?", (s,)).fetchone()
        found = self.conn.execute(
            "SELECT COUNT(DISTINCT group_key) FROM notices WHERE seen_at >= ? "
            "AND status IN ('pending', 'done')", (s,)).fetchone()[0]
        alerted = self.conn.execute(
            "SELECT COUNT(DISTINCT n.group_key) FROM deliveries d JOIN notices n ON n.id = d.notice_id "
            "WHERE d.chat_id = ? AND d.state = 'sent' AND d.delivered_at >= ?", (self.owner, s)).fetchone()[0]
        users = self.conn.execute("SELECT COUNT(*), COALESCE(SUM(blocked), 0) FROM users "
                                  "WHERE chat_id != ?", (self.owner if self.owner is not None else -1,)).fetchone()
        to_users = self.conn.execute(
            "SELECT COUNT(DISTINCT message_id || ':' || chat_id) FROM deliveries "
            "WHERE chat_id != ? AND state = 'sent' AND delivered_at >= ?",
            (self.owner if self.owner is not None else -1, s)).fetchone()[0]
        return {"checks": checks[0], "checks_ok": checks[1], "checks_failed": checks[0] - checks[1],
                "notices_found": found, "notices_alerted": alerted,
                "users": users[0], "users_blocked": users[1], "user_messages": to_users}

    def checks_between(self, start: datetime, end: datetime | None = None) -> tuple[int, int]:
        """(checks, failed checks) from `start` on."""
        row = self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(ok = 0), 0) FROM checks WHERE checked_at >= ? AND checked_at < ?",
            (_utc_iso(start), _utc_iso(end or utc_now() + timedelta(days=1)))).fetchone()
        return row[0], row[1]

    def last_alert_at(self) -> datetime | None:
        """When the newest notice alert was confirmed by Telegram (any chat)."""
        row = self.conn.execute("SELECT MAX(delivered_at) FROM deliveries WHERE state = 'sent'").fetchone()
        return _dt(row[0]) if row else None

    def prune_checks(self, keep_days: int = 30) -> None:
        cutoff = (utc_now() - timedelta(days=keep_days)).isoformat()
        with self._tx():
            self.conn.execute("DELETE FROM checks WHERE checked_at < ?", (cutoff,))
            self.conn.execute("DELETE FROM outbox WHERE sent_at IS NOT NULL AND sent_at < ?", (cutoff,))
            self.conn.execute("DELETE FROM alert_messages WHERE sent_at < ?", (cutoff,))


def _stored(r: sqlite3.Row) -> StoredNotice:
    return StoredNotice(id=r["id"], source=r["source"], title=r["title"], url=r["url"],
                        category=r["category"], group_key=r["group_key"] or group_key(r["title"]),
                        seen_at=datetime.fromisoformat(r["seen_at"]), status=r["status"],
                        message_id=r["message_id"], alerted_at=_dt(r["alerted_at"]))


def _user(r: sqlite3.Row) -> User:
    return User(chat_id=r["chat_id"], filters=Filters.from_json(r["filters"]),
                created_at=datetime.fromisoformat(r["created_at"]),
                updated_at=datetime.fromisoformat(r["updated_at"]), blocked=bool(r["blocked"]))
