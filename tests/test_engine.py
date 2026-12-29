"""Engine behaviour: first-run baseline, failure isolation, intervals, config."""

import textwrap
from datetime import timedelta

import pytest
import requests

from exam_alert.config import ConfigError, load_sources
from exam_alert.engine import run_once
from exam_alert.fetcher import IDLE_RESET_SECONDS, FetchError, Fetcher
from exam_alert.models import utc_now
from exam_alert.storage import NoticeStore

from .conftest import FakeFetcher, load_fixture

PAGE_A = b"""<html><body><ul id="n">
<li><a href="/r1.pdf">Result CEN 01/2026</a></li>
<li><a href="/a1.pdf">Admit Card CEN 02/2026</a></li>
</ul></body></html>"""
PAGE_A_PLUS_ONE = PAGE_A.replace(b"</ul>", b'<li><a href="/k1.pdf">Answer Key CEN 03/2026</a></li></ul>')


def make_sources(tmp_path, body):
    cfg = tmp_path / "sources.yaml"
    cfg.write_text(textwrap.dedent(body), encoding="utf-8")
    return load_sources(cfg)


@pytest.fixture
def two_sources(tmp_path):
    return make_sources(tmp_path, """
        defaults:
          selector: "#n li a"
          check_interval_minutes: 10
        sources:
          - name: Site A
            url: https://a.gov.in/
          - name: Site B
            url: https://b.gov.in/
    """)


def test_first_run_is_silent_baseline_then_only_new_items_report(tmp_path, two_sources):
    store = NoticeStore(tmp_path / "n.db")
    fetcher = FakeFetcher({"https://a.gov.in/": PAGE_A, "https://b.gov.in/": PAGE_A})

    first = run_once(two_sources, store, fetcher)
    assert [r.baseline for r in first] == [True, True]
    assert all(r.new == [] for r in first)
    assert store.count() == 4

    second = run_once(two_sources, store, fetcher, force=True)
    assert [len(r.new) for r in second] == [0, 0]
    assert not any(r.baseline for r in second)

    fetcher.pages["https://a.gov.in/"] = PAGE_A_PLUS_ONE
    third = run_once(two_sources, store, fetcher, force=True)
    assert [n.title for n in third[0].new] == ["Answer Key CEN 03/2026"]
    assert third[0].new[0].url == "https://a.gov.in/k1.pdf"
    assert third[1].new == []


def test_one_failing_site_does_not_stop_the_others(tmp_path, two_sources):
    store = NoticeStore(tmp_path / "n.db")
    fetcher = FakeFetcher({"https://a.gov.in/": FetchError("HTTP 503"),
                           "https://b.gov.in/": PAGE_A})
    results = run_once(two_sources, store, fetcher)
    assert "HTTP 503" in results[0].error
    assert results[1].error is None and results[1].baseline
    assert not store.is_baselined("Site A")  # will baseline once it recovers


def test_empty_page_does_not_lock_in_a_baseline(tmp_path, two_sources):
    store = NoticeStore(tmp_path / "n.db")
    fetcher = FakeFetcher({"https://a.gov.in/": b"<html></html>", "https://b.gov.in/": PAGE_A})
    run_once(two_sources, store, fetcher)
    assert not store.is_baselined("Site A")
    fetcher.pages["https://a.gov.in/"] = PAGE_A
    results = run_once(two_sources, store, fetcher, force=True)
    assert results[0].baseline and results[0].new == []


def test_sources_are_skipped_until_their_interval_passes(tmp_path, two_sources):
    store = NoticeStore(tmp_path / "n.db")
    fetcher = FakeFetcher({"https://a.gov.in/": PAGE_A, "https://b.gov.in/": PAGE_A})
    run_once(two_sources, store, fetcher)
    assert all(r.skipped for r in run_once(two_sources, store, fetcher))
    # Pretend the last check was 11 minutes ago (interval is 10).
    store.record_check("Site A", ok=True, when=utc_now() - timedelta(minutes=11))
    assert [r.skipped for r in run_once(two_sources, store, fetcher)] == [False, True]


