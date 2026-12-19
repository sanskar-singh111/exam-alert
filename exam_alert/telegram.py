"""Talking to Telegram: sending, editing, receiving commands (real), and console output (local runs)."""

from __future__ import annotations

import html
import logging
import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

import requests
from dotenv import load_dotenv

log = logging.getLogger(__name__)

API_BASE = "https://api.telegram.org"
MESSAGE_LIMIT = 4096        # Telegram's max message length
PER_CHAT_GAP = 1.1          # seconds between messages to one chat (limit is about 1/s)
GLOBAL_PER_SECOND = 25      # messages per second across all chats (limit is about 30/s)
MAX_RETRY_AFTER = 30        # wait at most this long when Telegram says "slow down"
# Azure drops idle outgoing connections after about 4 minutes without telling
# either side, so a reused connection can hang until the read timeout. Connections
# idle longer than this are closed and a fresh one is opened.
IDLE_RESET_SECONDS = 60


@dataclass(frozen=True)
class Button:
    """One inline keyboard button under a message that opens a link."""
    text: str
    url: str

    def markup(self) -> dict:
        return {"inline_keyboard": [[{"text": self.text, "url": self.url}]]}


@dataclass
class SendResult:
    ok: bool
    message_id: int | None = None
    error: str | None = None
    retry_after: float | None = None   # set when Telegram rate-limited us (HTTP 429)
    permanent: bool = False            # True = this exact message will never be accepted
    blocked: bool = False              # True = this chat can't receive messages (bot blocked, chat gone)


class Notifier(Protocol):
    def send(self, chat_id: int, text: str, button: Button | None = None) -> SendResult: ...

    def edit(self, chat_id: int, message_id: int, text: str, button: Button | None = None) -> SendResult: ...


@dataclass(frozen=True)
class TelegramCredentials:
    token: str
    chat_id: str   # the owner's chat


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


