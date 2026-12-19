"""The owner's commands (/allow, /deny, /users, /status) and access requests from strangers."""

import logging
from datetime import timedelta

import pytest

from exam_alert.alerts import dispatch
from exam_alert.commands import (ACCESS_REQUEST_EVERY, NOT_OPEN, WELCOME_ALLOWED, CommandHandler, Poller,
                                 access_request_text)
from exam_alert.models import Notice, utc_now
from exam_alert.storage import NoticeStore
from exam_alert.subscriptions import Access, Filters
from exam_alert.telegram import SendResult

from .test_alerts import OWNER, SOURCES, FakeNotifier, url_for
from .test_commands import FakeClient, update

ALICE, BOB, STRANGER = 2001, 2002, 9999
TITLE = "(06/2024) Document Verification (21-11-2026)"


@pytest.fixture
def store(tmp_path):
    s = NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER)
    for src in SOURCES:
        s.mark_baselined(src.name)
    yield s
    s.close()


@pytest.fixture
def access():
    return Access(owner=OWNER, allowed=frozenset({ALICE}))      # ALICE is in ALLOWED_CHAT_IDS (.env)


@pytest.fixture
def notifier():
    return FakeNotifier()


@pytest.fixture
def bot(store, access, notifier):
    return CommandHandler(store, SOURCES, access, send=notifier.send, version="abc1234 (2 Dec 2026)")


def notice(region="Mumbai", title=TITLE):
    return Notice(title, url_for(region, "06/2024"), f"RRB {region}", seen_at=utc_now(),
                  category="Post-exam (answer keys, results)")


def rows_about(store, chat):
    return {t: store.conn.execute(f"SELECT COUNT(*) FROM {t} WHERE chat_id = ?", (chat,)).fetchone()[0]
            for t in ("users", "deliveries", "alert_messages", "access_list")}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def poller_for(store, access, batches, clock=None):
    client = FakeClient([[]] + batches)          # the first call is the skipped backlog
    poller = Poller(client, store, CommandHandler(store, SOURCES, access, version="x"), access,
                    clock=clock or Clock())
    return poller, client


def run(poller, n):
    for _ in range(n):
        poller.poll_once()


# --- access requests ------------------------------------------------------

def test_stranger_start_sends_one_access_request_per_24_hours(store, access):
    clock = Clock()
    poller, client = poller_for(store, access, [
        [update(1, STRANGER, "/start")], [update(2, STRANGER, "/start")], [update(3, STRANGER, "/all")],
        [update(4, STRANGER, "/start")]], clock)
    run(poller, 1)
    assert client.replies == [(STRANGER, NOT_OPEN), (OWNER, access_request_text(STRANGER))]
    assert access_request_text(STRANGER) == (f"Access request from chat <code>{STRANGER}</code>. "
                                             f"Reply <code>/allow {STRANGER}</code>")
    clock.t += ACCESS_REQUEST_EVERY - 60                 # again within 24 h, and a non-/start command
    run(poller, 2)
    assert [c for c, _ in client.replies] == [STRANGER, OWNER, STRANGER, STRANGER]
    clock.t += 120                                       # 24 h later: one new request
    run(poller, 1)
    assert [c for c, _ in client.replies][-2:] == [STRANGER, OWNER]
    # Nothing about the stranger was stored anywhere.
    assert rows_about(store, STRANGER) == {"users": 0, "deliveries": 0, "alert_messages": 0, "access_list": 0}
    assert str(STRANGER) not in "\n".join(store.conn.iterdump())


def test_each_stranger_gets_their_own_request(store, access):
    poller, client = poller_for(store, access, [[update(1, STRANGER, "/start"), update(2, 7777, "/start")]])
    run(poller, 1)
    assert [t for c, t in client.replies if c == OWNER] == [access_request_text(STRANGER), access_request_text(7777)]


def test_a_failed_request_is_tried_again_on_the_next_start(store, access):
    poller, client = poller_for(store, access, [[update(1, STRANGER, "/start")], [update(2, STRANGER, "/start")]])
    real = client.send
    client.send = lambda chat, text: SendResult(ok=False, error="503") if chat == OWNER else real(chat, text)
    run(poller, 1)
    client.send = real
    run(poller, 1)
    assert [t for c, t in client.replies if c == OWNER] == [access_request_text(STRANGER)]


