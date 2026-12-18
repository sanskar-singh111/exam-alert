"""Dead man's switch: ping a healthchecks.io URL while the app is healthy.

Turned on by HEALTHCHECK_URL in .env. On start it pings <url>/start, then every
5 minutes it pings <url> only if the scheduler looks healthy. When the app stops,
hangs or stops checking, the pings stop and healthchecks.io sends the alert.
A clean shutdown sends nothing, so a stopped service is reported too.

The ping runs on its own thread with a short timeout: a slow or failing
healthchecks.io never delays checks or alerts, and errors are only logged.
The URL is a secret (anyone with it can ping), so it is never logged.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Callable

import requests

log = logging.getLogger(__name__)

PING_EVERY_SECONDS = 300
TIMEOUT_SECONDS = 5


def url_from_env() -> str | None:
    """HEALTHCHECK_URL from the environment, or None (feature off)."""
    url = os.environ.get("HEALTHCHECK_URL", "").strip()
    if not url:
        return None
    if not url.startswith(("http://", "https://")):
        log.error("HEALTHCHECK_URL must start with https://; health pings are off")
        return None
    return url.rstrip("/")


class HealthPinger:
    """Pings `url` every `interval` seconds while `is_healthy()` returns (True, "")."""

    def __init__(self, url: str, is_healthy: Callable[[], tuple[bool, str]],
                 interval: float = PING_EVERY_SECONDS, timeout: float = TIMEOUT_SECONDS,
                 session: requests.Session | None = None):
        self.url, self.is_healthy = url, is_healthy
        self.interval, self.timeout = interval, timeout
        self.session = session or requests.Session()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_ping: float | None = None   # time.monotonic() of the last health ping

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="healthcheck", daemon=True)
        self._thread.start()
        log.info("Health pings on: every %d min while checks are running", self.interval // 60)

    def stop(self) -> None:
        """Stop pinging. Sends nothing, so healthchecks.io notices the app is down."""
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=self.timeout + 1)

    def _run(self) -> None:
        self._send(self.url + "/start")
        while not self._stop.wait(self.interval):
            self.tick()

    def tick(self) -> bool:
        """Ping if healthy and the last ping was at least `interval` ago. True if a ping was sent."""
        try:
            healthy, reason = self.is_healthy()
        except Exception:
            log.exception("Health check failed; not pinging")
            return False
        if not healthy:
            log.warning("Not sending the health ping: %s", reason)
            return False
        now = time.monotonic()
        # 10% slack so a tick that wakes a moment early still pings.
        if self._last_ping is not None and now - self._last_ping < self.interval * 0.9:
            return False
        self._last_ping = now
        return self._send(self.url)

    def _send(self, url: str) -> bool:
        try:
            resp = self.session.get(url, timeout=self.timeout)
        except requests.Timeout:
            log.warning("Health ping timed out after %ss", self.timeout)
            return False
        except Exception as exc:   # the message can contain the URL, so only the type
            log.warning("Health ping failed: %s", type(exc).__name__)
            return False
        if resp.status_code >= 400:
            log.warning("Health ping got HTTP %d", resp.status_code)
            return False
        log.debug("Health ping sent")
        return True