class RateLimiter:
    """Spaces out messages: PER_CHAT_GAP per chat and GLOBAL_PER_SECOND overall.

    Thread-safe and shared by everything that sends (alerts, edits, command replies).
    Each call reserves a time slot, then sleeps until it.
    """

    def __init__(self, per_chat_gap: float = PER_CHAT_GAP, per_second: int = GLOBAL_PER_SECOND,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.per_chat_gap, self.per_second = per_chat_gap, per_second
        self._clock, self._sleep = clock, sleep
        self._lock = threading.Lock()
        self._last: dict[int, float] = {}
        self._recent: deque[float] = deque(maxlen=per_second)

    def wait(self, chat_id: int) -> None:
        with self._lock:
            now = self._clock()
            slot = max(now, self._last.get(chat_id, float("-inf")) + self.per_chat_gap)
            if len(self._recent) == self.per_second:
                slot = max(slot, self._recent[0] + 1.0)
            self._last[chat_id] = slot
            self._recent.append(slot)
            if len(self._last) > 10_000:   # forget chats that haven't had a message for a while
                self._last = {c: t for c, t in self._last.items() if t > now - 60}
        if slot > now:
            self._sleep(slot - now)


class TelegramNotifier:
    """Bot API client. Use one per thread (a requests.Session is not thread-safe)."""

    def __init__(self, token: str, timeout: float = 15,
                 session: requests.Session | None = None,
                 limiter: RateLimiter | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 api_base: str | None = None):
        self._token = token
        self._timeout = timeout
        self._session = session or requests.Session()
        self._sleep = sleep
        self._clock = clock
        self._limiter = limiter or RateLimiter(clock=clock, sleep=sleep)
        self._api_base = (api_base or os.environ.get("TELEGRAM_API_BASE") or API_BASE).rstrip("/")
        self._last_used = float("-inf")

    def __repr__(self) -> str:  # never show the token
        return f"TelegramNotifier(api={self._api_base!r})"

    def call(self, method: str, payload: dict | None = None, timeout: float | None = None) -> dict:
        """Call a Bot API method. Raises RuntimeError with the token redacted."""
        if self._clock() - self._last_used > IDLE_RESET_SECONDS:
            self._drop_idle_connections()
        url = f"{self._api_base}/bot{self._token}/{method}"
        try:
            resp = self._session.post(url, json=payload or {}, timeout=timeout or self._timeout)
            data = resp.json()
        except (requests.RequestException, ValueError) as exc:
            raise RuntimeError(redact(f"{type(exc).__name__}: {exc}", self._token)) from None
        finally:
            self._last_used = self._clock()
        data.setdefault("http_status", resp.status_code)
        return data

    def _drop_idle_connections(self) -> None:
        for adapter in getattr(self._session, "adapters", {}).values():
            adapter.close()

    # --- sending ---------------------------------------------------------

    def send(self, chat_id: int, text: str, button: Button | None = None) -> SendResult:
        result = self._send_once(chat_id, text, html_mode=True, button=button)
        if result.retry_after is not None and result.retry_after <= MAX_RETRY_AFTER:
            log.warning("Telegram rate limit hit; waiting %.0fs", result.retry_after)
            self._sleep(result.retry_after)
            result = self._send_once(chat_id, text, html_mode=True, button=button)
        if result.permanent and not result.blocked:
            # Usually a formatting problem: try once more as plain text.
            log.warning("Telegram rejected the message (%s); retrying as plain text", result.error)
            result = self._send_once(chat_id, strip_html(text), html_mode=False, button=button)
        if result.permanent and not result.blocked and button is not None:
            # Then the button itself (e.g. a link Telegram won't take): put the link in the text
            # instead, so the alert still goes out.
            log.warning("Telegram rejected the message with its button (%s); sending the link as text",
                        result.error)
            result = self._send_once(chat_id, strip_html(text) + f"\n\n{button.text}: {button.url}",
                                     html_mode=False)
        return result

    def edit(self, chat_id: int, message_id: int, text: str, button: Button | None = None) -> SendResult:
        """Replace the text of a message we sent earlier. One attempt, never waits on a rate limit.

        The button is sent again with every edit: an edit without it would remove it.
        Telegram refuses edits to deleted or very old messages (400); those are
        `permanent`. "Message is not modified" counts as success.
        """
        result = self._request("editMessageText", chat_id, text, html_mode=True,
                               extra={"message_id": message_id}, button=button)
        if not result.ok and "message is not modified" in (result.error or "").lower():
            return SendResult(ok=True, message_id=message_id)
        if result.ok:
            result.message_id = message_id
        return result

    def _send_once(self, chat_id: int, text: str, html_mode: bool, button: Button | None = None) -> SendResult:
        return self._request("sendMessage", chat_id, text, html_mode, button=button)

    def _request(self, method: str, chat_id: int, text: str, html_mode: bool,
                 extra: dict | None = None, button: Button | None = None) -> SendResult:
        self._limiter.wait(int(chat_id))
        payload = {
            "chat_id": chat_id,
            "text": text,
            "link_preview_options": {"is_disabled": True},
            **(extra or {}),
        }
        if button is not None:
            payload["reply_markup"] = button.markup()
        if html_mode:
            payload["parse_mode"] = "HTML"
        try:
            data = self.call(method, payload)
        except RuntimeError as exc:
            return SendResult(ok=False, error=str(exc))

        if data.get("ok"):
            res = data.get("result")
            return SendResult(ok=True, message_id=res.get("message_id") if isinstance(res, dict) else None)
        code = data.get("error_code") or data.get("http_status")
        desc = redact(data.get("description", "unknown error"), self._token)
        if code == 429:
            retry_after = float((data.get("parameters") or {}).get("retry_after", 5))
            return SendResult(ok=False, error=f"429 {desc}", retry_after=retry_after)
        # 403 = the user blocked the bot (or deleted their account); 400 "chat not
        # found" is the same for us. Nothing sent to that chat will get through.
        blocked = code == 403 or (code == 400 and "chat not found" in desc.lower())
        # 400 = bad request (e.g. formatting): retrying the same text won't help; 5xx might.
        return SendResult(ok=False, error=f"{code} {desc}", permanent=code in (400, 403), blocked=blocked)

    # --- receiving -------------------------------------------------------

    def get_updates(self, offset: int | None, timeout: int = 25) -> list[dict]:
        """Long-poll for new messages to the bot. Raises RuntimeError on failure."""
        payload: dict = {"timeout": timeout, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        data = self.call("getUpdates", payload, timeout=timeout + 15)
        if not data.get("ok"):
            code = data.get("error_code") or data.get("http_status")
            raise RuntimeError(f"{code} {redact(data.get('description', 'unknown error'), self._token)}")
        return list(data.get("result") or [])


class ConsoleNotifier:
    """Prints messages instead of sending them (`--console`)."""

    def __init__(self):
        self._next_id = 1

    def send(self, chat_id: int, text: str, button: Button | None = None) -> SendResult:
        print("\n" + "-" * 60 + f"\n(to chat {chat_id})\n" + console_text(text, button) + "\n" + "-" * 60,
              flush=True)
        self._next_id += 1
        return SendResult(ok=True, message_id=self._next_id - 1)

    def edit(self, chat_id: int, message_id: int, text: str, button: Button | None = None) -> SendResult:
        print("\n" + "-" * 60 + f"\n(edit of message {message_id} in chat {chat_id})\n"
              + console_text(text, button) + "\n" + "-" * 60, flush=True)
        return SendResult(ok=True, message_id=message_id)


def console_text(text: str, button: Button | None = None) -> str:
    """A message as plain text, with its button shown under it as [Open notice] <link>."""
    return strip_html(text) + (f"\n[{button.text}] {button.url}" if button else "")


def strip_html(text: str) -> str:
    text = re.sub(r'<a href="([^"]*)">([^<]*)</a>', lambda m: f"{m.group(2)}: {html.unescape(m.group(1))}", text)
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def utf16_len(text: str) -> int:
    """Telegram counts length in UTF-16 code units (emoji count as 2)."""
    return len(text.encode("utf-16-le")) // 2
