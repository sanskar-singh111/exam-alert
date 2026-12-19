"""A small fake of the Telegram Bot API for local tests: sendMessage, editMessageText, getUpdates.

Point the app at it with TELEGRAM_API_BASE=http://127.0.0.1:<port> (or `api_base=`), so
nothing on this computer ever talks to the real Telegram. Behaves like Telegram where it
matters here: message IDs count up per chat, a chat can block the bot (403), editing a
message to the same text is "not modified", and getUpdates long-polls with offsets.

Run it by hand:  python -m tests.fake_telegram --port 8081 --token 123:fake
"""

from __future__ import annotations

import argparse
import json
import re
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@dataclass
class Sent:
    chat_id: int
    message_id: int
    text: str
    at: float
    edits: list[str] = field(default_factory=list)
    markup: dict | None = None                                   # reply_markup it was sent with
    edit_markups: list[dict | None] = field(default_factory=list)   # reply_markup of each edit


class FakeTelegram:
    def __init__(self, token: str = "123456:fake-token-for-tests", host: str = "127.0.0.1", port: int = 0):
        self.token = token
        self.lock = threading.Condition()
        self.messages: list[Sent] = []          # every message the bot sent, in order
        self.calls: list[tuple[str, int | None, float]] = []   # (method, chat_id, time)
        self.blocked: set[int] = set()
        self._next_id: dict[int, int] = {}
        self._updates: list[dict] = []
        self._update_id = 100
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):   # keep test output quiet
                pass

            def do_POST(self):
                m = re.fullmatch(r"/bot(?P<token>[^/]+)/(?P<method>\w+)", self.path)
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                if not m or m["token"] != fake.token:
                    status, data = 401, {"ok": False, "error_code": 401, "description": "Unauthorized"}
                else:
                    status, data = fake.handle(m["method"], body)
                raw = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer((host, port), Handler)
        self.server.daemon_threads = True
        self.url = f"http://{host}:{self.server.server_address[1]}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    # --- lifecycle -------------------------------------------------------

    def start(self) -> "FakeTelegram":
        self._thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()

    # --- the Bot API -----------------------------------------------------

    def handle(self, method: str, body: dict) -> tuple[int, dict]:
        chat = body.get("chat_id")
        chat = int(chat) if chat is not None else None
        with self.lock:
            self.calls.append((method, chat, time.monotonic()))
            if method in ("sendMessage", "editMessageText") and chat in self.blocked:
                return 403, {"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked by the user"}
            if method == "sendMessage":
                self._next_id[chat] = self._next_id.get(chat, 0) + 1
                msg = Sent(chat, self._next_id[chat], body.get("text", ""), time.monotonic(),
                           markup=body.get("reply_markup"))
                self.messages.append(msg)
                self.lock.notify_all()
                return 200, {"ok": True, "result": {"message_id": msg.message_id, "chat": {"id": chat}}}
            if method == "editMessageText":
                msg = next((x for x in self.messages
                            if x.chat_id == chat and x.message_id == body.get("message_id")), None)
                if msg is None:
                    return 400, {"ok": False, "error_code": 400, "description": "Bad Request: message to edit not found"}
                current = msg.edits[-1] if msg.edits else msg.text
                if body.get("text") == current:
                    return 400, {"ok": False, "error_code": 400,
                                 "description": "Bad Request: message is not modified"}
                msg.edits.append(body.get("text", ""))
                msg.edit_markups.append(body.get("reply_markup"))
                self.lock.notify_all()
                return 200, {"ok": True, "result": {"message_id": msg.message_id}}
            if method == "getUpdates":
                return 200, {"ok": True, "result": self._get_updates(body)}
        return 404, {"ok": False, "error_code": 404, "description": "Not Found: method not found"}

    def _get_updates(self, body: dict) -> list[dict]:
        """Called with the lock held. Long-polls like Telegram (an offset confirms older updates)."""
        offset = body.get("offset")
        if offset is not None and offset < 0:      # offset=-1: only the newest one
            self._updates = self._updates[-1:]
            return list(self._updates)
        if offset:
            self._updates = [u for u in self._updates if u["update_id"] >= offset]
        deadline = time.monotonic() + float(body.get("timeout") or 0)
        while not self._updates and time.monotonic() < deadline:
            self.lock.wait(timeout=deadline - time.monotonic())
        return list(self._updates)

    # --- test helpers ----------------------------------------------------

    def user_says(self, chat_id: int, text: str, chat_type: str = "private") -> None:
        """A person writes to the bot."""
        with self.lock:
            self._update_id += 1
            self._updates.append({"update_id": self._update_id, "message": {
                "message_id": self._update_id, "date": int(time.time()), "text": text,
                "chat": {"id": chat_id, "type": chat_type},
                "from": {"id": chat_id, "is_bot": False, "first_name": "Test"}}})
            self.lock.notify_all()

    def block(self, chat_id: int) -> None:
        with self.lock:
            self.blocked.add(chat_id)

    def to(self, chat_id: int) -> list[Sent]:
        with self.lock:
            return [m for m in self.messages if m.chat_id == chat_id]

    def wait_for(self, predicate, timeout: float = 10.0):
        """Wait until predicate() is truthy; return its value."""
        deadline = time.monotonic() + timeout
        with self.lock:
            while True:
                value = predicate()
                if value or time.monotonic() >= deadline:
                    return value
                self.lock.wait(timeout=min(0.2, max(0.0, deadline - time.monotonic())))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--token", default="123456:fake-token-for-tests")
    args = parser.parse_args()
    fake = FakeTelegram(token=args.token, port=args.port)
    print(f"Fake Telegram on {fake.url} (token {args.token}). Ctrl+C to stop.", flush=True)
    try:
        fake.server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
