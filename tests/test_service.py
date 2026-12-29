"""Health warnings, heartbeat, Telegram client, secrets, scheduler, lock, migration."""

import logging
import sqlite3
from datetime import timedelta

import pytest
import requests

from exam_alert.alerts import dispatch
from exam_alert.config import SourceConfig
from exam_alert.engine import FAILURE_ALERT_THRESHOLD, MANY_FAILING, check_source, track_many_failing
from exam_alert.fetcher import FetchError
from exam_alert.lock import SingleInstance
from exam_alert.logging_setup import redact_secret, setup_logging
from exam_alert.models import utc_now
from exam_alert.scheduler import heartbeat_text, plan_start_times
from exam_alert.storage import SCHEMA_VERSION, NoticeStore
from exam_alert.subscriptions import Access
from exam_alert.telegram import Button, RateLimiter, TelegramNotifier, load_credentials, redact

from .conftest import FakeFetcher
from .test_alerts import ACCESS, OWNER, SOURCES, FakeNotifier

TOKEN = "123456789:AAEfakeTOKENfakeTOKENfakeTOKENfake123"
PAGE = b'<ul><li><a href="/a.pdf">Result</a></li></ul>'


# --- health ---------------------------------------------------------------

@pytest.fixture
def one_source():
    return SourceConfig(name="Site", label="Site", url="https://a.gov.in/", selector="li a")


def test_one_warning_after_five_failures_and_one_recovery_message(tmp_path, one_source):
    store = NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER)
    fetcher = FakeFetcher({one_source.url: FetchError("HTTP 503")})
    notifier = FakeNotifier()

    for i in range(FAILURE_ALERT_THRESHOLD - 1):
        check_source(one_source, store, fetcher)
    assert store.pending_outbox() == []

    for i in range(4):                       # 5th..8th failure
        check_source(one_source, store, fetcher)
        dispatch(store, notifier, [one_source], Access(owner=OWNER))
    warnings = [m for m in notifier.sent if "is failing" in m]
    assert len(warnings) == 1
    assert "Failed checks: 5 in a row" in warnings[0] and "Last error: FetchError: HTTP 503" in warnings[0]

    fetcher.pages[one_source.url] = PAGE
    for _ in range(3):
        check_source(one_source, store, fetcher)
        dispatch(store, notifier, [one_source], Access(owner=OWNER))
    recovered = [m for m in notifier.sent if "working again" in m]
    assert len(recovered) == 1 and "It failed 8 checks in a row" in recovered[0]
    assert len(notifier.sent) == 2


def test_recovering_before_the_warning_is_sent_sends_nothing(tmp_path, one_source):
    store = NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER)
    fetcher = FakeFetcher({one_source.url: FetchError("timeout")})
    for _ in range(FAILURE_ALERT_THRESHOLD):
        check_source(one_source, store, fetcher)
    fetcher.pages[one_source.url] = PAGE
    check_source(one_source, store, fetcher)
    assert store.pending_outbox() == []


def _round(store, start, failing):
    """One check of every source, a second apart; `failing` of them come back blank."""
    for i, s in enumerate(SOURCES):
        when = start + timedelta(seconds=i)
        store.record_check(s.name, ok=i not in failing, error="EmptyPage: <none>" if i in failing else None, when=when)
        track_many_failing(store, when)


def test_many_sources_failing_now_and_then_give_one_warning_and_one_recovery(tmp_path):
    """As on 21 Dec 2026: blank pages for hours, but never 5 in a row on one source."""
    store = NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER)
    notifier = FakeNotifier()
    start = utc_now() - timedelta(hours=5)

    def rounds(first, count, failing_at):
        for n in range(first, first + count):
            _round(store, start + timedelta(minutes=15 * n), failing_at(n))
            dispatch(store, notifier, SOURCES, Access(owner=OWNER))

    rounds(0, 4, lambda n: {n % 2})                                        # a normal hour: 2 sources
    assert notifier.sent == []
    rounds(4, 8, lambda n: {i for i in range(len(SOURCES)) if i % 3 == n % 3})   # two hours of it
    assert len(notifier.sent) == 1
    assert notifier.sent[0].startswith("<b>Warning: many sources are failing</b>\n\nFailed in the last hour: 6 of ")
    assert "EmptyPage: &lt;none&gt;" in notifier.sent[0]
    rounds(12, 7, lambda n: set())
    assert len(notifier.sent) == 2
    assert notifier.sent[1].startswith("<b>Recovered: all sources") and "Still" not in notifier.sent[1]
    assert "Failed checks during this time: " in notifier.sent[1]


