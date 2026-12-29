"""Launch safety: abuse limits, the user cap, /privacy and /terms, the unofficial line, empty pages."""

import logging

import pytest

from exam_alert.commands import (MAX_TEXT_LENGTH, NOT_OPEN, PRIVACY_TEXT, PRIVACY_URL, RATE_LIMIT, RATE_WINDOW,
                                 TERMS_TEXT, TERMS_URL, TOO_FAST, UNOFFICIAL, USERS_FULL, WELCOME_ALLOWED,
                                 CommandHandler, Poller, cap_alert_text)
from exam_alert.engine import FAILURE_ALERT_THRESHOLD, run_once
from exam_alert.storage import NoticeStore
from exam_alert.subscriptions import Access, AccessError, max_users_from_env
from exam_alert.telegram import SendResult

from .conftest import FakeFetcher
from .test_alerts import OWNER, SOURCES, FakeNotifier
from .test_commands import FakeClient, update
from .test_engine import PAGE_A, make_sources
from .test_owner import Clock, rows_about

ALICE, STRANGER = 2001, 9999


@pytest.fixture
def store(tmp_path):
    s = NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER)
    yield s
    s.close()


def make_poller(store, batches, mode="private", max_users=300, clock=None):
    access = Access(owner=OWNER, mode=mode, allowed=frozenset({ALICE}))
    client = FakeClient([[]] + batches)          # the first call is the skipped backlog
    handler = CommandHandler(store, SOURCES, access, version="x", max_users=max_users)
    return Poller(client, store, handler, access, clock=clock or Clock()), client


def run(poller, n=1):
    for _ in range(n):
        poller.poll_once()


# --- unofficial line, /privacy, /terms --------------------------------------

def test_start_help_and_welcome_say_the_bot_is_unofficial(store):
    bot = CommandHandler(store, SOURCES, Access(owner=OWNER, allowed=frozenset({ALICE})))
    for reply in (bot.handle(ALICE, "/start"), bot.handle(ALICE, "/help"), WELCOME_ALLOWED):
        assert reply.endswith(UNOFFICIAL)
    assert "not affiliated with RRB, UPSC, IBPS, RBI, Indian Railways or any government body" in " ".join(UNOFFICIAL.split())


def test_start_help_and_welcome_have_short_lines_for_phones(store):
    import re
    from exam_alert.config import SourceConfig, load_sources
    upsc = SourceConfig(name="UPSC", label="UPSC", url="https://www.upsc.gov.in/home/", selector="x",
                        check_interval_minutes=15, adapter="upsc_whats_new", board="upsc")
    live = load_sources("sources.yaml")
    for sources in (SOURCES, SOURCES + [upsc], live):        # RRB only, RRB + UPSC, and the live bot
        store.delete_user(ALICE)
        bot = CommandHandler(store, sources, Access(owner=OWNER, allowed=frozenset({ALICE})))
        texts = {"start (new)": bot.handle(ALICE, "/start"), "start (again)": bot.handle(ALICE, "/start"),
                 "help": bot.handle(ALICE, "/help"), "help (owner)": bot.handle(OWNER, "/help"),
                 "start (owner)": bot.handle(OWNER, "/start"), "welcome": WELCOME_ALLOWED}
        for name, text in texts.items():
            for line in re.sub(r"<[^>]+>", "", text).splitlines():
                assert len(line) <= 45, (name, line)
    assert "/privacy" in bot.handle(ALICE, "/help") and "/terms" in bot.handle(ALICE, "/help")


def test_privacy_and_terms_summaries_link_to_the_files(store):
    bot = CommandHandler(store, SOURCES, Access(owner=OWNER, allowed=frozenset({ALICE})))
    privacy, terms = bot.handle(ALICE, "/privacy"), bot.handle(ALICE, "/terms")
    assert privacy == PRIVACY_TEXT and terms == TERMS_TEXT
    assert PRIVACY_URL in privacy and PRIVACY_URL.endswith("/blob/main/PRIVACY.md")
    assert TERMS_URL in terms and TERMS_URL.endswith("/blob/main/TERMS.md")
    assert "/stop" in privacy and "India" in privacy and "30 days" in privacy
    assert "not affiliated" in terms and "No guarantee" in terms and "No liability" in terms
    for text in (privacy, terms):
        assert "isanskarsingh06@gmail.com" in text
    assert store.get_user(ALICE) is None          # reading them stores nothing


