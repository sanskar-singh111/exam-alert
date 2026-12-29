"""Polite HTTP fetching with retries and backoff. Certificates are always checked, except for
a source marked `verify_ssl: false` in sources.yaml."""

from __future__ import annotations

import logging
import ssl
import threading
import time
import warnings
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlsplit

import requests
import urllib3
from requests.adapters import HTTPAdapter

log = logging.getLogger(__name__)

# A current desktop Chrome UA. Some gov sites block the default python-requests UA.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9,hi;q=0.8",
}

RETRYABLE_STATUS = {429, 500, 502, 503, 504}
# Azure drops idle outgoing connections after about 4 minutes without telling
# either side. A site that keeps its end open (UPSC) then hangs until the timeout
# when the old connection is reused, so a site not visited for this long gets a
# fresh one.
IDLE_RESET_SECONDS = 60


class FetchError(Exception):
    """The page could not be fetched (after retries, if the error was transient)."""


class _RetryableError(FetchError):
    pass


@dataclass
class FetchResult:
    content: bytes      # raw body; the parser decides the encoding
    encoding: str | None  # charset from the Content-Type header, if any
    url: str            # final URL after redirects (used to resolve relative links)
    status: int


class _UnverifiedAdapter(HTTPAdapter):
    """For sources marked `verify_ssl: false`: no cert/hostname checks, old ciphers allowed."""

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        try:
            ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
        except ssl.SSLError:  # pragma: no cover - depends on OpenSSL build
            pass
        ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
        pool_kwargs["ssl_context"] = ctx
        pool_kwargs["assert_hostname"] = False
        super().init_poolmanager(connections, maxsize, block, **pool_kwargs)


class Fetcher:
    def __init__(
        self,
        timeout: float = 15,
        retries: int = 3,
        backoff_base: float = 2.0,
        min_host_gap: float = 2.0,
        session: requests.Session | None = None,
        unverified_session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.timeout = timeout
        self.retries = retries
        self.backoff_base = backoff_base
        self.min_host_gap = min_host_gap
        self._sleep = sleep
        self._clock = clock
        self.session = session or self._make_session()
        # Separate, so its connections are never used for a source that is verified.
        self.unverified_session = unverified_session or self._make_session(verify=False)
        self._last_hit: dict[str, float] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _make_session(verify: bool = True) -> requests.Session:
        s = requests.Session()
        s.headers.update(DEFAULT_HEADERS)
        if not verify:
            s.mount("https://", _UnverifiedAdapter())
            s.verify = False
        return s

    def get(self, url: str, verify: bool = True) -> FetchResult:
        """GET a page. Up to `retries` extra attempts with backoff 2s, 4s, 8s...

        An SSL error is retried like any connection error, with the certificate still
        checked; if it goes on, the fetch fails. `verify=False` is only for a source
        marked `verify_ssl: false`.
        """
        if not verify:
            log.warning("Reading %s WITHOUT checking its certificate (verify_ssl: false in sources.yaml); "
                        "the page could have been tampered with.", url)
        self._drop_idle_connections(urlsplit(url).hostname or "")
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                return self._get_once(url, verify)
            except _RetryableError as exc:
                last_error = exc
                if attempt == self.retries:
                    break
                delay = self.backoff_base * (2 ** attempt)
                log.warning("Attempt %d/%d for %s failed (%s); retrying in %.0fs",
                            attempt + 1, self.retries + 1, url, exc, delay)
                self._sleep(delay)
        raise FetchError(f"gave up on {url} after {self.retries + 1} attempts: {last_error}") from last_error

    # --- internals -------------------------------------------------------

    def _drop_idle_connections(self, host: str) -> None:
        """Close kept connections if this host was not visited in the last minute.

        Closes those of every host: checks run one at a time and each site is visited
        every few minutes, so the others are idle too. A connection in use is not affected.
        """
        with self._lock:
            last = self._last_hit.get(host)
        if last is None or self._clock() - last <= IDLE_RESET_SECONDS:
            return
        for session in (self.session, self.unverified_session):
            for adapter in getattr(session, "adapters", {}).values():
                adapter.close()

    def _wait_for_host(self, host: str) -> None:
        """Keep a small gap between consecutive requests to the same host."""
        with self._lock:
            now = self._clock()
            wait = self._last_hit.get(host, float("-inf")) + self.min_host_gap - now
            self._last_hit[host] = now + max(wait, 0)
        if wait > 0:
            self._sleep(wait)

    def _get_once(self, url: str, verify: bool) -> FetchResult:
        host = urlsplit(url).hostname or ""
        self._wait_for_host(host)
        try:
            resp = self.session.get(url, timeout=self.timeout) if verify else self._unverified_get(url)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:   # SSL errors too
            raise _RetryableError(f"{type(exc).__name__}: {_short(exc)}") from exc
        except requests.exceptions.RequestException as exc:
            raise FetchError(f"{type(exc).__name__}: {_short(exc)}") from exc

        if resp.status_code in RETRYABLE_STATUS:
            raise _RetryableError(f"HTTP {resp.status_code}")
        if resp.status_code >= 400:
            raise FetchError(f"HTTP {resp.status_code} for {url}")

        header_charset = None
        if "charset=" in resp.headers.get("Content-Type", "").lower():
            header_charset = resp.encoding
        return FetchResult(content=resp.content, encoding=header_charset,
                           url=resp.url, status=resp.status_code)

    def _unverified_get(self, url: str) -> requests.Response:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", urllib3.exceptions.InsecureRequestWarning)
            return self.unverified_session.get(url, timeout=self.timeout, verify=False)


def _short(exc: Exception, limit: int = 160) -> str:
    text = str(exc)
    return text if len(text) <= limit else "..." + text[-limit:]