def test_many_failing_that_ends_before_the_warning_is_sent_sends_nothing(tmp_path):
    store = NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER)
    start = utc_now() - timedelta(hours=3)
    _round(store, start, set(range(MANY_FAILING)))
    assert [i.kind for i in store.pending_outbox()] == ["many_failing"]
    _round(store, start + timedelta(minutes=90), set())
    assert store.pending_outbox() == []


def test_heartbeat_reports_checks_and_failures(tmp_path):
    store = NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER)
    for s in SOURCES:
        store.record_check(s.name, ok=True)
    store.record_check("RRB Patna", ok=False, error="HTTP 503")
    text = heartbeat_text(store, SOURCES, utc_now())
    assert "<b>Last 24 hours</b>\nChecks: 22 (1 failed)" in text
    assert "<b>Sources</b>\nFailing now: Patna" in text


# --- Telegram client ------------------------------------------------------

class _Resp:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status

    def json(self):
        return self._data


class _Session:
    def __init__(self, outcomes):
        self.outcomes, self.payloads = list(outcomes), []

    def post(self, url, json, timeout):
        self.payloads.append(json)
        out = self.outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return out


def make_bot(outcomes, sleeps=None):
    session = _Session(outcomes)
    sleep = sleeps.append if sleeps is not None else lambda s: None
    bot = TelegramNotifier(TOKEN, session=session, sleep=sleep, limiter=RateLimiter(sleep=lambda s: None),
                           api_base="http://telegram.invalid")
    return bot, session


def test_send_success_returns_message_id_and_disables_previews():
    bot, session = make_bot([_Resp({"ok": True, "result": {"message_id": 7}})])
    result = bot.send(42, "<b>hi</b>")
    assert result.ok and result.message_id == 7
    assert session.payloads[0]["parse_mode"] == "HTML"
    assert session.payloads[0]["link_preview_options"] == {"is_disabled": True}


def test_rate_limit_waits_retry_after_then_resends():
    sleeps = []
    bot, _ = make_bot([_Resp({"ok": False, "error_code": 429, "description": "Too Many Requests",
                              "parameters": {"retry_after": 3}}, 429),
                       _Resp({"ok": True, "result": {"message_id": 8}})], sleeps)
    assert bot.send(42, "x").ok
    assert 3 in sleeps


def test_formatting_rejection_falls_back_to_plain_text():
    bot, session = make_bot([_Resp({"ok": False, "error_code": 400, "description": "can't parse entities"}, 400),
                             _Resp({"ok": True, "result": {"message_id": 9}})])
    assert bot.send(42, '<b>A</b> <a href="https://x.gov.in/a?b=1&amp;c=2">Open</a>').ok
    plain = session.payloads[1]
    assert "parse_mode" not in plain and plain["text"] == "A Open: https://x.gov.in/a?b=1&c=2"


BUTTON = Button("Open notice", "https://rrb.indianrailways.gov.in/getdata?loc=mumbai&cenum=06/2024")


def test_button_is_sent_with_the_message_and_with_every_edit():
    bot, session = make_bot([_Resp({"ok": True, "result": {"message_id": 7}}),
                             _Resp({"ok": True, "result": True})])
    assert bot.send(42, "<b>RRB  |  Result</b>", button=BUTTON).ok
    assert bot.edit(42, 7, "<b>RRB  |  Result</b>\n\nmore", button=BUTTON).ok
    keyboard = {"inline_keyboard": [[{"text": "Open notice", "url": BUTTON.url}]]}
    assert session.payloads[0]["reply_markup"] == keyboard
    assert session.payloads[1]["reply_markup"] == keyboard and session.payloads[1]["message_id"] == 7
    bot, session = make_bot([_Resp({"ok": True, "result": {"message_id": 8}})])
    assert bot.send(42, "check-in").ok and "reply_markup" not in session.payloads[0]


def test_a_button_telegram_refuses_becomes_a_link_in_the_text():
    bad = _Resp({"ok": False, "error_code": 400, "description": "Bad Request: BUTTON_URL_INVALID"}, 400)
    bot, session = make_bot([bad, bad, _Resp({"ok": True, "result": {"message_id": 9}})])
    result = bot.send(42, "<b>RRB  |  Result</b>\n\nTitle", button=BUTTON)
    assert result.ok and result.message_id == 9
    assert session.payloads[1]["reply_markup"] and "parse_mode" not in session.payloads[1]   # plain, with button
    last = session.payloads[2]
    assert "reply_markup" not in last and last["text"] == f"RRB  |  Result\n\nTitle\n\nOpen notice: {BUTTON.url}"