# --- non-owners can't use owner commands -----------------------------------

@pytest.mark.parametrize("command", ["/allow 9999", "/deny 2002", "/users", "/users ids", "/status",
                                     "/allow@ResultPing_bot 9999"])
def test_owner_commands_look_unknown_to_everyone_else(bot, store, access, command):
    store.save_user(BOB, Filters(all=True))
    access.grant(BOB)
    name = command.split()[0][1:].split("@")[0]
    reply = bot.handle(ALICE, command)
    assert reply == f"Sorry, I don't know /{name}. Send /help to see what I can do."
    # ...and they did nothing.
    assert not access.can_use(STRANGER) and access.can_use(BOB) and store.get_user(BOB) is not None
    assert store.access_entries() == {}


def test_help_lists_owner_commands_only_for_the_owner(bot):
    assert "/allow" in bot.handle(OWNER, "/help") and "/status" in bot.handle(OWNER, "/help")
    for word in ("/allow", "/deny", "/users", "/status", "Owner"):
        assert word not in bot.handle(ALICE, "/help")


def test_poller_logs_owner_commands_from_others_as_unknown(store, access, caplog):
    poller, client = poller_for(store, access, [[update(1, ALICE, "/status"), update(2, OWNER, "/status"),
                                                 update(3, STRANGER, "/allow 9999")]])
    with caplog.at_level(logging.INFO, logger="exam_alert.commands"):
        run(poller, 1)
    assert f"Chat {ALICE}: (unknown command)" in caplog.text and f"Chat {OWNER}: /status" in caplog.text
    assert client.replies[2] == (STRANGER, NOT_OPEN) and not access.can_use(STRANGER)
    assert len(client.replies) == 3                    # /allow from a stranger: no access request either


# --- /allow ---------------------------------------------------------------

def test_allow_works_at_once_sends_a_welcome_and_survives_a_restart(bot, store, access, notifier, tmp_path):
    reply = bot.handle(OWNER, f"/allow {STRANGER}")
    assert f"Chat {STRANGER} can use the bot now" in reply and "sent them a welcome" in reply
    assert notifier.texts_for(STRANGER) == [WELCOME_ALLOWED]
    for cmd in ("/follow", "/region", "/all"):
        assert cmd in WELCOME_ALLOWED
    assert access.can_use(STRANGER) and store.access_entries() == {STRANGER: True}
    assert store.get_user(STRANGER) is None                       # nothing about them until they use it
    assert "can already use" in bot.handle(OWNER, f"/allow {STRANGER}")
    assert "can already use" in bot.handle(OWNER, f"/allow {ALICE}")          # already in .env
    assert notifier.texts_for(STRANGER) == [WELCOME_ALLOWED]                    # no second welcome
    # After a restart the database still says so.
    restarted = Access(owner=OWNER)
    with NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER) as fresh:
        restarted.load(fresh.access_entries())
    assert restarted.can_use(STRANGER)


def test_allowed_user_can_follow_and_gets_matching_notices_without_a_restart(store, access):
    """One Access object is shared by the command thread and the alert thread, as in the app."""
    poller, client = poller_for(store, access, [[update(1, OWNER, f"/allow {STRANGER}")],
                                                [update(2, STRANGER, "/follow 06/2024")]])
    run(poller, 2)
    assert client.replies[0] == (STRANGER, WELCOME_ALLOWED)
    assert "Following 06/2024" in client.replies[-1][1]
    store.add_new([notice("Mumbai"), notice("Patna", title="(07/2024) Exam Results (21-11-2026)")])
    n = FakeNotifier()
    dispatch(store, n, SOURCES, access)
    assert len(n.texts_for(STRANGER)) == 1 and TITLE in n.texts_for(STRANGER)[0]
    assert "07/2024" not in n.texts_for(STRANGER)[0]


def test_allow_reports_a_welcome_that_could_not_be_sent(store, access):
    bot = CommandHandler(store, SOURCES, access, send=FakeNotifier(blocked_chats=[STRANGER]).send, version="x")
    reply = bot.handle(OWNER, f"/allow {STRANGER}")
    assert "couldn't be sent" in reply and "403" in reply and access.can_use(STRANGER)