def test_privacy_and_terms_work_for_chats_that_are_not_allowed(store):
    poller, client = make_poller(store, [[update(1, STRANGER, "/privacy"), update(2, STRANGER, "/terms@ResultPing_bot"),
                                          update(3, STRANGER, "/follow 06/2024")]])
    run(poller)
    assert client.replies == [(STRANGER, PRIVACY_TEXT), (STRANGER, TERMS_TEXT), (STRANGER, NOT_OPEN)]
    assert rows_about(store, STRANGER) == {"users": 0, "deliveries": 0, "alert_messages": 0, "access_list": 0}
    assert "/start to ask for access" in NOT_OPEN     # no access request without /start


def test_the_new_files_exist_and_say_what_matters():
    from exam_alert import PROJECT_ROOT
    privacy = (PROJECT_ROOT / "PRIVACY.md").read_text(encoding="utf-8")
    terms = (PROJECT_ROOT / "TERMS.md").read_text(encoding="utf-8")
    for text in (privacy, terms):
        assert "not affiliated" in text and "isanskarsingh06@gmail.com" in text
    assert "/stop" in privacy and "India" in privacy
    assert "No guarantee" in terms and "No liability" in terms


# --- long messages ----------------------------------------------------------

def test_messages_over_500_characters_are_ignored(store, caplog):
    long_text = "/follow " + "06/2024 " * 70
    assert len(long_text) > MAX_TEXT_LENGTH
    ok_text = "/list " + "x" * (MAX_TEXT_LENGTH - 6)
    poller, client = make_poller(store, [[update(1, ALICE, long_text), update(2, STRANGER, "y" * 600),
                                          update(3, ALICE, ok_text)]])
    with caplog.at_level(logging.INFO):
        run(poller)
    assert [c for c, _ in client.replies] == [ALICE]           # only the 500-character one is answered
    assert store.get_user(ALICE) is None
    assert "06/2024" not in caplog.text and "yyy" not in caplog.text   # never logged
    assert "ignored: message over 500 characters" in caplog.text
    assert store.get_state("updates_offset") == "4"           # still marked as handled


# --- rate limit -------------------------------------------------------------

def test_rate_limit_gives_one_polite_reply_then_drops(store):
    clock = Clock()
    batch = [update(i, ALICE, "/list") for i in range(1, RATE_LIMIT + 4)]     # 23 commands at once
    poller, client = make_poller(store, [batch, [update(100, ALICE, "/list")], [update(101, ALICE, "/list")]],
                                 clock=clock)
    run(poller)
    texts = [t for c, t in client.replies if c == ALICE]
    assert len(texts) == RATE_LIMIT + 1 and texts[-1] == TOO_FAST
    run(poller)                                   # still within the minute: dropped without a reply
    assert len(client.replies) == RATE_LIMIT + 1
    clock.t += RATE_WINDOW                        # a minute later it works again
    run(poller)
    assert client.replies[-1][1] != TOO_FAST and len(client.replies) == RATE_LIMIT + 2


def test_rate_limit_is_per_chat_and_spares_the_owner(store):
    batch = ([update(i, STRANGER, "hi") for i in range(1, RATE_LIMIT + 10)]
             + [update(100 + i, OWNER, "/list") for i in range(RATE_LIMIT + 5)]
             + [update(200, ALICE, "/list")])
    poller, client = make_poller(store, [batch])
    run(poller)
    replies = [c for c, _ in client.replies]
    assert replies.count(STRANGER) == RATE_LIMIT + 1          # 20 answers + one "slow down"
    assert replies.count(OWNER) == RATE_LIMIT + 5             # the owner has no limit
    assert replies.count(ALICE) == 1                          # another chat isn't affected


# --- user cap -----------------------------------------------------------------

def test_user_cap_turns_new_people_away_politely(store):
    users = [3001, 3002]
    poller, client = make_poller(store, [[update(1, users[0], "/start"), update(2, users[1], "/all"),
                                          update(3, STRANGER, "/start"), update(4, STRANGER, "/privacy"),
                                          update(5, STRANGER, "/help")]], mode="public", max_users=2)
    run(poller)
    to_stranger = [t for c, t in client.replies if c == STRANGER]
    assert to_stranger[0] == USERS_FULL and to_stranger[1] == PRIVACY_TEXT and "/follow" in to_stranger[2]
    assert rows_about(store, STRANGER)["users"] == 0
    assert store.user_count() == 2


def test_user_cap_lets_in_owner_and_named_chats_and_frees_places(store):
    bot = CommandHandler(store, SOURCES, Access(owner=OWNER, mode="public", allowed=frozenset({ALICE})),
                         send=FakeNotifier().send, max_users=1)
    assert "Hi!" in bot.handle(3001, "/start")
    assert bot.handle(STRANGER, "/start") == USERS_FULL
    assert "Hi!" in bot.handle(ALICE, "/start")               # in ALLOWED_CHAT_IDS: always gets in
    bot.handle(OWNER, "/all")                                 # the owner isn't counted or capped
    assert store.user_count() == 2
    bot.handle(3001, "/stop")
    bot.handle(ALICE, "/stop")
    assert "Hi!" in bot.handle(STRANGER, "/start")            # a place is free again


