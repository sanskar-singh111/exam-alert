"""End to end over HTTP against the fake Telegram server: commands in, alerts and edits out.

Real code paths: the long-polling Poller thread, CommandHandler, check_source, dispatch and
TelegramNotifier with its rate limiter. Only Telegram (fake server) and the RRB pages
(FakeFetcher) are stand-ins.
"""

import html
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from exam_alert.commands import NOT_OPEN, CommandHandler, Poller, access_request_text
from exam_alert.scheduler import Runner
from exam_alert.storage import NoticeStore
from exam_alert.subscriptions import Access
from exam_alert.telegram import RateLimiter, TelegramNotifier

from .conftest import FakeFetcher
from .fake_telegram import FakeTelegram
from .test_alerts import SOURCES, url_for

OWNER, USER_A, USER_B, STRANGER = 1000, 2001, 2002, 9999
NOTICE = "(06/2024) Document Verification (29-11-2026)"
OTHER = "(07/2024) Exam Results (29-11-2026)"
OLD = "(01/2024) Selection List (01-11-2026)"


def page(*titles_and_regions):
    items = "".join(f'<li><a href="{html.escape(url_for(region, "06/2024") + "&t=" + str(abs(hash(t))))}">'
                    f"{html.escape(t)}</a></li>" for t, region in titles_and_regions)
    return f"<html><body><ul>{items}</ul></body></html>".encode()


@pytest.fixture
def fake():
    with FakeTelegram() as f:
        yield f


def test_two_users_with_different_filters(tmp_path, fake):
    access = Access(owner=OWNER, allowed=frozenset({USER_A, USER_B}))
    limiter = RateLimiter()
    db = tmp_path / "notices.db"
    store = NoticeStore(db, owner_chat_id=OWNER)
    command_store = NoticeStore(db, owner_chat_id=OWNER)
    poller = Poller(TelegramNotifier(fake.token, limiter=limiter, api_base=fake.url), command_store,
                    CommandHandler(command_store, SOURCES, access), access, poll_timeout=1)
    pages = {s.url: page((OLD, s.label)) for s in SOURCES}
    fetcher = FakeFetcher(pages)
    runner = Runner(SOURCES, store, fetcher, TelegramNotifier(fake.token, limiter=limiter, api_base=fake.url),
                    access, poller)
    poller.start()
    try:
        # Messages sent before the bot first listens are skipped on purpose; wait for it.
        assert fake.wait_for(lambda: sum(m == "getUpdates" for m, _, _ in fake.calls) >= 2)
        # --- people set up their filters through the bot --------------------
        for chat, text in [(USER_A, "/start"), (USER_A, "/follow 06/2024"),
                           (USER_B, "/start"), (USER_B, "/follow 07/2024"), (USER_B, "/region mumbai"),
                           (STRANGER, "/start"), (OWNER, "/list")]:
            fake.user_says(chat, text)
        assert fake.wait_for(lambda: len(fake.messages) == 8), [m.text for m in fake.messages]
        assert "Following 06/2024" in fake.to(USER_A)[1].text
        assert "Region: Mumbai" in fake.to(USER_B)[2].text
        assert fake.to(STRANGER)[0].text == NOT_OPEN
        assert [m.text for m in fake.to(OWNER)][0] == access_request_text(STRANGER)
        assert "owner" in fake.to(OWNER)[1].text
        assert command_store.get_user(STRANGER) is None
        replies_before = len(fake.messages)

        # --- first check of every region: baseline, nothing sent -------------
        for src in SOURCES:
            runner._check(src)
        assert len(fake.messages) == replies_before

        # --- the notice appears on Mumbai: matches only A (B follows 07/2024) --
        mumbai, patna = SOURCES[13], SOURCES[15]
        assert (mumbai.label, patna.label) == ("Mumbai", "Patna")
        fetcher.pages[mumbai.url] = page((OLD, "Mumbai"), (NOTICE, "Mumbai"))
        runner._check(mumbai)
        owner_alert, a_alert = fake.to(OWNER)[-1], fake.to(USER_A)[-1]
        assert NOTICE in owner_alert.text and NOTICE in a_alert.text
        assert "Region: Mumbai" in owner_alert.text and "Region: Mumbai" in a_alert.text
        button = owner_alert.markup["inline_keyboard"][0][0]
        assert button["text"] == "Open notice" and button["url"].startswith("https://")
        assert a_alert.markup == owner_alert.markup and "http" not in owner_alert.text
        assert all(NOTICE not in m.text for m in fake.to(USER_B))
        assert len(fake.messages) == replies_before + 2

        # --- the same notice on a second region: both messages are edited -----
        fetcher.pages[patna.url] = page((OLD, "Patna"), (NOTICE, "Patna"))
        runner._check(patna)
        assert owner_alert.edits and a_alert.edits
        assert "Regions: Mumbai, Patna" in owner_alert.edits[-1]
        assert "Regions: Mumbai, Patna" in a_alert.edits[-1]
        assert owner_alert.edit_markups[-1] == owner_alert.markup     # the button survives the edit
        assert a_alert.edit_markups[-1] == a_alert.markup
        assert len(fake.messages) == replies_before + 2                   # edits, no new messages
        assert all(NOTICE not in m.text for m in fake.to(USER_B))

        # --- B blocks the bot; a notice B wants is not resent and B is marked --
        fake.block(USER_B)
        fetcher.pages[mumbai.url] = page((OLD, "Mumbai"), (NOTICE, "Mumbai"), (OTHER, "Mumbai"))
        runner._check(mumbai)
        assert OTHER in fake.to(OWNER)[-1].text and all(OTHER not in m.text for m in fake.to(USER_A))
        assert store.get_user(USER_B).blocked
        b_tries = sum(1 for m, c, _ in fake.calls if c == USER_B and m == "sendMessage")
        runner._dispatch()
        assert sum(1 for m, c, _ in fake.calls if c == USER_B and m == "sendMessage") == b_tries

        # --- A leaves with /stop: everything about A is deleted ---------------
        fake.user_says(USER_A, "/stop")
        assert fake.wait_for(lambda: "deleted everything" in fake.to(USER_A)[-1].text)
        for table in ("users", "deliveries", "alert_messages"):
            assert store.conn.execute(f"SELECT COUNT(*) FROM {table} WHERE chat_id = ?",
                                      (USER_A,)).fetchone()[0] == 0

        # --- Telegram limits: never two messages to one chat within a second --
        for chat in (OWNER, USER_A, USER_B):
            times = [t for m, c, t in fake.calls if c == chat and m in ("sendMessage", "editMessageText")]
            assert all(b - a >= 1.0 for a, b in zip(times, times[1:])), (chat, times)
    finally:
        poller.stop(wait=5)
        store.close()
        command_store.close()


