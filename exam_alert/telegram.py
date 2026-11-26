"""Sending messages: Telegram (real) and console (for local runs)."""

from __future__ import annotations

import html
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

import requests
from dotenv import load_dotenv

log = logging.getLogger(__name__)

API_BASE = "https://api.telegram.org"
MESSAGE_LIMIT = 4096        # Telegram's max message length
MIN_SEND_GAP = 1.1          # seconds between messages to one chat (limit is ~1/s)
MAX_RETRY_AFTER = 30        # wait at most this long when Telegram says "slow down"


@dataclass
class SendResult:
    ok: bool
    message_id: int | None = None
    error: str | None = None
    retry_after: float | None = None   # set when Telegram rate-limited us (HTTP 429)
    permanent: bool = False            # True = this exact message will never be accepted


class Notifier(Protocol):
    def send(self, text: str) -> SendResult: ...

    def edit(self, message_id: int, text: str) -> SendResult: ...


@dataclass(frozen=True)
class TelegramCredentials:
    token: str
    chat_id: str


def load_credentials(env_file: Path) -> TelegramCredentials | None:
    """Read TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID from .env (or the environment)."""
    load_dotenv(env_file, override=False)
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id or "paste-your" in token:
        return None
    return TelegramCredentials(token=token, chat_id=chat_id)


def redact(text: str, secret: str | None) -> str:
    """Remove the bot token from any text (error messages can contain the API URL)."""
    text = str(text)
    if secret:
        text = text.replace(secret, "***")
    # Also catch anything shaped like a bot token, just in case.
    return re.sub(r"(?<!\d)\d{6,12}:[A-Za-z0-9_-]{30,}", "***", text)


class TelegramNotifier:
    def __init__(self, creds: TelegramCredentials, timeout: float = 15,
                 session: requests.Session | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self._creds = creds
        self._timeout = timeout
        self._session = session or requests.Session()
        self._sleep = sleep
        self._clock = clock
        self._last_send = float("-inf")

    def __repr__(self) -> str:  # never show the token
        return f"TelegramNotifier(chat_id={self._creds.chat_id!r})"

    def call(self, method: str, payload: dict | None = None) -> dict:
        """Call a Bot API method. Raises RuntimeError with the token redacted."""
        url = f"{API_BASE}/bot{self._creds.token}/{method}"
        try:
            resp = self._session.post(url, json=payload or {}, timeout=self._timeout)
            data = resp.json()
        except (requests.RequestException, ValueError) as exc:
            raise RuntimeError(redact(f"{type(exc).__name__}: {exc}", self._creds.token)) from None
        data.setdefault("http_status", resp.status_code)
        return data

    def send(self, text: str) -> SendResult:
        result = self._send_once(text, html_mode=True)
        if result.retry_after is not None and result.retry_after <= MAX_RETRY_AFTER:
            log.warning("Telegram rate limit hit; waiting %.0fs", result.retry_after)
            self._sleep(result.retry_after)
            result = self._send_once(text, html_mode=True)
        if result.permanent:
            # Usually a formatting problem: try once more as plain text.
            log.warning("Telegram rejected the message (%s); retrying as plain text", result.error)
            result = self._send_once(strip_html(text), html_mode=False)
        return result

    def edit(self, message_id: int, text: str) -> SendResult:
        """Replace the text of a message we sent earlier. One attempt, never waits on a rate limit.

        Telegram refuses edits to deleted or very old messages (400); those are
        `permanent`. "Message is not modified" counts as success.
        """
        payload = {"message_id": message_id}
        result = self._request("editMessageText", text, html_mode=True, extra=payload)
        if not result.ok and "message is not modified" in (result.error or "").lower():
            return SendResult(ok=True, message_id=message_id)
        if result.ok:
            result.message_id = message_id
        return result

    def _send_once(self, text: str, html_mode: bool) -> SendResult:
        return self._request("sendMessage", text, html_mode)

    def _request(self, method: str, text: str, html_mode: bool, extra: dict | None = None) -> SendResult:
        wait = self._last_send + MIN_SEND_GAP - self._clock()
        if wait > 0:
            self._sleep(wait)
        payload = {
            "chat_id": self._creds.chat_id,
            "text": text,
            "link_preview_options": {"is_disabled": True},
            **(extra or {}),
        }
        if html_mode:
            payload["parse_mode"] = "HTML"
        try:
            data = self.call(method, payload)
        except RuntimeError as exc:
            return SendResult(ok=False, error=str(exc))
        finally:
            self._last_send = self._clock()

        if data.get("ok"):
            res = data.get("result")
            return SendResult(ok=True, message_id=res.get("message_id") if isinstance(res, dict) else None)
        code = data.get("error_code") or data.get("http_status")
        desc = redact(data.get("description", "unknown error"), self._creds.token)
        if code == 429:
            retry_after = float((data.get("parameters") or {}).get("retry_after", 5))
            return SendResult(ok=False, error=f"429 {desc}", retry_after=retry_after)
        # 400 = bad request (e.g. formatting), 403 = bot blocked, 404 = bad token.
        # Retrying the same text won't help; 5xx might.
        return SendResult(ok=False, error=f"{code} {desc}", permanent=code == 400)


class ConsoleNotifier:
    """Prints messages instead of sending them (`--console`)."""

    def __init__(self):
        self._next_id = 1

    def send(self, text: str) -> SendResult:
        print("\n" + "-" * 60 + "\n" + strip_html(text) + "\n" + "-" * 60, flush=True)
        self._next_id += 1
        return SendResult(ok=True, message_id=self._next_id - 1)

    def edit(self, message_id: int, text: str) -> SendResult:
        print("\n" + "-" * 60 + f"\n(edit of message {message_id})\n" + strip_html(text) + "\n" + "-" * 60,
              flush=True)
        return SendResult(ok=True, message_id=message_id)


def strip_html(text: str) -> str:
    text = re.sub(r'<a href="([^"]*)">([^<]*)</a>', lambda m: f"{m.group(2)}: {html.unescape(m.group(1))}", text)
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def utf16_len(text: str) -> int:
    """Telegram counts length in UTF-16 code units (emoji count as 2)."""
    return len(text.encode("utf-16-le")) // 2
