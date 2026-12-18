"""HEALTHCHECK_URL pings, against a fake healthchecks.io server on 127.0.0.1."""

import logging
import threading
import time
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from exam_alert.healthcheck import HealthPinger, url_from_env
from exam_alert.models import utc_now
from exam_alert.scheduler import Runner
from exam_alert.storage import NoticeStore

from .conftest import FakeFetcher
from .test_alerts import ACCESS, OWNER, SOURCES, FakeNotifier

SECRET = "0f0e0d0c-aaaa-bbbb-cccc-123456789abc"


class FakeHealthchecks:
    """Records every request: (method, path, body). `delay` makes it slow."""

    def __init__(self):
        self.requests: list[tuple[str, str, bytes]] = []
        self.delay = 0.0
        self.status = 200
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                fake.requests.append((self.command, self.path, self.rfile.read(length)))
                time.sleep(fake.delay)
                self.send_response(fake.status)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"OK")

            do_GET = do_POST = do_HEAD = _handle

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/ping/{SECRET}"

    def paths(self) -> list[str]:
        return [path for _, path, _ in self.requests]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def hc():
    fake = FakeHealthchecks()
    yield fake
    fake.close()


@pytest.fixture
def runner(tmp_path):
    store = NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER)
    r = Runner(SOURCES, store, FakeFetcher({}), FakeNotifier(), ACCESS)
    r.scheduler.start(paused=True)
    yield r
    r.scheduler.shutdown(wait=False)
    store.close()


def healthy_now(runner):
    runner.last_check_done = runner.last_dispatch_done = utc_now()


def test_pings_when_healthy_and_sends_nothing_else(hc, runner):
    healthy_now(runner)
    pinger = HealthPinger(hc.url, runner.health)
    assert pinger.tick() is True
    assert hc.requests == [("GET", f"/ping/{SECRET}", b"")]   # no counts, no IDs, no query


def test_no_ping_when_checks_are_stale(hc, runner, caplog):
    healthy_now(runner)
    runner.last_check_done = utc_now() - timedelta(minutes=11)
    pinger = HealthPinger(hc.url, runner.health)
    with caplog.at_level(logging.WARNING):
        assert pinger.tick() is False
    assert hc.requests == []
    assert "no region check finished in the last 10 min" in caplog.text


def test_no_ping_when_the_dispatcher_stopped_or_nothing_ran_yet(hc, tmp_path):
    store = NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER)
    r = Runner(SOURCES, store, FakeFetcher({}), FakeNotifier(), ACCESS)
    assert r.health() == (False, "the scheduler is not running")
    r.scheduler.start(paused=True)
    try:
        assert r.health()[0] is False                          # no check yet
        healthy_now(r)
        r.last_dispatch_done = utc_now() - timedelta(minutes=6)
        assert "dispatcher" in r.health()[1]
        healthy_now(r)
        assert r.health() == (True, "")
    finally:
        r.scheduler.shutdown(wait=False)
        store.close()


def test_checks_from_before_a_restart_count(runner):
    runner.store.record_check(SOURCES[0].name, ok=True)
    runner.add_jobs()
    runner.last_dispatch_done = utc_now()
    assert runner.health() == (True, "")


def test_a_check_that_hit_a_site_error_still_counts(runner):
    from exam_alert.fetcher import FetchError
    runner.fetcher = FakeFetcher({SOURCES[0].url: FetchError("HTTP 503")})
    runner._check(SOURCES[0])
    runner._dispatch()
    assert runner.health() == (True, "")


def test_at_most_one_ping_per_interval(hc, runner):
    healthy_now(runner)
    pinger = HealthPinger(hc.url, runner.health)
    assert pinger.tick() is True
    assert pinger.tick() is False
    assert len(hc.requests) == 1


def test_timeout_never_blocks_or_raises(hc, runner, caplog):
    hc.delay = 2.0
    healthy_now(runner)
    pinger = HealthPinger(hc.url, runner.health, timeout=0.3)
    started = time.monotonic()
    with caplog.at_level(logging.WARNING):
        assert pinger.tick() is False
    assert time.monotonic() - started < 1.5
    assert "timed out" in caplog.text


def test_errors_are_logged_without_the_url(runner, caplog):
    healthy_now(runner)
    # Nothing listens on port 9: connection refused.
    pinger = HealthPinger(f"http://127.0.0.1:9/ping/{SECRET}", runner.health, timeout=1)
    with caplog.at_level(logging.DEBUG):
        assert pinger.tick() is False
    assert "Health ping failed: ConnectionError" in caplog.text
    assert SECRET not in caplog.text


def test_http_error_is_only_logged(hc, runner, caplog):
    hc.status = 500
    healthy_now(runner)
    with caplog.at_level(logging.WARNING):
        assert HealthPinger(hc.url, runner.health).tick() is False
    assert "HTTP 500" in caplog.text


def test_start_pings_start_then_pings_and_stop_sends_nothing(hc, runner):
    healthy_now(runner)
    pinger = HealthPinger(hc.url, runner.health, interval=0.2)
    pinger.start()
    deadline = time.monotonic() + 3
    while len(hc.requests) < 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    pinger.stop()
    count = len(hc.requests)
    assert hc.paths()[:2] == [f"/ping/{SECRET}/start", f"/ping/{SECRET}"]
    time.sleep(0.5)
    assert len(hc.requests) == count                       # nothing after stop


def test_feature_off_when_unset(monkeypatch):
    monkeypatch.delenv("HEALTHCHECK_URL", raising=False)
    assert url_from_env() is None
    monkeypatch.setenv("HEALTHCHECK_URL", "   ")
    assert url_from_env() is None
    monkeypatch.setenv("HEALTHCHECK_URL", "hc-ping.com/abc")   # no scheme: off, with an error
    assert url_from_env() is None
    monkeypatch.setenv("HEALTHCHECK_URL", "https://hc-ping.com/abc/")
    assert url_from_env() == "https://hc-ping.com/abc"


def test_runner_without_a_pinger_has_none():
    r = Runner(SOURCES, None, FakeFetcher({}), FakeNotifier(), ACCESS)
    assert r.pinger is None
