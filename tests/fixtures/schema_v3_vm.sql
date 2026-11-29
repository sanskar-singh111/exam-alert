CREATE TABLE notices (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    hash        TEXT    NOT NULL UNIQUE,   -- sha256(normalised title + url)
    source      TEXT    NOT NULL,
    title       TEXT    NOT NULL,
    url         TEXT    NOT NULL,
    seen_at     TEXT    NOT NULL,          -- ISO-8601 UTC, first time we saw it
    is_baseline INTEGER NOT NULL DEFAULT 0 -- 1 = recorded silently on first run
, category   TEXT, group_key  TEXT, status     TEXT NOT NULL DEFAULT 'pending', alerted_at TEXT, message_id INTEGER);
CREATE INDEX idx_notices_source ON notices(source);
CREATE TABLE sources (
    name             TEXT PRIMARY KEY,
    baseline_done    INTEGER NOT NULL DEFAULT 0,
    last_checked_at  TEXT,
    last_status      TEXT,   -- 'ok' or 'error'
    last_error       TEXT
, consecutive_failures INTEGER NOT NULL DEFAULT 0, failing_since        TEXT, health_alert_sent    INTEGER NOT NULL DEFAULT 0);
CREATE INDEX idx_notices_status ON notices(status);
CREATE INDEX idx_notices_group  ON notices(group_key);
CREATE TABLE checks (            -- one row per check, for the daily heartbeat
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL,
    checked_at  TEXT NOT NULL,
    ok          INTEGER NOT NULL,
    on_page     INTEGER NOT NULL DEFAULT 0,
    new_count   INTEGER NOT NULL DEFAULT 0,
    error       TEXT
);
CREATE INDEX idx_checks_time ON checks(checked_at);
CREATE TABLE outbox (            -- health/heartbeat messages waiting to be sent
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,   -- source_down | source_recovered | heartbeat
    source      TEXT,
    detail      TEXT,
    created_at  TEXT NOT NULL,
    wait_for_cycle INTEGER NOT NULL DEFAULT 1, -- 1 = batch with the rest of this check cycle
    sent_at     TEXT,
    message_id  INTEGER
);
CREATE TABLE alert_messages (    -- one row per Telegram message that carries notices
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
CREATE INDEX idx_alert_messages_sent ON alert_messages(sent_at)
;