@pytest.mark.parametrize("args", ["", "abc", "-100123", "12 34", "1234567890123456"])
def test_allow_and_deny_need_a_chat_id(bot, store, args):
    assert "Which chat?" in bot.handle(OWNER, f"/allow {args}")
    assert "Which chat?" in bot.handle(OWNER, f"/deny {args}")
    assert store.access_entries() == {}


def test_the_owner_cannot_be_allowed_or_denied(bot, access):
    assert "own chat" in bot.handle(OWNER, f"/allow {OWNER}")
    assert "own chat" in bot.handle(OWNER, f"/deny {OWNER}")
    assert access.can_use(OWNER)


# --- /deny ----------------------------------------------------------------

def _user_with_history(store, chat):
    store.save_user(chat, Filters(all=True))
    store.add_new([notice("Mumbai", title=f"(0{chat % 9 + 1}/2024) Exam Results (21-11-2026)")])
    store.hand_out(lambda rows, users: ([], {r.id: [OWNER, chat] for r in rows}))
    nid = store.conn.execute("SELECT notice_id FROM deliveries WHERE chat_id = ?", (chat,)).fetchone()[0]
    store.record_alert_message(chat, 5, "h", ["k"], "text", [nid])


def test_deny_deletes_everything_like_stop_and_stops_all_sends(bot, store, access):
    bot.handle(OWNER, f"/allow {BOB}")
    _user_with_history(store, BOB)
    store.add_new([notice("Patna")])
    store.hand_out(lambda rows, users: ([], {r.id: [OWNER, BOB] for r in rows}))     # one waiting for BOB
    assert store.count_deliveries(BOB, "pending") == 1

    reply = bot.handle(OWNER, f"/deny {BOB}")
    assert "denied" in reply and "deleted everything" in reply
    assert rows_about(store, BOB) == {"users": 0, "deliveries": 0, "alert_messages": 0, "access_list": 0}
    assert not access.can_use(BOB)
    # Nothing goes out to them any more: not the waiting notice, not a new one, no edits.
    store.add_new([notice("Ajmer", title="(08/2024) Exam Results (21-11-2026)")])
    n = FakeNotifier()
    dispatch(store, n, SOURCES, access)
    assert n.texts_for(BOB) == [] and n.edits_for(BOB) == [] and n.texts_for(OWNER)
    assert "wasn't allowed" in bot.handle(OWNER, f"/deny {BOB}")


def test_denied_user_gets_not_open_and_their_commands_store_nothing(store, access):
    access.grant(BOB)
    poller, client = poller_for(store, access, [[update(1, BOB, "/all")], [update(2, OWNER, f"/deny {BOB}")],
                                                [update(3, BOB, "/follow 06/2024"), update(4, BOB, "/start")]])
    run(poller, 3)
    assert client.replies[-3:] == [(BOB, NOT_OPEN), (BOB, NOT_OPEN), (OWNER, access_request_text(BOB))]
    assert store.get_user(BOB) is None


def test_deny_wins_over_env_list_and_allow_undoes_it(bot, store, access, tmp_path):
    bot.handle(ALICE, "/all")
    reply = bot.handle(OWNER, f"/deny {ALICE}")
    assert "ALLOWED_CHAT_IDS" in reply and not access.can_use(ALICE)
    assert store.get_user(ALICE) is None and store.access_entries() == {ALICE: False}
    restarted = Access(owner=OWNER, allowed=frozenset({ALICE}))
    restarted.load(store.access_entries())
    assert not restarted.can_use(ALICE)
    bot.handle(OWNER, f"/allow {ALICE}")
    assert access.can_use(ALICE) and store.access_entries() == {ALICE: True}


def test_deny_in_public_mode_keeps_them_out(store, notifier):
    access = Access(owner=OWNER, mode="public")
    bot = CommandHandler(store, SOURCES, access, send=notifier.send, version="x")
    bot.handle(STRANGER, "/all")
    bot.handle(OWNER, f"/deny {STRANGER}")
    assert not access.can_use(STRANGER) and access.can_use(7777)


# --- /users ---------------------------------------------------------------

