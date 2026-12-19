"""Bot commands, what gets stored about users, and the polling loop."""

import pytest

from exam_alert.commands import NOT_OPEN, OFFSET_KEY, CommandHandler, Poller, access_request_text
from exam_alert.models import Notice, utc_now
from exam_alert.storage import NoticeStore
from exam_alert.subscriptions import MAX_FOLLOWS, Access, Filters
from exam_alert.telegram import SendResult

from .test_alerts import OWNER, SOURCES, url_for

ALICE, BOB, STRANGER = 2001, 2002, 9999


@pytest.fixture
def store(tmp_path):
    s = NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER)
    yield s
    s.close()


@pytest.fixture
def bot(store):
    return CommandHandler(store, SOURCES, Access(owner=OWNER, allowed=frozenset({ALICE, BOB})))


def filters(store, chat):
    return store.get_user(chat).filters


# --- commands -------------------------------------------------------------

def test_start_creates_the_user_and_explains(bot, store):
    reply = bot.handle(ALICE, "/start")
    assert "/follow 06/2024" in reply and "Nothing chosen yet, so no alerts." in reply
    assert store.get_user(ALICE).filters == Filters()
    assert "Welcome back" in bot.handle(ALICE, "/start")
    assert "owner" in bot.handle(OWNER, "/start")


def test_follow_and_unfollow(bot, store):
    reply = bot.handle(ALICE, "/follow 06/2024")
    assert "Following 06/2024" in reply and "CEN: 06/2024 (1/20)" in reply
    bot.handle(ALICE, "/follow CEN 7/2024, RPF 01/2024 06/2024")
    assert filters(store, ALICE).cens == ["06/2024", "07/2024", "RPF 01/2024"]
    assert "already follow" in bot.handle(ALICE, "/follow 06/2024")
    assert "weren't following 09/2024" in bot.handle(ALICE, "/unfollow 09/2024")
    assert "Stopped following 07/2024" in bot.handle(ALICE, "/unfollow 07/2024")
    assert filters(store, ALICE).cens == ["06/2024", "RPF 01/2024"]
    bot.handle(ALICE, "/unfollow all")
    assert filters(store, ALICE).cens == []


def test_follow_errors_are_friendly_and_change_nothing(bot, store):
    assert "Which exam?" in bot.handle(ALICE, "/follow")
    assert "couldn't read “NTPC” as an exam" in bot.handle(ALICE, "/follow NTPC")
    assert "couldn't read" in bot.handle(ALICE, "/follow 06/2024 banana")
    assert store.get_user(ALICE) is None
    # Echoed text is escaped, so it can't break the HTML of the reply.
    assert "&lt;b&gt;" in bot.handle(ALICE, "/follow <b>x</b>")


def test_at_most_20_follows(bot, store):
    bot.handle(ALICE, "/follow " + " ".join(f"{i:02d}/2025" for i in range(1, MAX_FOLLOWS + 1)))
    assert len(filters(store, ALICE).cens) == MAX_FOLLOWS
    reply = bot.handle(ALICE, "/follow 01/2026")
    assert "up to 20" in reply and len(filters(store, ALICE).cens) == MAX_FOLLOWS
    assert "up to 20" in bot.handle(BOB, "/follow " + " ".join(f"{i:02d}/2024" for i in range(1, 22)))


def test_region_matching_is_case_insensitive_with_suggestions(bot, store):
    assert "Added Mumbai" in bot.handle(ALICE, "/region mUMBAI")
    bot.handle(ALICE, "/region RRB Patna, bangalore")          # source name, old city name
    assert filters(store, ALICE).regions == ["RRB Mumbai", "RRB Patna", "RRB Bengaluru"]
    assert "Did you mean: Mumbai" in bot.handle(ALICE, "/region Mumbia")
    assert "Did you mean: Secunderabad" in bot.handle(ALICE, "/region secund")
    assert "The regions are: Ahmedabad, Ajmer" in bot.handle(ALICE, "/region Xyzzy")
    assert "Which region?" in bot.handle(ALICE, "/region")
    assert "Removed Patna" in bot.handle(ALICE, "/unregion patna")
    assert "wasn't in your list" in bot.handle(ALICE, "/unregion Malda")
    bot.handle(ALICE, "/unregion all")
    assert filters(store, ALICE).regions == []