def test_owner_lets_a_stranger_in_then_takes_them_out_again(tmp_path, fake):
    """unknown /start -> owner gets a request -> /allow -> welcome, /follow -> notice -> /deny -> nothing."""
    access = Access(owner=OWNER)                          # private mode, nobody in ALLOWED_CHAT_IDS
    limiter = RateLimiter()
    db = tmp_path / "notices.db"
    store = NoticeStore(db, owner_chat_id=OWNER)
    command_store = NoticeStore(db, owner_chat_id=OWNER)
    access.load(store.access_entries())
    poller = Poller(TelegramNotifier(fake.token, limiter=limiter, api_base=fake.url), command_store,
                    CommandHandler(command_store, SOURCES, access), access, poll_timeout=1)
    fetcher = FakeFetcher({s.url: page((OLD, s.label)) for s in SOURCES})
    runner = Runner(SOURCES, store, fetcher, TelegramNotifier(fake.token, limiter=limiter, api_base=fake.url),
                    access, poller)
    mumbai, patna = SOURCES[13], SOURCES[15]
    poller.start()
    try:
        assert fake.wait_for(lambda: sum(m == "getUpdates" for m, _, _ in fake.calls) >= 2)
        for src in SOURCES:                               # baseline: nothing sent
            runner._check(src)

        # --- a stranger asks; the owner is told once ------------------------
        fake.user_says(STRANGER, "/start")
        fake.user_says(STRANGER, "/start")
        assert fake.wait_for(lambda: len(fake.to(STRANGER)) == 2)
        assert [m.text for m in fake.to(STRANGER)] == [NOT_OPEN, NOT_OPEN]
        assert fake.wait_for(lambda: fake.to(OWNER))
        assert [m.text for m in fake.to(OWNER)] == [access_request_text(STRANGER)]
        assert command_store.get_user(STRANGER) is None

        # --- the owner allows them: welcome, and they can set a filter --------
        fake.user_says(OWNER, f"/allow {STRANGER}")
        assert fake.wait_for(lambda: len(fake.to(OWNER)) == 2)
        assert "can use the bot now" in fake.to(OWNER)[-1].text
        assert "You're in" in fake.to(STRANGER)[2].text and "/follow" in fake.to(STRANGER)[2].text
        fake.user_says(STRANGER, "/follow 06/2024")
        assert fake.wait_for(lambda: len(fake.to(STRANGER)) == 4)
        assert "Following 06/2024" in fake.to(STRANGER)[3].text

        # --- a matching notice reaches them (and the owner) -------------------
        fetcher.pages[mumbai.url] = page((OLD, "Mumbai"), (NOTICE, "Mumbai"))
        runner._check(mumbai)
        assert NOTICE in fake.to(STRANGER)[-1].text and NOTICE in fake.to(OWNER)[-1].text

        # --- the owner denies them: data gone, nothing more is sent -----------
        before = len(fake.to(STRANGER))
        fake.user_says(OWNER, f"/deny {STRANGER}")
        assert fake.wait_for(lambda: "denied" in fake.to(OWNER)[-1].text)
        for table in ("users", "deliveries", "alert_messages", "access_list"):
            assert store.conn.execute(f"SELECT COUNT(*) FROM {table} WHERE chat_id = ?",
                                      (STRANGER,)).fetchone()[0] == 0
        fetcher.pages[patna.url] = page((OLD, "Patna"), (NOTICE, "Patna"))            # would be an edit
        runner._check(patna)
        newer = "(06/2024) Exam Results (30-11-2026)"
        fetcher.pages[mumbai.url] = page((OLD, "Mumbai"), (NOTICE, "Mumbai"), (newer, "Mumbai"))
        runner._check(mumbai)                                                         # a new matching notice
        owner_alert = next(m for m in fake.to(OWNER) if NOTICE in m.text)
        assert newer in fake.to(OWNER)[-1].text and "Mumbai, Patna" in owner_alert.edits[-1]
        assert len(fake.to(STRANGER)) == before and not fake.to(STRANGER)[before - 1].edits
        fake.user_says(STRANGER, "/follow 06/2024")
        assert fake.wait_for(lambda: len(fake.to(STRANGER)) == before + 1)
        assert fake.to(STRANGER)[-1].text == NOT_OPEN
        assert command_store.get_user(STRANGER) is None
    finally:
        poller.stop(wait=5)
        store.close()
        command_store.close()