def test_network_errors_never_contain_the_token():
    err = requests.exceptions.ConnectionError(f"Max retries exceeded with url: /bot{TOKEN}/sendMessage")
    bot, _ = make_bot([err])
    result = bot.send(42, "x")
    assert not result.ok and TOKEN not in result.error and "***" in result.error
    assert TOKEN not in repr(bot)
    assert redact(f"see https://api.telegram.org/bot{TOKEN}/getMe", None).count("***") == 1


def test_token_is_redacted_from_log_files(tmp_path):
    setup_logging(tmp_path, quiet=True)
    redact_secret(TOKEN)
    logging.getLogger("x").error("failed calling https://api.telegram.org/bot%s/sendMessage", TOKEN)
    try:
        raise RuntimeError(f"boom {TOKEN}")
    except RuntimeError:
        logging.getLogger("x").exception("crash")
    for h in logging.getLogger().handlers:
        h.flush()
    text = (tmp_path / "app.log").read_text(encoding="utf-8")
    assert TOKEN not in text and text.count("***") >= 2
    for h in list(logging.getLogger().handlers):
        logging.getLogger().removeHandler(h)
        h.close()


def test_credentials_come_from_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN=paste-your-bot-token-here\nTELEGRAM_CHAT_ID=\n")
    assert load_credentials(env) is None          # placeholders don't count
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    env.write_text(f"TELEGRAM_BOT_TOKEN={TOKEN}\nTELEGRAM_CHAT_ID=42\n")
    creds = load_credentials(env)
    assert creds.token == TOKEN and creds.chat_id == "42"


# --- scheduler staggering -------------------------------------------------

def test_21_sources_are_spread_across_the_15_minute_interval():
    now = utc_now()
    starts = sorted(plan_start_times(SOURCES, {}, now).values())
    gaps = [(b - a).total_seconds() for a, b in zip(starts, starts[1:])]
    assert len(starts) == 21
    assert min(gaps) == pytest.approx(900 / 21, abs=0.01)     # ~43 s apart, no burst
    assert starts[-1] - now < timedelta(minutes=15)


def test_recently_checked_source_waits_out_its_interval():
    now = utc_now()
    last = {"RRB Mumbai": now - timedelta(minutes=5)}
    starts = plan_start_times(SOURCES, last, now)
    assert starts["RRB Mumbai"] >= now + timedelta(minutes=10)


# --- single instance + migration ------------------------------------------

def test_only_one_instance_can_hold_the_lock(tmp_path):
    a, b = SingleInstance(tmp_path / "x.lock"), SingleInstance(tmp_path / "x.lock")
    assert a.acquire()
    assert not b.acquire()
    a.release()
    assert b.acquire()
    b.release()