def test_category(bot, store):
    assert "Stage set to Post-exam" in bot.handle(ALICE, "/category post")
    bot.handle(ALICE, "/category exam pre")
    assert filters(store, ALICE).categories == ["pre", "exam"]
    assert "don't know the stage" in bot.handle(ALICE, "/category soon")
    assert filters(store, ALICE).categories == ["pre", "exam"]
    bot.handle(ALICE, "/category all")
    assert filters(store, ALICE).categories == []


def test_all_clears_filters_and_a_new_filter_turns_all_off(bot, store):
    bot.handle(ALICE, "/follow 06/2024")
    bot.handle(ALICE, "/all")
    assert filters(store, ALICE) == Filters(all=True)
    assert "Every notice from RRB." in bot.handle(ALICE, "/list")
    assert "no longer get everything" in bot.handle(ALICE, "/region Mumbai")
    assert filters(store, ALICE) == Filters(regions=["RRB Mumbai"])


def test_list_shows_every_filter(bot):
    bot.handle(ALICE, "/follow 06/2024")
    bot.handle(ALICE, "/region Mumbai")
    bot.handle(ALICE, "/category post")
    reply = bot.handle(ALICE, "/list")
    assert "CEN: 06/2024" in reply and "Region: Mumbai" in reply and "Stage: Post-exam" in reply
    assert "must match <b>all</b>" in reply
    assert "Nothing chosen yet, so no alerts." in bot.handle(BOB, "/list")


def test_unknown_commands_and_plain_text(bot):
    assert "don't know /foo" in bot.handle(ALICE, "/foo")
    assert "only understand commands" in bot.handle(ALICE, "hello there")
    assert "Following 06/2024" in bot.handle(ALICE, "/follow@ResultPing_bot 06/2024")
    assert "/category" in bot.handle(ALICE, "/help")


def test_stop_deletes_everything_about_the_user(bot, store):
    bot.handle(ALICE, "/all")
    bot.handle(BOB, "/all")
    store.add_new([Notice("(06/2024) Exam Results (21-11-2026)", url_for("Mumbai"), "RRB Mumbai")])
    store.hand_out(lambda rows, users: ([], {r.id: [OWNER, ALICE, BOB] for r in rows}))
    for chat in (OWNER, ALICE, BOB):
        nid = store.conn.execute("SELECT notice_id FROM deliveries WHERE chat_id = ?", (chat,)).fetchone()[0]
        store.record_alert_message(chat, 5, "h", ["k"], "text", [nid])

    reply = bot.handle(ALICE, "/stop")
    assert "deleted everything" in reply
    for table in ("users", "deliveries", "alert_messages"):
        assert store.conn.execute(f"SELECT COUNT(*) FROM {table} WHERE chat_id = ?", (ALICE,)).fetchone()[0] == 0
    assert store.get_user(BOB) is not None and store.count_deliveries(BOB) == 1      # others untouched
    assert store.count_deliveries(OWNER) == 1


def test_owner_stop_keeps_alert_history(bot, store):
    bot.handle(OWNER, "/follow 06/2024")
    store.add_new([Notice("(06/2024) Exam Results (21-11-2026)", url_for("Mumbai"), "RRB Mumbai")])
    store.hand_out(lambda rows, users: ([], {r.id: [OWNER] for r in rows}))
    reply = bot.handle(OWNER, "/stop")
    assert "still get every notice" in reply
    assert store.get_user(OWNER) is None and store.count_deliveries(OWNER) == 1


def test_only_chat_id_filters_times_and_blocked_flag_are_stored(bot, store):
    cols = [r[1] for r in store.conn.execute("PRAGMA table_info(users)")]
    assert cols == ["chat_id", "filters", "created_at", "updated_at", "blocked"]
    bot.handle(ALICE, "/region Xyzzy-secret-place")
    bot.handle(ALICE, "hello my name is Alice")
    bot.handle(ALICE, "/follow 06/2024")
    dump = "\n".join(store.conn.iterdump())
    assert "Xyzzy" not in dump and "Alice" not in dump and "hello" not in dump