@pytest.mark.skipif(sys.platform == "win32", reason="uses SIGTERM")
def test_the_real_entry_point_answers_commands_and_stops_cleanly(tmp_path, fake):
    """`python -m exam_alert` itself, pointed at the fake server and at a local fake RRB page."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    body = page((OLD, "Mumbai"))
    pings: list[str] = []   # the same local server plays healthchecks.io under /hc/

    class RRB(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path.startswith("/hc/"):
                pings.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

    rrb = ThreadingHTTPServer(("127.0.0.1", 0), RRB)
    threading.Thread(target=rrb.serve_forever, daemon=True).start()
    config = tmp_path / "sources.yaml"
    config.write_text(f"sources:\n  - name: Local Test\n    label: Mumbai\n"
                      f"    url: http://127.0.0.1:{rrb.server_address[1]}/mumbai\n    selector: \"li a\"\n")
    env_file = tmp_path / ".env"           # empty: the real .env is never read
    env_file.write_text("")
    env = {**os.environ, "TELEGRAM_BOT_TOKEN": fake.token, "TELEGRAM_CHAT_ID": str(OWNER),
           "TELEGRAM_API_BASE": fake.url, "ACCESS_MODE": "private", "ALLOWED_CHAT_IDS": str(USER_A),
           "HEALTHCHECK_URL": f"http://127.0.0.1:{rrb.server_address[1]}/hc/secret-uuid"}
    proc = subprocess.Popen([sys.executable, "-m", "exam_alert", "--config", str(config),
                             "--db", str(tmp_path / "n.db"), "--env-file", str(env_file),
                             "--log-dir", str(tmp_path / "logs")],
                            cwd=Path(__file__).parent.parent, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        assert fake.wait_for(lambda: any(m == "getUpdates" for m, _, _ in fake.calls), timeout=15)
        fake.user_says(USER_A, "/follow 06/2024")
        fake.user_says(STRANGER, "/start")
        assert fake.wait_for(lambda: fake.to(USER_A) and fake.to(STRANGER), timeout=15)
        assert "Following 06/2024" in fake.to(USER_A)[0].text and fake.to(STRANGER)[0].text == NOT_OPEN
        time.sleep(7)                       # first check runs ~5 s after start (the baseline)
    finally:
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=60)
        rrb.shutdown()
    assert proc.returncode == 0, out
    assert "Listening for bot commands" in out and "baseline recorded" in out and "Stopped cleanly" in out
    assert "Traceback" not in out
    assert pings == ["/hc/secret-uuid/start"]          # start ping only; nothing on a clean stop
    assert "Health pings on" in out and "secret-uuid" not in out
