"""Certificates are always checked; only a source marked `verify_ssl: false` is read without."""

import http.server
import logging
import shutil
import ssl
import subprocess
import threading

import pytest
import requests

from exam_alert import PROJECT_ROOT
from exam_alert.config import ConfigError, load_sources
from exam_alert.engine import check_source, run_once
from exam_alert.fetcher import FetchError, Fetcher
from exam_alert.storage import NoticeStore

from .conftest import FakeFetcher
from .test_engine import PAGE_A, _Resp, _Session, make_sources

HANDSHAKE = "[SSL: UNEXPECTED_MESSAGE] unexpected message (_ssl.c:1001)"     # what www.ibps.in sometimes does
URL = "https://a.gov.in/"


def ssl_error(text=HANDSHAKE):
    return requests.exceptions.SSLError(text)


def make_fetcher(session, unverified=None, sleeps=None):
    sleep = sleeps.append if sleeps is not None else (lambda s: None)
    return Fetcher(session=session, unverified_session=unverified or _Session([]), sleep=sleep, min_host_gap=0)


def test_a_passing_handshake_failure_is_retried_with_verification_on(caplog):
    sleeps, verified, unverified = [], _Session([ssl_error(), ssl_error(), _Resp(200), _Resp(200)]), _Session([])
    f = make_fetcher(verified, unverified, sleeps)
    assert f.get(URL).status == 200
    assert [s for s in sleeps if s > 0] == [2.0, 4.0]                  # the usual backoff
    assert f.get(URL).status == 200                                    # and nothing is remembered about the host
    assert verified.calls == 4 and unverified.calls == 0
    assert "WITHOUT" not in caplog.text


@pytest.mark.parametrize("text", [HANDSHAKE, "certificate verify failed: certificate has expired",
                                  "certificate verify failed: Hostname mismatch"])
def test_a_lasting_ssl_failure_fails_the_fetch(text):
    verified, unverified = _Session([ssl_error(text)] * 4), _Session([])
    with pytest.raises(FetchError, match="after 4 attempts.*SSLError"):
        make_fetcher(verified, unverified).get(URL)
    assert verified.calls == 4 and unverified.calls == 0


def test_a_lasting_ssl_failure_is_a_failed_check_and_warns_after_five(tmp_path):
    sources = make_sources(tmp_path, """
        sources:
          - {name: A, url: "https://a.gov.in/", selector: "#n li"}
    """)
    store = NoticeStore(tmp_path / "n.db", owner_chat_id=1)
    for n in range(1, 6):
        verified, unverified = _Session([ssl_error()] * 4), _Session([])
        assert "SSLError" in check_source(sources[0], store, make_fetcher(verified, unverified)).error
        assert unverified.calls == 0 and store.count() == 0
        assert [o.kind for o in store.pending_outbox()] == (["source_down"] if n == 5 else [])
    store.close()


def test_only_the_marked_source_is_read_without_verification(tmp_path):
    sources = make_sources(tmp_path, """
        sources:
          - {name: A, url: "https://a.gov.in/", selector: "#n li"}
          - {name: B, url: "https://b.gov.in/", selector: "#n li", verify_ssl: false}
          - {name: C, url: "https://b.gov.in/c", selector: "#n li", verify_ssl: true}
    """)
    fetcher = FakeFetcher({s.url: PAGE_A for s in sources})
    with NoticeStore(tmp_path / "n.db", owner_chat_id=1) as store:
        run_once(sources, store, fetcher)
    assert dict(zip(fetcher.calls, fetcher.verified)) == {
        "https://a.gov.in/": True, "https://b.gov.in/": False, "https://b.gov.in/c": True}


def test_every_check_without_verification_logs_a_warning(caplog):
    verified, unverified = _Session([_Resp(200)]), _Session([_Resp(200), _Resp(200)])
    f = make_fetcher(verified, unverified)
    with caplog.at_level(logging.WARNING):
        f.get(URL, verify=False)
        f.get(URL, verify=False)
        assert caplog.text.count("WITHOUT checking its certificate") == 2
        f.get(URL)                                                     # same host, not marked: verified again
    assert caplog.text.count("WITHOUT checking its certificate") == 2
    assert verified.calls == 1 and unverified.calls == 2


@pytest.mark.parametrize("value", ['"false"', '"no"', "0", "null"])
def test_verify_ssl_must_be_true_or_false(tmp_path, value):
    with pytest.raises(ConfigError, match="verify_ssl must be true or false"):
        make_sources(tmp_path, f"""
            sources:
              - {{name: A, url: "https://a.gov.in/", selector: "#n li", verify_ssl: {value}}}
        """)


def test_verify_ssl_cannot_be_turned_off_for_every_source_at_once(tmp_path):
    with pytest.raises(ConfigError, match="can't be in 'defaults'"):
        make_sources(tmp_path, """
            defaults: {verify_ssl: false}
            sources:
              - {name: A, url: "https://a.gov.in/", selector: "#n li"}
        """)


def test_every_live_source_is_verified():
    assert all(s.verify_ssl for s in load_sources(PROJECT_ROOT / "sources.yaml"))


# --- a real HTTPS server with a certificate nobody trusts ---------------------

@pytest.fixture
def untrusted_site(tmp_path):
    if not shutil.which("openssl"):
        pytest.skip("needs the openssl command to make a certificate")
    key, cert = tmp_path / "k.pem", tmp_path / "c.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert,
                    "-days", "2", "-subj", "/CN=localhost"], check=True, capture_output=True)
    served = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            served.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", str(len(PAGE_A)))
            self.end_headers()
            self.wfile.write(PAGE_A)

        def log_message(self, *args):
            pass

    class Server(http.server.ThreadingHTTPServer):
        def handle_error(self, request, client_address):
            pass                                                       # refused handshakes are the point

    server = Server(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield f"https://127.0.0.1:{server.server_port}/", served
    server.shutdown()
    server.server_close()


def test_a_page_with_an_untrusted_certificate_is_never_read(untrusted_site):
    url, served = untrusted_site
    fetcher = Fetcher(sleep=lambda s: None, min_host_gap=0)
    with pytest.raises(FetchError, match="certificate verify failed"):
        fetcher.get(url)
    assert served == []                                                # not even the request was sent
    assert fetcher.get(url, verify=False).content == PAGE_A            # the flag does work
    with pytest.raises(FetchError, match="certificate verify failed"):
        fetcher.get(url)                                               # and doesn't rub off on the host
    assert len(served) == 1