def test_owner_is_told_once_at_80_percent(store):
    notifier = FakeNotifier()
    bot = CommandHandler(store, SOURCES, Access(owner=OWNER, mode="public"), send=notifier.send, max_users=5)
    for chat in (3001, 3002, 3003):
        bot.handle(chat, "/start")
    assert notifier.sent == []
    bot.handle(3004, "/start")                                # 4 of 5 = 80%
    assert notifier.sent == [cap_alert_text(4, 5)] and "4 of 5" in notifier.sent[0]
    bot.handle(3005, "/start")
    bot.handle(3001, "/list")
    bot.handle(3005, "/stop")                                 # 4 again: still no second message
    bot.handle(3005, "/start")
    assert len(notifier.sent) == 1
    for chat in (3005, 3004, 3003):                           # down to 2, below 70%
        bot.handle(chat, "/stop")
    bot.handle(3003, "/start")
    bot.handle(3004, "/start")                                # 80% again after a real drop: told again
    assert len(notifier.sent) == 2


def test_cap_warning_is_retried_if_it_could_not_be_sent(store):
    outcomes = [SendResult(ok=False, error="502 Bad Gateway")]
    notifier = FakeNotifier(outcomes=outcomes)
    bot = CommandHandler(store, SOURCES, Access(owner=OWNER, mode="public"), send=notifier.send, max_users=2)
    bot.handle(3001, "/start")                                # 50%: nothing
    bot.handle(3002, "/start")                                # 100%: warning fails
    assert notifier.sent == [] and store.get_state("user_cap_alert_sent") != "1"
    bot.handle(3002, "/stop")
    bot.handle(3002, "/start")                                # next join: sent
    assert notifier.sent == [cap_alert_text(2, 2)]


def test_max_users_setting():
    assert max_users_from_env(300, {}) == 300
    assert max_users_from_env(300, {"MAX_USERS": " 50 "}) == 50
    for bad in ("lots", "0", "-3"):
        with pytest.raises(AccessError):
            max_users_from_env(300, {"MAX_USERS": bad})


# --- empty pages ----------------------------------------------------------------

def test_a_page_that_goes_empty_counts_as_failed_and_warns_once(tmp_path):
    sources = make_sources(tmp_path, """
        sources:
          - name: Site A
            url: https://a.gov.in/
            selector: "#n li a"
    """)
    store = NoticeStore(tmp_path / "n.db")
    fetcher = FakeFetcher({"https://a.gov.in/": PAGE_A})
    run_once(sources, store, fetcher)                         # baseline
    fetcher.pages["https://a.gov.in/"] = b"<html><body>Maintenance</body></html>"
    for i in range(FAILURE_ALERT_THRESHOLD + 2):
        result = run_once(sources, store, fetcher, force=True)[0]
        assert result.error and "no notices" in result.error and result.new == []
    kinds = [item.kind for item in store.pending_outbox()]
    assert kinds == ["source_down"]                           # one warning, not one per check
    assert store.checks_between(store.last_checked("Site A").replace(year=2000))[1] == FAILURE_ALERT_THRESHOLD + 2
    store.mark_outbox_sent([item.id for item in store.pending_outbox()], message_id=1)   # the warning went out
    fetcher.pages["https://a.gov.in/"] = PAGE_A               # back: one "working again", nothing re-alerted
    result = run_once(sources, store, fetcher, force=True)[0]
    assert result.error is None and result.new == []
    assert [item.kind for item in store.pending_outbox()] == ["source_recovered"]


# --- plain text style ---------------------------------------------------------

def test_no_emojis_or_em_dashes_in_anything_users_read():
    """Bot messages, alerts, profile texts and the docs use plain text labels only."""
    import re
    from exam_alert import PROJECT_ROOT
    banned = re.compile("[\u2014\u2139\u26a0\u2705\u2795\ufe0f\u2600-\u27bf\U0001f300-\U0001faff]")
    files = sorted((PROJECT_ROOT / "exam_alert").rglob("*.py")) + [
        PROJECT_ROOT / name for name in ("scripts/set_bot_profile.py", "README.md", "PRIVACY.md", "TERMS.md")]
    found = [f"{f.name}:{n}: {line.strip()}" for f in files
             for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1) if banned.search(line)]
    assert found == []