# --- polling --------------------------------------------------------------

class FakeClient:
    """Stands in for TelegramNotifier in the poller."""

    def __init__(self, batches):
        self.batches = list(batches)
        self.calls: list[tuple] = []
        self.replies: list[tuple[int, str]] = []

    def get_updates(self, offset, timeout=25):
        self.calls.append((offset, timeout))
        return self.batches.pop(0) if self.batches else []

    def send(self, chat_id, text):
        self.replies.append((chat_id, text))
        return SendResult(ok=True, message_id=len(self.replies))


def update(uid, chat_id, text, chat_type="private"):
    return {"update_id": uid, "message": {"message_id": uid, "chat": {"id": chat_id, "type": chat_type},
                                          "from": {"id": chat_id, "first_name": "Someone", "username": "someone"},
                                          "text": text}}


def make_poller(store, client, mode="private"):
    access = Access(owner=OWNER, mode=mode, allowed=frozenset({ALICE}))
    return Poller(client, store, CommandHandler(store, SOURCES, access), access)


def test_first_start_skips_old_messages_then_answers_new_ones(store):
    client = FakeClient([[update(10, ALICE, "hi from yesterday")],       # backlog (offset=-1 call)
                         [update(11, ALICE, "/start"), update(12, ALICE, "/follow 06/2024")]])
    poller = make_poller(store, client)
    assert poller.poll_once() == 2
    assert client.calls[0] == (-1, 0) and client.calls[1][0] == 11
    assert [c for c, _ in client.replies] == [ALICE, ALICE]
    assert "Following 06/2024" in client.replies[1][1]
    assert store.get_state(OFFSET_KEY) == "13"
    poller.poll_once()                                                    # next call confirms them
    assert client.calls[-1][0] == 13


def test_private_mode_refuses_strangers_and_stores_nothing(store):
    client = FakeClient([[], [update(1, STRANGER, "/start"), update(2, STRANGER, "/all")]])
    poller = make_poller(store, client)
    poller.poll_once()
    poller.poll_once()
    assert client.replies == [(STRANGER, NOT_OPEN), (OWNER, access_request_text(STRANGER)), (STRANGER, NOT_OPEN)]
    assert store.get_user(STRANGER) is None


def test_public_mode_lets_anyone_in(store):
    client = FakeClient([[], [update(1, STRANGER, "/all")]])
    poller = make_poller(store, client, mode="public")
    poller.poll_once()
    poller.poll_once()
    assert store.get_user(STRANGER).filters.all


def test_groups_and_channels_are_ignored(store):
    client = FakeClient([[], [update(1, -100123, "/all", chat_type="group"),
                              update(2, -100456, "/all", chat_type="supergroup"),
                              {"update_id": 3, "channel_post": {"chat": {"id": -1009, "type": "channel"}}}]])
    poller = make_poller(store, client, mode="public")
    poller.poll_once()
    poller.poll_once()
    assert client.replies == [] and store.users() == []
    assert store.get_state(OFFSET_KEY) == "4"


def test_a_message_from_a_blocked_user_unblocks_them(store):
    store.save_user(ALICE, Filters(all=True))
    store.mark_blocked(ALICE)
    assert store.get_user(ALICE).blocked
    client = FakeClient([[], [update(1, ALICE, "/list")]])
    poller = make_poller(store, client)
    poller.poll_once()
    poller.poll_once()
    assert not store.get_user(ALICE).blocked and store.get_user(ALICE).filters.all


def test_a_crashing_update_does_not_stop_the_others(store, monkeypatch):
    client = FakeClient([[], [update(1, ALICE, "/list"), update(2, ALICE, "/all")]])
    poller = make_poller(store, client)
    calls = {"n": 0}
    real = poller.handler.handle

    def flaky(chat, text):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return real(chat, text)

    monkeypatch.setattr(poller.handler, "handle", flaky)
    poller.poll_once()
    poller.poll_once()
    assert store.get_user(ALICE).filters.all and store.get_state(OFFSET_KEY) == "3"
