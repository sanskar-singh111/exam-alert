"""Set the bot's command menu, description and short description in Telegram.

Run it ON THE SERVER where the bot runs (it reads the token and owner chat ID from .env):

    sudo -u examalert /opt/exam-alert/venv/bin/python /opt/exam-alert/scripts/set_bot_profile.py           # show only
    sudo -u examalert /opt/exam-alert/venv/bin/python /opt/exam-alert/scripts/set_bot_profile.py --apply   # set them

Without --apply it only prints what it would set and calls nothing. It is safe to
run while the bot is running: these calls don't read the bot's messages.

Everyone sees the normal command menu; the owner's chat also gets the owner commands.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent

SHORT_DESCRIPTION = (
    "Unofficial alerts for new RRB and UPSC exam notices: results, answer keys, admit cards. "
    "Not linked to RRB or UPSC."
)

DESCRIPTION = (
    "Get a Telegram message when a new notice appears on the RRB regional websites or the UPSC "
    "website: results, answer keys, admit cards, notifications. Choose RRB, UPSC or only the "
    "defence exams (CDS, NDA) with /exam.\n\n"
    "Unofficial: not affiliated with RRB, UPSC, Indian Railways or any government body. "
    "Always confirm on the official website.\n\n"
    "Free, no guarantee of delivery or timing. Send /start to begin; "
    "/privacy and /terms explain what is stored and the limits."
)

COMMANDS = [
    ("start", "Start and see how it works"),
    ("exam", "Choose exam boards: /exam upsc, /exam defence"),
    ("follow", "One exam: /follow 06/2024 (RRB) or /follow cds"),
    ("region", "Only RRB notices from a region, e.g. /region Mumbai"),
    ("category", "Only one stage: pre, exam or post"),
    ("all", "Every notice from your boards"),
    ("list", "What you get now"),
    ("unexam", "Remove an exam board"),
    ("unfollow", "Stop following an exam"),
    ("unregion", "Remove a region"),
    ("help", "All commands"),
    ("privacy", "What is stored about you"),
    ("terms", "Rules and limits (unofficial bot)"),
    ("stop", "Delete your data and stop all messages"),
]

OWNER_COMMANDS = COMMANDS + [
    ("allow", "Owner: let a chat use the bot"),
    ("deny", "Owner: remove a chat and its data"),
    ("users", "Owner: user counts"),
    ("status", "Owner: uptime, checks, backup"),
]


def check_limits() -> None:
    """Telegram's limits: short description 120, description 512, command description 256."""
    assert len(SHORT_DESCRIPTION) <= 120, len(SHORT_DESCRIPTION)
    assert len(DESCRIPTION) <= 512, len(DESCRIPTION)
    for name, text in OWNER_COMMANDS:
        assert name.islower() and 1 <= len(name) <= 32 and 1 <= len(text) <= 256, name


def call(token: str, method: str, payload: dict) -> None:
    resp = requests.post(f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=20)
    data = resp.json()
    if not data.get("ok"):
        sys.exit(f"{method} failed: {data.get('error_code')} {data.get('description')}")
    print(f"{method}: ok")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--apply", action="store_true", help="really set them (default: only show)")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    args = parser.parse_args()
    check_limits()

    print(f"Short description ({len(SHORT_DESCRIPTION)}/120):\n  {SHORT_DESCRIPTION}\n")
    print(f"Description ({len(DESCRIPTION)}/512):\n  " + DESCRIPTION.replace("\n", "\n  ") + "\n")
    print("Command menu (everyone):")
    for name, text in COMMANDS:
        print(f"  /{name} - {text}")
    print("Owner's chat also gets:")
    for name, text in OWNER_COMMANDS[len(COMMANDS):]:
        print(f"  /{name} - {text}")
    if not args.apply:
        print("\nNothing was sent. Run again with --apply to set these.")
        return 0

    load_dotenv(args.env_file, override=False)
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    owner = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not owner:
        sys.exit(f"TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in {args.env_file}")

    def menu(commands):
        return [{"command": n, "description": d} for n, d in commands]

    print()
    call(token, "setMyShortDescription", {"short_description": SHORT_DESCRIPTION})
    call(token, "setMyDescription", {"description": DESCRIPTION})
    call(token, "setMyCommands", {"commands": menu(COMMANDS), "scope": {"type": "default"}})
    call(token, "setMyCommands", {"commands": menu(OWNER_COMMANDS),
                                  "scope": {"type": "chat", "chat_id": int(owner)}})
    print("Done. Telegram apps may take a few minutes to show the new texts.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