def test_users_shows_counts_and_ids_only_when_asked(bot, store, access):
    bot.handle(OWNER, f"/allow {BOB}")
    bot.handle(OWNER, "/allow 3003")
    bot.handle(ALICE, "/all")
    bot.handle(BOB, "/start")                                   # no filters yet
    store.save_user(4004, Filters(all=True))
    store.mark_blocked(4004)
    reply = bot.handle(OWNER, "/users")
    assert "Total: 3" in reply and "Allowed: 3 (1 in .env, 2 with /allow)" in reply
    assert "With active filters: 1" in reply and "Blocked the bot: 1" in reply
    for chat in (ALICE, BOB, 3003, 4004, OWNER):
        assert str(chat) not in reply
    ids = bot.handle(OWNER, "/users ids")
    assert f"<code>{ALICE}</code> (.env)" in ids and f"<code>{BOB}</code> (/allow)" in ids
    assert f"<code>{BOB}</code> (no filters)" in ids and "<code>4004</code> (blocked)" in ids
    assert str(OWNER) not in ids
    assert "/users ids" in bot.handle(OWNER, "/users everything")


# --- /status --------------------------------------------------------------

def test_today_ist_counts_checks_from_midnight_ist(store):
    """Midnight IST is 18:30 UTC the day before; checks after it count, whatever the clock says now."""
    from datetime import datetime, timezone
    from exam_alert.alerts import IST
    utc = timezone.utc
    store.record_check("RRB Mumbai", ok=True, when=datetime(2026, 12, 10, 18, 0, tzinfo=utc))   # 23:30 IST, 10 Dec
    store.record_check("RRB Mumbai", ok=True, when=datetime(2026, 12, 10, 20, 0, tzinfo=utc))   # 01:30 IST, 11 Dec
    store.record_check("RRB Patna", ok=False, error="timeout",
                       when=datetime(2026, 12, 11, 2, 0, tzinfo=utc))                        # 07:30 IST, 11 Dec
    midnight_ist = datetime(2026, 12, 11, tzinfo=IST)
    assert store.checks_between(midnight_ist, datetime(2026, 12, 12, tzinfo=IST)) == (2, 1)


def test_status_has_everything_the_owner_needs(bot, store, tmp_path):
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "notices-2026-12-01.db.gz").write_bytes(b"x" * 10)
    (backups / "notices-2026-12-02.db.gz").write_bytes(b"x" * 2048)
    store.record_check("RRB Mumbai", ok=True)
    store.record_check("RRB Patna", ok=False, error="timeout")
    store.record_check("RRB Patna", ok=True, when=utc_now() - timedelta(days=2))   # not today
    bot.started_at = utc_now() - timedelta(hours=26, minutes=5)
    reply = bot.handle(OWNER, "/status")
    assert "<b>Running</b>\nApp: up 1 d 2 h (since " in reply
    assert "Code: abc1234 (2 Dec 2026)" in reply
    assert "<b>Today (IST)</b>\nChecks: 2 (1 failed)" in reply
    assert "Last alert: none yet" in reply
    assert "Last backup: notices-2026-12-02.db.gz (2.0 KB)" in reply
    assert "Database: " in reply and "Disk free: " in reply

    _user_with_history(store, BOB)
    assert "Last alert: none yet" not in bot.handle(OWNER, "/status")


def test_status_when_there_is_no_backup_yet(bot):
    assert "Last backup: none found" in bot.handle(OWNER, "/status")


def test_code_version_comes_from_git():
    from exam_alert.status import code_version
    version = code_version()
    assert version != "unknown" and len(version.split()[0]) >= 7


# --- the owner always gets everything --------------------------------------

def test_owner_filters_never_reduce_what_the_owner_gets(bot, store, access):
    for command in ("/follow 01/2020", "/region Malda", "/category pre"):
        assert "you get every notice" in bot.handle(OWNER, command)
    store.add_new([notice("Mumbai"), notice("Patna", title="(RPF 02/2025) Admit Card (21-11-2026)")])
    n = FakeNotifier()
    dispatch(store, n, SOURCES, access)
    owner_text = "\n".join(n.texts_for(OWNER))
    assert TITLE in owner_text and "(RPF 02/2025) Admit Card" in owner_text
    bot.handle(OWNER, "/stop")                    # even with no users row at all
    store.add_new([notice("Ajmer", title="(09/2024) Exam Results (21-11-2026)")])
    n = FakeNotifier()
    dispatch(store, n, SOURCES, access)
    assert "(09/2024) Exam Results" in "\n".join(n.texts_for(OWNER))
