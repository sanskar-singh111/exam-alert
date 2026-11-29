"""Print your Telegram chat ID with the bot (and optionally save it to .env).

1. Put TELEGRAM_BOT_TOKEN in .env (copy .env.example to .env first).
2. Send any message (e.g. "hi") to your bot in Telegram.
3. Run:  python scripts/get_chat_id.py          (just print)
         python scripts/get_chat_id.py --save   (also write TELEGRAM_CHAT_ID into .env)

The token itself is never printed.

Only for first-time setup: it reads the bot's incoming messages (getUpdates), so
don't run it while the bot is running anywhere (e.g. on the Azure VM). It would
take people's commands away from the running bot.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv  # noqa: E402

from exam_alert.telegram import TelegramNotifier  # noqa: E402

ENV_FILE = PROJECT_ROOT / ".env"


def save_chat_id(chat_id: str) -> None:
    """Set TELEGRAM_CHAT_ID in .env, keeping every other line unchanged."""
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    out, replaced = [], False
    for line in lines:
        if line.strip().startswith("TELEGRAM_CHAT_ID="):
            out.append(f"TELEGRAM_CHAT_ID={chat_id}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"TELEGRAM_CHAT_ID={chat_id}")
    ENV_FILE.write_text("\n".join(out) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--save", action="store_true", help="write the chat ID into .env")
    args = parser.parse_args()

    if not ENV_FILE.exists():
        print(f"No .env file found. Copy .env.example to .env and put your bot token in it:\n  {ENV_FILE}")
        return 2
    load_dotenv(ENV_FILE)
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or "paste-your" in token:
        print("TELEGRAM_BOT_TOKEN is missing in .env. Open .env and paste the token from @BotFather.")
        return 2

    bot = TelegramNotifier(token)
    try:
        me = bot.call("getMe")
        if not me.get("ok"):
            print(f"Telegram rejected the token ({me.get('error_code')} {me.get('description')}). "
                  "Check TELEGRAM_BOT_TOKEN in .env.")
            return 1
        print(f"Bot: @{me['result'].get('username')}")
        data = bot.call("getUpdates", {"allowed_updates": ["message"]})
    except RuntimeError as exc:
        print(f"Could not reach Telegram: {exc}")
        return 1
    if not data.get("ok"):
        print(f"getUpdates failed: {data.get('error_code')} {data.get('description')}")
        return 1

    chats = {}
    for update in data.get("result", []):
        msg = update.get("message") or update.get("edited_message") or {}
        chat = msg.get("chat") or {}
        if "id" in chat:
            name = chat.get("username") or chat.get("first_name") or chat.get("title") or ""
            chats[str(chat["id"])] = (chat.get("type", "?"), name)

    if not chats:
        print("No messages found. Send any message (e.g. 'hi') to the bot in Telegram, "
              "then run this again. (Telegram only keeps messages for 24 hours.)")
        return 1

    for chat_id, (kind, name) in chats.items():
        print(f"Chat ID: {chat_id}   ({kind} chat with {name})")
    if args.save:
        if len(chats) > 1:
            print("More than one chat found; not saving. Put the right one in .env by hand.")
            return 1
        save_chat_id(next(iter(chats)))
        print("Saved TELEGRAM_CHAT_ID to .env")
    return 0


if __name__ == "__main__":
    sys.exit(main())
