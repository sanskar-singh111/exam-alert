"""Per-user delivery: who gets what, per-chat edits, 403 handling, rate limits."""

from datetime import timedelta

import pytest

from exam_alert.alerts import dispatch
from exam_alert.models import Notice, utc_now
from exam_alert.storage import NoticeStore
from exam_alert.subscriptions import Access, Filters
from exam_alert.telegram import IDLE_RESET_SECONDS, RateLimiter, SendResult, TelegramNotifier

from .test_alerts import OWNER, SOURCES, FakeNotifier, fail, national, url_for

ALICE, BOB = 2001, 2002
ACCESS = Access(owner=OWNER, allowed=frozenset({ALICE, BOB}))
TITLE = "(06/2024) Document Verification (21-11-2026)"


class PerChatIds(FakeNotifier):
    """Like Telegram: message IDs count up separately in every chat, so they collide across chats."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.next_id: dict[int, int] = {}

    def send(self, chat_id, text, button=None):
        if not self.outcomes and chat_id not in self.blocked_chats:
            self.next_id[chat_id] = self.next_id.get(chat_id, 0) + 1
            self.outcomes.append(SendResult(ok=True, message_id=self.next_id[chat_id]))
        return super().send(chat_id, text, button)


@pytest.fixture
def store(tmp_path):
    s = NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER)
    for src in SOURCES:
        s.mark_baselined(src.name)
    yield s
    s.close()


def notice(region, title=TITLE, seen_at=None, category="Post-exam (answer keys, results)"):
    return Notice(title, url_for(region, "06/2024"), f"RRB {region}", seen_at=seen_at or utc_now(),
                  category=category)


# --- who gets what --------------------------------------------------------

def test_notice_goes_only_to_users_whose_filters_all_match(store):
    store.save_user(ALICE, Filters(cens=["06/2024"], regions=["RRB Mumbai"]))
    store.save_user(BOB, Filters(cens=["07/2024"]))
    store.add_new([notice("Mumbai")])
    n = PerChatIds()
    dispatch(store, n, SOURCES, ACCESS)
    assert len(n.texts_for(OWNER)) == 1 and len(n.texts_for(ALICE)) == 1 and n.texts_for(BOB) == []
    assert TITLE in n.texts_for(ALICE)[0]


def test_users_without_filters_get_nothing_and_all_gets_everything(store):
    store.save_user(ALICE, Filters())
    store.save_user(BOB, Filters(all=True))
    store.add_new([notice("Patna", title="(RPF 01/2024) Application (28-09-2026)", category=None)])
    n = PerChatIds()
    dispatch(store, n, SOURCES, ACCESS)
    assert n.texts_for(ALICE) == [] and len(n.texts_for(BOB)) == 1 and len(n.texts_for(OWNER)) == 1


def test_the_owner_gets_everything_whatever_their_own_filters_say(store):
    store.save_user(OWNER, Filters(cens=["01/2020"]))
    store.add_new([notice("Patna")])
    n = PerChatIds()
    dispatch(store, n, SOURCES, ACCESS)
    assert len(n.texts_for(OWNER)) == 1


def test_health_messages_and_check_ins_go_to_the_owner_only(store):
    store.save_user(ALICE, Filters(all=True))
    store.enqueue("heartbeat", detail="Daily check-in", wait_for_cycle=False)
    store.enqueue("source_down", "RRB Patna", '{"failures": 5, "error": "x"}', wait_for_cycle=False)
    n = PerChatIds()
    dispatch(store, n, SOURCES, ACCESS)
    assert n.texts_for(ALICE) == [] and len(n.texts_for(OWNER)) == 2      # each its own message
    assert "check-in" in n.texts_for(OWNER)[0] and "is failing" in n.texts_for(OWNER)[1]


def test_a_chat_no_longer_allowed_gets_nothing(store):
    store.save_user(ALICE, Filters(all=True))
    store.add_new([notice("Patna")])
    n = PerChatIds()
    dispatch(store, n, SOURCES, Access(owner=OWNER))          # private mode, ALICE not in the list any more
    assert n.texts_for(ALICE) == [] and len(n.texts_for(OWNER)) == 1


def test_only_notices_seen_after_joining_are_sent(store):
    store.add_new([notice("Patna")])
    dispatch(store, PerChatIds(), SOURCES, ACCESS)
    store.save_user(ALICE, Filters(all=True))                 # joins afterwards
    n = PerChatIds()
    dispatch(store, n, SOURCES, ACCESS)
    assert n.attempts == 0


# --- per-chat edits and late regions --------------------------------------

def test_second_region_edits_each_chats_own_message(store):
    store.save_user(ALICE, Filters(cens=["06/2024"]))
    now = utc_now()
    store.add_new([notice("Mumbai", seen_at=now)])
    n = PerChatIds()
    dispatch(store, n, SOURCES, ACCESS, now=now)
    # Both chats got message ID 1: they must stay apart.
    assert store.conn.execute("SELECT COUNT(*) FROM alert_messages WHERE message_id = 1").fetchone()[0] == 2

    store.add_new([notice("Patna", seen_at=now + timedelta(seconds=43))])
    report = dispatch(store, n, SOURCES, ACCESS, now=now + timedelta(seconds=45))
    assert n.attempts == 2 and report.edits_made == 2
    for chat in (OWNER, ALICE):
        [(mid, text)] = n.edits_for(chat)
        assert mid == 1 and "Regions: Mumbai, Patna" in text


def test_a_region_filtered_user_gets_a_new_alert_when_their_region_posts(store):
    store.save_user(ALICE, Filters(regions=["RRB Mumbai"]))
    now = utc_now()
    store.add_new([notice("Chandigarh", seen_at=now)])
    n = PerChatIds()
    dispatch(store, n, SOURCES, ACCESS, now=now)
    assert n.texts_for(ALICE) == []

    store.add_new([notice("Mumbai", seen_at=now + timedelta(minutes=1))])
    dispatch(store, n, SOURCES, ACCESS, now=now + timedelta(minutes=1))
    [alice] = n.texts_for(ALICE)
    assert "Region: Mumbai" in alice and "Chandigarh" not in alice
    assert "Chandigarh, Mumbai" in n.edits_for(OWNER)[0][1] and len(n.texts_for(OWNER)) == 1


def test_edits_are_debounced_per_chat_and_stop_after_three_hours(store):
    store.save_user(ALICE, Filters(all=True))
    now = utc_now()
    store.add_new([notice("Ajmer", seen_at=now)])
    n = PerChatIds()
    dispatch(store, n, SOURCES, ACCESS, now=now)
    store.add_new([notice("Bhopal", seen_at=now)])
    dispatch(store, n, SOURCES, ACCESS, now=now + timedelta(seconds=10))
    store.add_new([notice("Chennai", seen_at=now)])
    report = dispatch(store, n, SOURCES, ACCESS, now=now + timedelta(seconds=60))
    assert report.edits_waiting == 2 and len(n.edits_to) == 2          # 1 edit per chat so far

    later = now + timedelta(hours=3, minutes=1)                        # window over: a late-region alert each
    store.add_new([notice("Jammu", seen_at=later)])
    report = dispatch(store, n, SOURCES, ACCESS, now=later)
    assert report.late_regions == 2
    for chat in (OWNER, ALICE):
        assert "\nLate region: first alerted " in n.texts_for(chat)[-1]
        assert "\nRegion: Jammu\n" in n.texts_for(chat)[-1]


def test_nothing_is_sent_twice_after_a_restart(tmp_path):
    db = tmp_path / "n.db"
    with NoticeStore(db, owner_chat_id=OWNER) as s:
        for src in SOURCES:
            s.mark_baselined(src.name)
        s.save_user(ALICE, Filters(all=True))
        s.add_new([notice("Mumbai")])
        dispatch(s, PerChatIds(), SOURCES, ACCESS)
    with NoticeStore(db, owner_chat_id=OWNER) as s:
        assert s.add_new([notice("Mumbai")]) == []
        n = PerChatIds()
        dispatch(s, n, SOURCES, ACCESS)
        assert n.attempts == 0 and n.edit_attempts == 0


# --- failures -------------------------------------------------------------

def test_a_failed_send_to_one_user_is_retried_without_resending_to_others(store):
    store.save_user(ALICE, Filters(all=True))
    store.add_new([notice("Mumbai")])
    first = PerChatIds(outcomes=[SendResult(ok=True, message_id=1), fail()])   # owner ok, ALICE network error
    dispatch(store, first, SOURCES, ACCESS)
    assert len(first.texts_for(OWNER)) == 1 and first.texts_for(ALICE) == []
    assert store.count_deliveries(ALICE, "pending") == 1

    second = PerChatIds()
    dispatch(store, second, SOURCES, ACCESS)
    assert second.texts_for(OWNER) == [] and len(second.texts_for(ALICE)) == 1
    assert store.count_deliveries(ALICE, "sent") == 1


def test_blocked_user_is_skipped_and_kept_until_stop_or_30_days(store):
    store.save_user(ALICE, Filters(all=True))
    store.save_user(BOB, Filters(all=True))
    store.add_new([notice("Mumbai")])
    n = PerChatIds(blocked_chats={ALICE})
    report = dispatch(store, n, SOURCES, ACCESS)
    assert report.blocked == [ALICE]
    assert len(n.texts_for(OWNER)) == 1 and len(n.texts_for(BOB)) == 1      # others unaffected
    user = store.get_user(ALICE)
    assert user.blocked and user.filters.all                                   # data kept
    assert store.count_deliveries(ALICE, "pending") == 0

    store.add_new([notice("Patna", title="(07/2024) Exam Results (22-11-2026)")])
    attempts = n.attempts
    dispatch(store, n, SOURCES, ACCESS)
    assert n.attempts == attempts + 2                                          # owner + BOB only

    assert store.purge_blocked(days=30) == 0
    assert store.purge_blocked(days=30, now=utc_now() + timedelta(days=31)) == 1
    assert store.get_user(ALICE) is None and store.get_user(BOB) is not None
    assert store.conn.execute("SELECT COUNT(*) FROM deliveries WHERE chat_id = ?", (ALICE,)).fetchone()[0] == 0


def test_owner_blocking_the_bot_keeps_their_alerts_pending_and_others_still_get_theirs(store):
    store.save_user(ALICE, Filters(all=True))
    store.add_new([notice("Mumbai")])
    n = PerChatIds(blocked_chats={OWNER})
    dispatch(store, n, SOURCES, ACCESS)
    assert len(n.texts_for(ALICE)) == 1
    assert store.get_user(OWNER) is None and store.count_deliveries(OWNER, "pending") == 1


def test_edit_to_a_blocked_user_marks_them(store):
    store.save_user(ALICE, Filters(all=True))
    now = utc_now()
    store.add_new([notice("Mumbai", seen_at=now)])
    n = PerChatIds()
    dispatch(store, n, SOURCES, ACCESS, now=now)
    n.blocked_chats.add(ALICE)
    store.add_new([notice("Patna", seen_at=now)])
    report = dispatch(store, n, SOURCES, ACCESS, now=now + timedelta(minutes=1))
    assert report.edits_made == 1 and report.blocked == [ALICE] and store.get_user(ALICE).blocked


def test_stop_between_hand_out_and_send_sends_nothing(store):
    store.save_user(ALICE, Filters(all=True))
    store.add_new([notice("Mumbai")])
    store.hand_out(lambda rows, users: ([], {r.id: [OWNER, ALICE] for r in rows}))
    store.delete_user(ALICE)                       # /stop arrives right now
    n = PerChatIds()
    dispatch(store, n, SOURCES, ACCESS)
    assert n.texts_for(ALICE) == [] and len(n.texts_for(OWNER)) == 1


def test_a_stop_during_the_send_keeps_nothing(store):
    store.save_user(ALICE, Filters(all=True))
    store.add_new([notice("Mumbai")])

    class StopsWhileSending(PerChatIds):
        def send(self, chat_id, text, button=None):
            if chat_id == ALICE:
                store.delete_user(ALICE)
            return super().send(chat_id, text, button)

    dispatch(store, StopsWhileSending(), SOURCES, ACCESS)
    for table in ("users", "deliveries", "alert_messages"):
        assert store.conn.execute(f"SELECT COUNT(*) FROM {table} WHERE chat_id = ?", (ALICE,)).fetchone()[0] == 0


# --- Telegram limits and idle connections ---------------------------------

class Clock:
    def __init__(self):
        self.t = 1000.0
        self.sleeps: list[float] = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(round(s, 3))
        self.t += s


def test_one_message_per_chat_per_1_1_seconds():
    clock = Clock()
    limiter = RateLimiter(clock=clock, sleep=clock.sleep)
    limiter.wait(1)
    limiter.wait(1)
    limiter.wait(2)            # another chat doesn't wait for chat 1
    assert clock.sleeps == [1.1]


def test_at_most_25_messages_per_second_overall():
    clock = Clock()
    limiter = RateLimiter(clock=clock, sleep=clock.sleep)
    start = clock.t
    times = []
    for chat in range(60):
        limiter.wait(chat)
        times.append(clock.t)
    assert clock.t - start >= 2.0                   # 60 messages need at least 2 more seconds
    # No 1-second window holds more than 25 sends.
    assert max(sum(1 for u in times if t <= u < t + 1) for t in times) == 25


class _Adapter:
    def __init__(self):
        self.closed = 0

    def close(self):
        self.closed += 1


class _Session:
    def __init__(self):
        self.adapters = {"https://": _Adapter()}

    def post(self, url, json, timeout):
        class R:
            status_code = 200

            def json(self):
                return {"ok": True, "result": {"message_id": 1}}
        return R()


def test_idle_connections_are_dropped_before_the_next_request():
    clock = Clock()
    session = _Session()
    bot = TelegramNotifier("1:x", session=session, clock=clock, sleep=clock.sleep,
                           limiter=RateLimiter(clock=clock, sleep=clock.sleep), api_base="http://fake")
    bot.send(1, "a")
    closed = session.adapters["https://"].closed
    clock.t += 30
    bot.send(1, "b")
    assert session.adapters["https://"].closed == closed           # recently used: reused
    clock.t += IDLE_RESET_SECONDS + 1
    bot.send(1, "c")
    assert session.adapters["https://"].closed == closed + 1       # idle: fresh connection