def test_interval_below_five_minutes_is_raised(tmp_path):
    [src] = make_sources(tmp_path, """
        sources:
          - name: Too fast
            url: https://a.gov.in/
            selector: a
            check_interval_minutes: 1
    """)
    assert src.check_interval_minutes == 5


def test_config_errors_are_clear(tmp_path):
    with pytest.raises(ConfigError, match="missing 'selector'"):
        make_sources(tmp_path, """
            sources:
              - name: X
                url: https://a.gov.in/
        """)


def test_repo_sources_yaml_is_valid():
    from exam_alert import PROJECT_ROOT
    sources = load_sources(PROJECT_ROOT / "sources.yaml")
    assert len(sources) == 26                      # 21 RRB regions, UPSC, IBPS (2 pages), RBI (2 pages)
    assert sum(s.board == "rrb" for s in sources) == 21
    assert all(s.check_interval_minutes >= 5 for s in sources)


# --- fetcher retry / SSL behaviour (no network) --------------------------

class _Resp:
    def __init__(self, status, body=b"<html></html>"):
        self.status_code, self.content, self.url = status, body, "https://a.gov.in/"
        self.headers, self.encoding = {"Content-Type": "text/html; charset=utf-8"}, "utf-8"


class _Session:
    def __init__(self, outcomes):
        self.outcomes, self.calls = list(outcomes), 0

    def get(self, url, timeout, **kw):
        self.calls += 1
        out = self.outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return out


def test_fetcher_retries_with_exponential_backoff():
    sleeps = []
    session = _Session([requests.exceptions.ConnectTimeout("t"), _Resp(503), _Resp(200)])
    f = Fetcher(session=session, insecure_session=_Session([]), sleep=sleeps.append, min_host_gap=0)
    assert f.get("https://a.gov.in/").status == 200
    assert session.calls == 3
    assert [s for s in sleeps if s > 0] == [2.0, 4.0]


def test_fetcher_gives_up_after_three_retries():
    sleeps = []
    session = _Session([_Resp(503)] * 4)
    f = Fetcher(session=session, insecure_session=_Session([]), sleep=sleeps.append, min_host_gap=0)
    with pytest.raises(FetchError, match="after 4 attempts"):
        f.get("https://a.gov.in/")
    assert [s for s in sleeps if s > 0] == [2.0, 4.0, 8.0]


def test_fetcher_does_not_retry_404():
    session = _Session([_Resp(404)])
    f = Fetcher(session=session, insecure_session=_Session([]), sleep=lambda s: None, min_host_gap=0)
    with pytest.raises(FetchError, match="HTTP 404"):
        f.get("https://a.gov.in/")
    assert session.calls == 1


def test_bad_ssl_falls_back_with_warning(caplog):
    secure = _Session([requests.exceptions.SSLError("certificate has expired")])
    insecure = _Session([_Resp(200), _Resp(200)])
    f = Fetcher(session=secure, insecure_session=insecure, sleep=lambda s: None, min_host_gap=0)
    assert f.get("https://a.gov.in/").status == 200
    assert "SSL problem on a.gov.in" in caplog.text
    # The host is remembered, so the next request goes straight to the fallback.
    f.get("https://a.gov.in/other")
    assert secure.calls == 1 and insecure.calls == 2


class _Adapter:
    closed = 0

    def close(self):
        self.closed += 1


def test_a_site_not_visited_for_a_minute_gets_a_fresh_connection():
    """A kept connection that Azure dropped would hang until the timeout, then be retried."""
    now = [1000.0]
    session = _Session([_Resp(200), _Resp(200), requests.exceptions.ReadTimeout("t"), _Resp(200)])
    session.adapters = {"https://": _Adapter()}
    f = Fetcher(session=session, insecure_session=_Session([]), sleep=lambda s: None, min_host_gap=0,
                clock=lambda: now[0])
    f.get("https://a.gov.in/")
    now[0] += 30
    f.get("https://a.gov.in/")
    assert session.adapters["https://"].closed == 0      # just visited: reused
    now[0] += IDLE_RESET_SECONDS + 1
    f.get("https://a.gov.in/")
    assert session.adapters["https://"].closed == 1      # idle: closed once, not again for the retry