def test_phase1_database_is_upgraded_in_place(tmp_path):
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE notices (id INTEGER PRIMARY KEY AUTOINCREMENT, hash TEXT NOT NULL UNIQUE,
            source TEXT NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL, seen_at TEXT NOT NULL,
            is_baseline INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE sources (name TEXT PRIMARY KEY, baseline_done INTEGER NOT NULL DEFAULT 0,
            last_checked_at TEXT, last_status TEXT, last_error TEXT);
        INSERT INTO notices (hash, source, title, url, seen_at, is_baseline)
            VALUES ('h1', 'RRB Mumbai', '  (07/2026) Exam Results ', 'https://x/1', '2026-11-23T00:00:00+00:00', 1);
        INSERT INTO sources (name, baseline_done) VALUES ('RRB Mumbai', 1);
    """)
    conn.commit()
    conn.close()

    with NoticeStore(db) as store:
        row = store.conn.execute("SELECT status, group_key FROM notices").fetchone()
        assert row["status"] == "baseline" and row["group_key"] == "(07/2026) exam results"
        assert store.is_baselined("RRB Mumbai")
        assert store.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert store.conn.execute("SELECT COUNT(*) FROM alert_messages").fetchone()[0] == 0
    with NoticeStore(db) as store:            # opening again is a no-op
        assert store.count() == 1


# --- Telegram edits -------------------------------------------------------

def test_edit_sends_message_id_and_treats_not_modified_as_success():
    bot, session = make_bot([
        _Resp({"ok": True, "result": {"message_id": 7, "text": "x"}}),
        _Resp({"ok": False, "error_code": 400, "description": "Bad Request: message is not modified"}, 400),
        _Resp({"ok": False, "error_code": 400, "description": "Bad Request: message to edit not found"}, 400),
        _Resp({"ok": False, "error_code": 429, "description": "Too Many Requests",
               "parameters": {"retry_after": 40}}, 429),
    ])
    ok = bot.edit(42, 7, "<b>new</b>")
    assert ok.ok and ok.message_id == 7
    assert session.payloads[0]["message_id"] == 7 and session.payloads[0]["parse_mode"] == "HTML"
    assert bot.edit(42, 7, "same").ok
    gone = bot.edit(42, 7, "x")
    assert not gone.ok and gone.permanent
    limited = bot.edit(42, 7, "x")
    assert not limited.ok and not limited.permanent and limited.retry_after == 40
    assert len(session.payloads) == 4          # an edit never retries or sleeps on its own


# --- daily check-in after sleep -------------------------------------------

def _ist(day, hour, minute=0):
    from exam_alert.alerts import IST
    from datetime import datetime
    return datetime(2026, 11, day, hour, minute, tzinfo=IST)


def test_missed_checkin_is_sent_at_start_if_today_has_none(tmp_path):
    from exam_alert.scheduler import heartbeat_due_at_start
    store = NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER)
    assert not heartbeat_due_at_start(store, _ist(26, 8, 59))       # not 9:00 yet
    assert heartbeat_due_at_start(store, _ist(26, 10, 15))          # missed today
    store.enqueue("heartbeat", detail="x", wait_for_cycle=False, when=_ist(26, 9, 0))
    assert not heartbeat_due_at_start(store, _ist(26, 10, 15))      # already sent today
    assert not heartbeat_due_at_start(store, _ist(27, 21, 30))      # too late; wait for tomorrow
    assert heartbeat_due_at_start(store, _ist(27, 9, 30))


def test_checkin_job_may_run_late_after_sleep_and_says_so(tmp_path):
    from exam_alert.scheduler import HEARTBEAT_GRACE, Runner
    store = NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER)
    store.enqueue("heartbeat", detail="x", wait_for_cycle=False, when=utc_now())   # no catch-up job
    runner = Runner(SOURCES, store, FakeFetcher({}), FakeNotifier(), ACCESS)
    runner.add_jobs()
    job = runner.scheduler.get_job("heartbeat")
    assert job.misfire_grace_time >= HEARTBEAT_GRACE.total_seconds() >= 6 * 3600
    assert runner.scheduler.get_job("heartbeat-catchup") is None
    assert "\nSent late at 9:23 AM (the app wasn't running at 9:00)\n" in heartbeat_text(store, SOURCES, _ist(26, 9, 23))
    assert "late" not in heartbeat_text(store, SOURCES, _ist(26, 9, 0))


def test_new_notice_is_dispatched_right_after_the_check(tmp_path, one_source):
    from exam_alert.scheduler import Runner
    store = NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER)
    fetcher = FakeFetcher({one_source.url: PAGE})
    notifier = FakeNotifier()
    runner = Runner([one_source], store, fetcher, notifier, Access(owner=OWNER))
    runner._check(one_source)                    # baseline
    assert notifier.sent == []
    fetcher.pages[one_source.url] = PAGE.replace(b"</ul>", b'<li><a href="/b.pdf">Admit card</a></li></ul>')
    runner._check(one_source)                    # new notice: sent in the same job
    assert len(notifier.sent) == 1 and "Admit card" in notifier.sent[0]


# --- sleep log noise ------------------------------------------------------

def test_sleep_warnings_from_apscheduler_stay_out_of_the_error_log(tmp_path, capsys):
    setup_logging(tmp_path, quiet=True)
    ex = logging.getLogger("apscheduler.executors.default")
    sch = logging.getLogger("apscheduler.scheduler")
    ex.warning('Run time of job "check RRB Malda" was missed by 0:07:41')
    sch.warning('Execution of job "send alerts" skipped: maximum number of running instances reached (1)')
    ex.warning("Some other scheduler problem")
    for h in logging.getLogger().handlers:
        h.flush()
    console = capsys.readouterr().err
    text = (tmp_path / "app.log").read_text(encoding="utf-8")
    assert "was missed by" not in console and "was missed by" not in text
    assert "maximum number" not in console and "INFO    apscheduler.scheduler" in text
    assert "Some other scheduler problem" in console
    for h in list(logging.getLogger().handlers):
        logging.getLogger().removeHandler(h)
        h.close()
