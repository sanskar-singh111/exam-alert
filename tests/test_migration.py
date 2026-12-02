"""Upgrading the live database (schema v3, copied from the VM) to per-user alerts (v4)."""

import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from exam_alert.alerts import dispatch, render_alert
from exam_alert.models import Notice, group_key, notice_hash, utc_now
from exam_alert.storage import SCHEMA_VERSION, MigrationError, NoticeStore
from exam_alert.subscriptions import Access, Filters

from .test_alerts import OWNER, SOURCES, FakeNotifier, url_for

SCHEMA_V3 = (Path(__file__).parent / "fixtures" / "schema_v3_vm.sql").read_text()
NOW = utc_now()
RECENT = (NOW - timedelta(minutes=30)).isoformat()
OLD = (NOW - timedelta(days=2)).isoformat()


def make_v3_db(path: Path) -> None:
    """A v3 database shaped like the VM's: baseline rows, sent alerts, edited-in regions, silent merges."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_V3)
    rows = [
        # (source, title, status, message_id, alerted_at, seen_at)
        ("RRB Mumbai", "(05/2024) Selection List (01-11-2026)", "baseline", None, None, OLD),
        ("RRB Patna", "(05/2024) Selection List (01-11-2026)", "merged", None, None, OLD),   # silent merge
        ("RRB Mumbai", "(08/2025) Exam Results (27-11-2026)", "sent", 39, RECENT, RECENT),
        ("RRB Patna", "(08/2025) Exam Results (27-11-2026)", "merged", 39, None, RECENT),    # edited in
        ("RRB Ajmer", "(02/2024) Selection List (26-11-2026)", "sent", 30, OLD, OLD),
        ("RRB Malda", "(06/2026) Special Notice (26-11-2026)", "sent", 7, OLD, OLD),         # old-style alert
    ]
    for source, title, status, mid, alerted, seen in rows:
        url = url_for(source.split()[1])
        conn.execute("INSERT INTO notices (hash, source, title, url, seen_at, is_baseline, category, group_key,"
                     " status, alerted_at, message_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (notice_hash(title, url), source, title, url, seen, int(status == "baseline"),
                      "Post-exam (answer keys, results)", group_key(title), status, alerted, mid))
    for mid, key, sent_at, edits in ((39, "(08/2025) exam results (27-11-2026)", RECENT, 1),
                                     (30, "(02/2024) selection list (26-11-2026)", OLD, 0)):
        conn.execute("INSERT INTO alert_messages (message_id, header, group_keys, sent_at, last_text, edit_count)"
                     " VALUES (?, ?, ?, ?, ?, ?)", (mid, "🔔 <b>1 new notice</b>", f'["{key}"]', sent_at,
                                                    "old text", edits))
    for src in SOURCES:
        conn.execute("INSERT INTO sources (name, baseline_done, last_checked_at) VALUES (?, 1, ?)",
                     (src.name, RECENT))
    conn.execute("INSERT INTO checks (source, checked_at, ok) VALUES ('RRB Mumbai', ?, 1)", (RECENT,))
    conn.execute("INSERT INTO outbox (kind, detail, created_at, wait_for_cycle, sent_at, message_id)"
                 " VALUES ('heartbeat', 'x', ?, 0, ?, 43)", (RECENT, RECENT))
    conn.execute("PRAGMA user_version = 3")
    conn.commit()
    conn.close()


def table_counts(path):
    conn = sqlite3.connect(path)
    out = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
           for t in ("notices", "sources", "checks", "outbox", "alert_messages")}
    conn.close()
    return out


def test_migration_keeps_every_row_and_makes_history_the_owners(tmp_path):
    db = tmp_path / "vm.db"
    make_v3_db(db)
    before = table_counts(db)

    with NoticeStore(db, owner_chat_id=OWNER) as s:
        assert s.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert table_counts(db) == before
        statuses = dict(s.conn.execute("SELECT title || ' @' || source, status FROM notices").fetchall())
        assert statuses["(05/2024) Selection List (01-11-2026) @RRB Mumbai"] == "baseline"
        assert statuses["(05/2024) Selection List (01-11-2026) @RRB Patna"] == "silent"
        assert statuses["(08/2025) Exam Results (27-11-2026) @RRB Patna"] == "done"
        d = s.conn.execute("SELECT n.source, d.chat_id, d.state, d.message_id, d.delivered_at FROM deliveries d "
                           "JOIN notices n ON n.id = d.notice_id ORDER BY n.id").fetchall()
        assert [tuple(r) for r in d] == [
            ("RRB Mumbai", OWNER, "sent", 39, RECENT), ("RRB Patna", OWNER, "merged", 39, None),
            ("RRB Ajmer", OWNER, "sent", 30, OLD), ("RRB Malda", OWNER, "sent", 7, OLD)]
        msgs = s.conn.execute("SELECT chat_id, message_id, edit_count, last_text FROM alert_messages "
                              "ORDER BY message_id").fetchall()
        assert [tuple(r) for r in msgs] == [(OWNER, 30, 0, "old text"), (OWNER, 39, 1, "old text")]
        assert s.users() == []
        assert s.stats_since(NOW - timedelta(hours=1))["notices_alerted"] == 1

    with NoticeStore(db, owner_chat_id=OWNER) as s:          # opening again changes nothing
        assert table_counts(db) == before


def test_after_migration_nothing_is_realerted_and_edits_still_work(tmp_path):
    db = tmp_path / "vm.db"
    make_v3_db(db)
    with NoticeStore(db, owner_chat_id=OWNER) as s:
        access = Access(owner=OWNER, allowed=frozenset({2001}))
        s.save_user(2001, Filters(all=True))
        labels = {src.name: src.label for src in SOURCES}
        for msg in s.editable_alert_messages(sent_after=NOW - timedelta(hours=3)):   # as Telegram shows it
            text = render_alert(s, msg, labels, [src.name for src in SOURCES], len(SOURCES))
            with s.conn:
                s.conn.execute("UPDATE alert_messages SET last_text = ? WHERE message_id = ?", (text, msg.message_id))
        n = FakeNotifier()
        dispatch(s, n, SOURCES, access)
        assert n.attempts == 0 and n.edit_attempts == 0     # no re-alerts or edits after the upgrade

        # A new region for the recent alert: the owner's old message 39 is edited.
        s.add_new([Notice("(08/2025) Exam Results (27-11-2026)", url_for("Ranchi"), "RRB Ranchi",
                          category="Post-exam (answer keys, results)")])
        report = dispatch(s, n, SOURCES, access)
        assert report.edits_made == 1 and n.edits[0][0] == 39 and "Mumbai, Patna, Ranchi" in n.edits[0][1]
        # The new user never got the original alert, so for them it is a first sighting.
        assert len(n.texts_for(2001)) == 1 and "Appeared on: Ranchi" in n.texts_for(2001)[0]
        assert n.sent == []

        # A title known only from the baseline still never alerts anyone.
        s.add_new([Notice("(05/2024) Selection List (01-11-2026)", url_for("Ajmer"), "RRB Ajmer")])
        attempts = n.attempts
        dispatch(s, n, SOURCES, access)
        assert n.attempts == attempts


def test_migration_needs_the_owner_and_changes_nothing_without_it(tmp_path):
    db = tmp_path / "vm.db"
    make_v3_db(db)
    with pytest.raises(MigrationError):
        NoticeStore(db)
    conn = sqlite3.connect(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM notices WHERE status = 'sent'").fetchone()[0] == 3
    assert "users" not in {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    conn.close()


def test_fresh_database_needs_no_owner(tmp_path):
    with NoticeStore(tmp_path / "new.db") as s:
        assert s.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
