"""Bot commands (/follow, /region, ...) and the long-polling loop that receives them.

Only private chats are handled; groups and channels are ignored. Nothing about a
user is stored except their chat ID, filters, created/updated times and whether
they blocked the bot. Message text, names and usernames are never stored or logged.

The owner also has /allow, /deny, /users and /status. For anyone else these
behave exactly like commands that don't exist.
"""

from __future__ import annotations

import difflib
import html
import logging
import re
import threading
import time
from collections import deque
from dataclasses import replace
from datetime import datetime
from typing import Callable

from .alerts import IST, fmt_ist
from .config import SourceConfig
from .models import utc_now
from .status import code_version, disk_free, fmt_duration, fmt_size, latest_backup, machine_uptime
from .storage import NoticeStore
from .subscriptions import (CATEGORY_LABELS, MAX_FOLLOWS, Access, Filters, parse_category, parse_cen)
from .telegram import SendResult, TelegramNotifier

log = logging.getLogger(__name__)

POLL_TIMEOUT = 25            # seconds Telegram holds a getUpdates request open
OFFSET_KEY = "updates_offset"

NOT_OPEN = ("Sorry, this bot isn't open to everyone yet. It's in a small private test for now. "
            "Please check back later. If you were invited, send /start to ask for access.\n\n"
            "/privacy and /terms explain how the bot works.")

OWNER_COMMANDS = frozenset({"allow", "deny", "users", "status"})
ACCESS_REQUEST_EVERY = 24 * 3600   # seconds: at most one access request to the owner per chat

# Commands anyone may use, even a chat that isn't allowed: they store and send nothing else.
OPEN_COMMANDS = frozenset({"privacy", "terms"})
# Commands that never create a user, so they still work when the user cap is reached.
NO_ACCOUNT_COMMANDS = frozenset({"help", "list", "stop"}) | OPEN_COMMANDS

# Abuse limits.
MAX_TEXT_LENGTH = 500        # longer messages are ignored without a reply
RATE_LIMIT = 20              # commands per chat ...
RATE_WINDOW = 60             # ... per this many seconds; the owner is exempt
DEFAULT_MAX_USERS = 300
CAP_WARN_SHARE = 0.8         # tell the owner once when this share of MAX_USERS is taken
CAP_RESET_SHARE = 0.7        # ... and again only after it fell below this share
CAP_ALERT_KEY = "user_cap_alert_sent"

REPO_URL = "https://github.com/sanskar-singh111/exam-alert"
PRIVACY_URL = f"{REPO_URL}/blob/main/PRIVACY.md"
TERMS_URL = f"{REPO_URL}/blob/main/TERMS.md"
CONTACT = "isanskarsingh06@gmail.com"

UNOFFICIAL = ("ℹ️ <i>Unofficial bot: not affiliated with RRB, Indian Railways or any government body. "
              "Always confirm on the official RRB website.</i>")

TOO_FAST = (f"You're sending commands very fast. Please wait a minute and try again "
            f"(the limit is {RATE_LIMIT} a minute).")

USERS_FULL = ("Sorry, this bot is full right now: it has reached the number of people it can serve. "
              "Please try again later.\n\n/privacy and /terms explain how the bot works.")

PRIVACY_TEXT = (
    "🔒 <b>Privacy</b>\n"
    "• <b>Stored:</b> your chat ID, your filters (/follow, /region, /category), when you joined and "
    "last changed them, and whether you blocked the bot. Also which notices were sent to you, so you "
    "never get one twice. No name, username, phone number or message text.\n"
    "• <b>Why:</b> only to send you the notices you asked for. Nothing is sold or shared.\n"
    "• <b>Where:</b> a server in a Microsoft Azure data centre in India.\n"
    "• <b>How long:</b> until you send /stop, which deletes it at once. If you block the bot, it is "
    "deleted after 30 days. Server logs (chat ID and command name only) are deleted within about "
    "a month, backups after 7 days.\n"
    "• Telegram itself also handles your messages, under its own privacy policy.\n\n"
    f"Full text: <a href=\"{PRIVACY_URL}\">PRIVACY.md</a>\nQuestions: {CONTACT}")

TERMS_TEXT = (
    "📄 <b>Terms</b>\n"
    "• <b>Unofficial and free:</b> not affiliated with RRB, Indian Railways or any government body. "
    "Always confirm on the official RRB website.\n"
    "• <b>No guarantee:</b> notices can arrive late, be missed or be wrong. The bot reads the RRB "
    "websites, which change and go down, and the server can fail. Don't rely on it alone for "
    "deadlines.\n"
    "• <b>No liability</b> for missed, late or wrong notices, or anything that follows from them.\n"
    f"• <b>Fair use:</b> at most {RATE_LIMIT} commands a minute. Chats that abuse the bot may be "
    "blocked. The service can change or stop at any time.\n\n"
    f"Full text: <a href=\"{TERMS_URL}\">TERMS.md</a>\nQuestions: {CONTACT}")


def cap_alert_text(count: int, max_users: int) -> str:
    return (f"👥 <b>{count} of {max_users} user places are taken</b> ({count * 100 // max_users}%). "
            f"At {max_users}, new people get a polite “full” reply (chats you allowed by name still "
            "get in). To allow more, raise MAX_USERS in .env and restart.")

WELCOME_ALLOWED = ("✅ <b>You're in!</b> You can use this bot now. It sends <b>RRB exam notices</b> "
                   "(results, admit cards, answer keys, ...) as soon as they appear.\n\n"
                   "Choose what you want:\n"
                   "/follow 06/2024 — one exam (CEN number)\n"
                   "/region Mumbai — one region\n"
                   "/all — everything\n\n"
                   "/help shows all commands.\n\n" + UNOFFICIAL)


def access_request_text(chat_id: int) -> str:
    return f"Access request from chat <code>{chat_id}</code>. Reply <code>/allow {chat_id}</code>"

# Old or common names people may type for a region.
REGION_ALIASES = {"bangalore": "bengaluru", "trivandrum": "thiruvananthapuram", "allahabad": "prayagraj",
                  "bombay": "mumbai", "calcutta": "kolkata", "madras": "chennai", "hyderabad": "secunderabad",
                  "jammu-srinagar": "jammu", "srinagar": "jammu"}

_CEN_TOKEN = re.compile(r"(?:CEN\s*(?:NO\.?)?\s*)?(?:RPF\s*)?\d{1,2}\s*[/\-.]\s*\d{4}", re.IGNORECASE)


def _quote(text: str, limit: int = 30) -> str:
    text = text.strip()
    return html.escape(text if len(text) <= limit else text[:limit - 1] + "…")


class CommandHandler:
    """Turns one command from an allowed user into a reply (HTML)."""

    def __init__(self, store: NoticeStore, sources: list[SourceConfig], access: Access,
                 send: Callable[[int, str], SendResult] | None = None, version: str | None = None,
                 started_at: datetime | None = None, max_users: int = DEFAULT_MAX_USERS):
        self.store, self.sources, self.access = store, sources, access
        self.max_users = max_users
        self.send = send                     # for messages to other chats (the /allow welcome)
        self.version = version or code_version()
        self.started_at = started_at or utc_now()
        self.labels = {s.name: s.label or s.name for s in sources}
        self._regions: dict[str, str] = {}      # lower-case label or name -> source name
        for s in sources:
            self._regions[(s.label or s.name).lower()] = s.name
            self._regions[s.name.lower()] = s.name
            self._regions[re.sub(r"^rrb\s+", "", s.name.lower())] = s.name
        for alias, target in REGION_ALIASES.items():
            if target in self._regions:
                self._regions.setdefault(alias, self._regions[target])

    # --- entry point -----------------------------------------------------

    def handle(self, chat_id: int, text: str) -> str:
        text = (text or "").strip()
        if not text.startswith("/"):
            return "I only understand commands. Send /help to see them."
        parts = text.split(maxsplit=1)
        command = parts[0][1:].split("@", 1)[0].lower()
        args = parts[1].strip() if len(parts) > 1 else ""
        method = getattr(self, f"cmd_{command}", None) if self.is_known(chat_id, command) else None
        if method is None:
            return f"Sorry, I don't know /{_quote(command, 20)}. Send /help to see what I can do."
        user = self.store.get_user(chat_id)
        if user is None and command not in NO_ACCOUNT_COMMANDS and self._cap_reached(chat_id):
            log.info("Chat %s: not added, the user cap (%d) is reached", chat_id, self.max_users)
            return USERS_FULL
        if user and user.blocked:              # they wrote to us, so they unblocked the bot
            self.store.save_user(chat_id, user.filters)
        reply = method(chat_id, args)
        if chat_id != self.access.owner and (user is None) != (self.store.get_user(chat_id) is None):
            self._check_cap_alert()            # someone joined or left
        return reply

    # --- user cap ----------------------------------------------------------

    def _cap_reached(self, chat_id: int) -> bool:
        """True if a new user can't be added. The owner and chats allowed by name always can."""
        if chat_id == self.access.owner or self.access.is_named(chat_id):
            return False
        return self.store.user_count() >= self.max_users

    def _check_cap_alert(self) -> None:
        """Tell the owner once when CAP_WARN_SHARE of MAX_USERS is taken (again only after a real drop)."""
        count = self.store.user_count()
        sent = self.store.get_state(CAP_ALERT_KEY) == "1"
        if not sent and count >= self.max_users * CAP_WARN_SHARE:
            if self.send is None:
                return
            result = self.send(self.access.owner, cap_alert_text(count, self.max_users))
            if result.ok:
                self.store.set_state(CAP_ALERT_KEY, "1")
                log.info("Told the owner that %d of %d user places are taken", count, self.max_users)
            else:
                log.warning("User cap warning could not be sent to the owner: %s", result.error)
        elif sent and count < self.max_users * CAP_RESET_SHARE:
            self.store.set_state(CAP_ALERT_KEY, "0")

    def is_known(self, chat_id: int, command: str) -> bool:
        """`command` without the slash. Owner commands only exist for the owner."""
        if not re.fullmatch(r"[a-z]+", command) or not hasattr(self, f"cmd_{command}"):
            return False
        return command not in OWNER_COMMANDS or chat_id == self.access.owner

    # --- helpers ---------------------------------------------------------

    def _filters(self, chat_id: int) -> Filters:
        user = self.store.get_user(chat_id)
        return user.filters if user else Filters()

    def _save(self, chat_id: int, filters: Filters) -> None:
        self.store.save_user(chat_id, filters)

    def _owner_note(self, chat_id: int) -> str:
        return ("\n\n<i>You're the owner, so you get every notice and the health messages anyway.</i>"
                if chat_id == self.access.owner else "")

    def summary(self, chat_id: int, f: Filters | None = None) -> str:
        f = f or self._filters(chat_id)
        if f.all:
            body = f"You get <b>every notice</b> from all {len(self.sources)} regions."
        elif not f.active:
            body = ("You haven't chosen anything yet, so you won't get alerts.\n"
                    "Use /follow, /region, /category or /all.")
        else:
            lines = []
            if f.cens:
                lines.append(f"• CEN: {', '.join(f.cens)} ({len(f.cens)}/{MAX_FOLLOWS})")
            if f.regions:
                lines.append("• Region: " + ", ".join(self.labels.get(r, r) for r in f.regions))
            if f.categories:
                lines.append("• Stage: " + ", ".join(CATEGORY_LABELS[c] for c in f.categories))
            body = "Your alerts:\n" + "\n".join(lines)
            if len(lines) > 1:
                body += "\nYou get a notice when it matches <b>all</b> of these."
        return body + self._owner_note(chat_id)

    def _parse_cens(self, args: str) -> tuple[list[str], str]:
        """CENs in `args`, and whatever was left that isn't one."""
        cens = []
        for m in _CEN_TOKEN.finditer(args):
            cen = parse_cen(m.group(0))
            if cen and cen not in cens:
                cens.append(cen)
        leftover = _CEN_TOKEN.sub(" ", args).strip(" ,;\n\t")
        if leftover or not cens:
            return [], leftover or args
        return cens, ""

    def _parse_regions(self, args: str) -> tuple[list[str], list[str]]:
        """Source names for the region names in `args`, and the names that matched nothing."""
        found, unknown = [], []
        for part in re.split(r"[,;\n]+", args):
            p = re.sub(r"^rrb\s+", "", part.strip().lower())
            if not p:
                continue
            names = [p] if p in self._regions else p.split()
            for name in names:
                if name in self._regions:
                    if self._regions[name] not in found:
                        found.append(self._regions[name])
                else:
                    unknown.append(name)
        return found, unknown

    def _region_hint(self, name: str) -> str:
        labels = sorted({(s.label or s.name) for s in self.sources})
        lower = {l.lower(): l for l in labels}
        close = difflib.get_close_matches(name.lower(), list(lower), n=3, cutoff=0.6)
        close += [k for k in lower if len(name) >= 3 and k.startswith(name.lower()) and k not in close]
        if close:
            return f"I don't know the region “{_quote(name)}”. Did you mean: {', '.join(lower[c] for c in close[:3])}?"
        return f"I don't know the region “{_quote(name)}”. The regions are: {', '.join(labels)}."

    # --- commands --------------------------------------------------------

    def cmd_start(self, chat_id: int, args: str) -> str:
        user = self.store.get_user(chat_id)
        if user is None:
            self._save(chat_id, Filters())
            hello = "👋 Hi! I send <b>RRB exam notices</b> (results, admit cards, answer keys, ...) " \
                    "as soon as they appear on the RRB regional websites."
        else:
            hello = "👋 Welcome back!"
        return (f"{hello}\n\nChoose what you want:\n"
                "/follow 06/2024 — one exam (CEN number)\n"
                "/region Mumbai — one region\n"
                "/category post — a stage: pre, exam or post\n"
                "/all — everything\n\n"
                "/list shows your choices, /help all commands, /stop deletes your data.\n\n"
                + self.summary(chat_id) + "\n\n" + UNOFFICIAL)

    def cmd_help(self, chat_id: int, args: str) -> str:
        return ("<b>Commands</b>\n"
                "/follow 06/2024 — get notices for a CEN (up to 20; several at once: /follow 06/2024 07/2024). "
                "RPF notices: /follow RPF 01/2024\n"
                "/unfollow 06/2024 — stop following it (/unfollow all: every CEN)\n"
                "/region Mumbai — only notices from that region (several: /region Mumbai, Patna)\n"
                "/unregion Mumbai — remove a region (/unregion all)\n"
                "/category pre|exam|post — only that stage: pre = notifications and applications, "
                "exam = admit cards and city intimation, post = answer keys and results "
                "(/category all: every stage)\n"
                "/all — every notice (clears the filters above)\n"
                "/list — what you get now\n"
                "/stop — delete everything stored about you and stop all messages\n"
                "/privacy — what is stored about you and for how long\n"
                "/terms — the rules and limits of this free service\n\n"
                "A notice reaches you when it matches <b>all</b> the filters you set: "
                "/follow 06/2024 + /region Mumbai = only 06/2024 notices from Mumbai.\n\n"
                + UNOFFICIAL
                + ("\n\n<b>Owner only</b>\n"
                   "/allow 123456789 — let that chat use the bot (and send it a welcome)\n"
                   "/deny 123456789 — delete that chat's data and stop all messages to it\n"
                   "/users — how many people use the bot (/users ids: with chat IDs)\n"
                   "/status — uptime, version, checks, last alert, backup, disk"
                   if chat_id == self.access.owner else ""))

    def cmd_follow(self, chat_id: int, args: str) -> str:
        if not args:
            return "Which CEN? For example: /follow 06/2024"
        cens, bad = self._parse_cens(args)
        if not cens:
            return (f"I couldn't read “{_quote(bad)}” as a CEN number. "
                    "Write it like /follow 06/2024 (or /follow RPF 01/2024).")
        f = self._filters(chat_id)
        new = [c for c in cens if c not in f.cens]
        if len(f.cens) + len(new) > MAX_FOLLOWS:
            return (f"You can follow up to {MAX_FOLLOWS} CENs. You follow {len(f.cens)} now, "
                    "so /unfollow some first.")
        was_all = f.all
        f = replace(f, all=False, cens=f.cens + new)
        self._save(chat_id, f)
        head = (f"✅ Following {', '.join(new)}." if new else f"You already follow {', '.join(cens)}.")
        if was_all:
            head += " You no longer get everything, only notices matching your filters."
        return head + "\n\n" + self.summary(chat_id, f)

    def cmd_unfollow(self, chat_id: int, args: str) -> str:
        f = self._filters(chat_id)
        if args.lower() == "all":
            gone = f.cens
        else:
            if not args:
                return "Which CEN? For example: /unfollow 06/2024 (or /unfollow all)"
            cens, bad = self._parse_cens(args)
            if not cens:
                return f"I couldn't read “{_quote(bad)}” as a CEN number. Write it like /unfollow 06/2024."
            gone = [c for c in cens if c in f.cens]
            if not gone:
                return f"You weren't following {', '.join(cens)}.\n\n" + self.summary(chat_id, f)
        f = replace(f, cens=[c for c in f.cens if c not in gone])
        self._save(chat_id, f)
        head = f"✅ Stopped following {', '.join(gone)}." if gone else "You weren't following any CEN."
        return head + "\n\n" + self.summary(chat_id, f)

    def cmd_region(self, chat_id: int, args: str) -> str:
        if not args:
            return "Which region? For example: /region Mumbai"
        regions, unknown = self._parse_regions(args)
        if unknown:
            return self._region_hint(unknown[0])
        f = self._filters(chat_id)
        new = [r for r in regions if r not in f.regions]
        was_all = f.all
        f = replace(f, all=False, regions=f.regions + new)
        self._save(chat_id, f)
        names = ", ".join(self.labels[r] for r in (new or regions))
        head = f"✅ Added {names}." if new else f"You already have {names}."
        if was_all:
            head += " You no longer get everything, only notices matching your filters."
        return head + "\n\n" + self.summary(chat_id, f)

    def cmd_unregion(self, chat_id: int, args: str) -> str:
        f = self._filters(chat_id)
        if args.lower() == "all":
            gone = f.regions
        else:
            if not args:
                return "Which region? For example: /unregion Mumbai (or /unregion all)"
            regions, unknown = self._parse_regions(args)
            if unknown:
                return self._region_hint(unknown[0])
            gone = [r for r in regions if r in f.regions]
            if not gone:
                return (f"{', '.join(self.labels[r] for r in regions)} wasn't in your list.\n\n"
                        + self.summary(chat_id, f))
        f = replace(f, regions=[r for r in f.regions if r not in gone])
        self._save(chat_id, f)
        head = (f"✅ Removed {', '.join(self.labels[r] for r in gone)}." if gone
                else "You had no regions set.")
        return head + "\n\n" + self.summary(chat_id, f)

    def cmd_category(self, chat_id: int, args: str) -> str:
        if not args:
            return "Which stage? /category pre, /category exam or /category post (or /category all)"
        f = self._filters(chat_id)
        words = [w for w in re.split(r"[,\s]+", args.lower()) if w]
        if words in (["all"], ["any"]):
            f = replace(f, categories=[])
            self._save(chat_id, f)
            return "✅ Every stage again.\n\n" + self.summary(chat_id, f)
        keys = []
        for w in words:
            key = parse_category(w)
            if key is None:
                return (f"I don't know the stage “{_quote(w)}”. Use pre (notifications, applications), "
                        "exam (admit cards, city intimation) or post (answer keys, results).")
            if key not in keys:
                keys.append(key)
        was_all = f.all
        f = replace(f, all=False, categories=[k for k in CATEGORY_LABELS if k in keys])
        self._save(chat_id, f)
        head = "✅ Stage set to " + ", ".join(CATEGORY_LABELS[k] for k in f.categories) + "."
        if was_all:
            head += " You no longer get everything, only notices matching your filters."
        return head + "\n\n" + self.summary(chat_id, f)

    def cmd_all(self, chat_id: int, args: str) -> str:
        f = Filters(all=True)
        self._save(chat_id, f)
        return ("✅ You'll get every notice. Use /follow, /region or /category to narrow it down."
                + self._owner_note(chat_id))

    def cmd_list(self, chat_id: int, args: str) -> str:
        return self.summary(chat_id)

    def cmd_privacy(self, chat_id: int, args: str) -> str:
        return PRIVACY_TEXT

    def cmd_terms(self, chat_id: int, args: str) -> str:
        return TERMS_TEXT

    def cmd_stop(self, chat_id: int, args: str) -> str:
        if chat_id == self.access.owner:
            self.store.forget_filters(chat_id)   # the owner's alert history stays
            return ("You're the owner, so you'll still get every notice and the health messages "
                    "(that is set on the server). Your saved filters were cleared.")
        self.store.delete_user(chat_id)
        return ("✅ Done. I deleted everything I had stored about you (your chat ID and your filters), "
                "and you won't get any more messages.\nSend /start if you ever want to come back.")


    # --- owner commands (unknown for everyone else, see is_known) -----------

    def _chat_arg(self, args: str, command: str) -> int | str:
        """The chat ID in `args`, or a reply explaining what's wrong."""
        if not re.fullmatch(r"\d{1,15}", args.strip()):
            return f"Which chat? For example: /{command} 123456789 (the number from the access request)."
        return int(args)

    def cmd_allow(self, chat_id: int, args: str) -> str:
        target = self._chat_arg(args, "allow")
        if isinstance(target, str):
            return target
        if target == self.access.owner:
            return "That's your own chat. The owner can always use the bot."
        if self.access.can_use(target):
            return f"Chat {target} can already use the bot."
        self.store.allow_chat(target)
        self.access.grant(target)
        log.info("Owner allowed chat %s", target)
        head = f"✅ Chat {target} can use the bot now."
        if self.send is None:
            return head + " They can send /start to begin."
        result = self.send(target, WELCOME_ALLOWED)
        if result.ok:
            return head + " I sent them a welcome."
        log.warning("Welcome to chat %s failed: %s", target, result.error)
        return (head + f" The welcome couldn't be sent ({_quote(result.error or 'unknown error', 80)}); "
                "they can send /start to begin.")

    def cmd_deny(self, chat_id: int, args: str) -> str:
        target = self._chat_arg(args, "deny")
        if isinstance(target, str):
            return target
        if target == self.access.owner:
            return "That's your own chat. The owner can't be denied."
        could_use = self.access.can_use(target)
        had_data = self.store.get_user(target) is not None
        in_env = target in self.access.allowed
        # Take access away first, so the alert thread stops sending right now, then delete.
        self.access.revoke(target)
        self.store.deny_chat(target, keep_entry=self.access.needs_revoke_entry(target))
        log.info("Owner denied chat %s", target)
        if not could_use and not had_data:
            return f"Chat {target} wasn't allowed and nothing was stored about it. It still can't use the bot."
        reply = (f"✅ Chat {target} is denied. I deleted everything stored about it "
                 "and it gets no more messages.")
        if in_env:
            reply += " It's also in ALLOWED_CHAT_IDS in .env: /deny wins, but you can remove it there too."
        return reply

    def cmd_users(self, chat_id: int, args: str) -> str:
        if args.lower() not in ("", "ids"):
            return "Send /users for the counts, or /users ids to see the chat IDs too."
        owner = self.access.owner
        users = [u for u in self.store.users() if u.chat_id != owner]
        allowed = self.access.allowed_chats()
        from_env = allowed & set(self.access.allowed)
        active = [u for u in users if u.filters.active and not u.blocked and self.access.can_use(u.chat_id)]
        blocked = [u for u in users if u.blocked]
        if self.access.mode == "public":
            allowed_line = "Allowed: everyone (public mode)"
        else:
            allowed_line = f"Allowed: {len(allowed)} ({len(from_env)} in .env, {len(allowed - from_env)} with /allow)"
        lines = ["👥 <b>Users</b> (not counting you)",
                 f"Total: {len(users)} (have used the bot)",
                 allowed_line,
                 f"With active filters: {len(active)}",
                 f"Blocked the bot: {len(blocked)}"]
        denied = sorted(self.access.revoked)
        if denied:
            lines.append(f"Denied (overriding .env or public mode): {len(denied)}")
        if args.lower() == "ids":
            def state(u):
                return "blocked" if u.blocked else "no access" if not self.access.can_use(u.chat_id) \
                    else "filters" if u.filters.active else "no filters"
            lines.append("")
            lines.append("Allowed: " + (", ".join(
                f"<code>{c}</code> ({'.env' if c in from_env else '/allow'})" for c in sorted(allowed)) or "none"))
            lines.append("Used the bot: " + (", ".join(
                f"<code>{u.chat_id}</code> ({state(u)})" for u in users) or "none"))
            if denied:
                lines.append("Denied: " + ", ".join(f"<code>{c}</code>" for c in denied))
        return "\n".join(lines)

    def cmd_status(self, chat_id: int, args: str) -> str:
        now = utc_now()
        running = f"Running for {fmt_duration(now - self.started_at)} (since {fmt_ist(self.started_at)})"
        up = machine_uptime()
        if up is not None:
            running += f"; server up {fmt_duration(up)}"
        today = now.astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
        checks, failed = self.store.checks_between(today)
        last = self.store.last_alert_at()
        lines = ["📊 <b>Status</b>",
                 running,
                 f"Code: {html.escape(self.version)}",
                 f"Today (IST): {checks:,} checks, {failed} failed",
                 "Last alert: " + (fmt_ist(last) if last else "none yet")]
        path = self.store.path
        if path is not None:
            backup = latest_backup(path.parent / "backups")
            lines.append(f"Last backup: {html.escape(backup[0])} ({fmt_size(backup[1])})" if backup
                         else "Last backup: none found")
            try:
                size = sum(p.stat().st_size for p in (path, path.with_name(path.name + "-wal")) if p.exists())
                lines.append(f"Database: {fmt_size(size)}")
            except OSError:
                lines.append("Database: size unknown")
            disk = disk_free(path.parent)
            if disk:
                lines.append(f"Disk free: {fmt_size(disk[0])} of {fmt_size(disk[1])}")
        return "\n".join(lines)


class Poller:
    """Receives commands with getUpdates long polling (no open ports needed) on its own thread."""

    def __init__(self, client: TelegramNotifier, store: NoticeStore, handler: CommandHandler, access: Access,
                 poll_timeout: int = POLL_TIMEOUT, clock: Callable[[], float] = time.monotonic):
        self.client, self.store, self.handler, self.access = client, store, handler, access
        self.poll_timeout = poll_timeout
        if handler.send is None:            # the /allow welcome goes out on this thread's client
            handler.send = client.send
        # chat ID -> when the owner was last told it asked for access. In memory only:
        # nothing about someone who isn't allowed is ever stored.
        self._requested: dict[int, float] = {}
        # chat ID -> times of its recent commands (rate limit), and chats already told to slow
        # down in this window. In memory only.
        self._recent: dict[int, deque[float]] = {}
        self._told_slow: set[int] = set()
        self._clock = clock
        self.stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    # --- loop ------------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name="telegram-poller", daemon=True)
        self._thread.start()

    def stop(self, wait: float = POLL_TIMEOUT + 20) -> None:
        self.stop_event.set()
        if self._thread:
            self._thread.join(timeout=wait)

    def run(self) -> None:
        log.info("Listening for bot commands (long polling)")
        backoff = 5
        while not self.stop_event.is_set():
            try:
                self.poll_once()
                backoff = 5
            except Exception as exc:   # network trouble, Telegram down, ...
                conflict = "409" in str(exc)
                log.warning("Getting bot commands failed: %s%s", exc,
                            " (another copy is polling, or a webhook is set)" if conflict else "")
                self.stop_event.wait(60 if conflict else backoff)
                backoff = min(backoff * 2, 60)
        log.info("Stopped listening for bot commands")

    def _offset(self) -> int | None:
        saved = self.store.get_state(OFFSET_KEY)
        if saved is not None:
            return int(saved) or None
        # First start: skip whatever people sent before the bot listened (old "hi"
        # messages), instead of answering it all at once.
        backlog = self.client.get_updates(offset=-1, timeout=0)
        offset = backlog[-1]["update_id"] + 1 if backlog else 0
        self.store.set_state(OFFSET_KEY, str(offset))
        if backlog:
            log.info("Skipped messages sent to the bot before it listened for commands")
        return offset or None

    def poll_once(self) -> int:
        """One getUpdates call; handle what arrived. Returns the number of updates."""
        updates = self.client.get_updates(offset=self._offset(), timeout=self.poll_timeout)
        for update in updates:
            if self.stop_event.is_set():
                break
            try:
                self.handle_update(update)
            except Exception:
                log.exception("Could not handle update %s", update.get("update_id"))
            # Remember progress after every update, so a restart never answers twice.
            self.store.set_state(OFFSET_KEY, str(update["update_id"] + 1))
        return len(updates)

    def handle_update(self, update: dict) -> None:
        msg = update.get("message") or {}
        chat = msg.get("chat") or {}
        if chat.get("type") != "private" or "id" not in chat:
            return                                   # groups and channels: ignored for now
        chat_id = int(chat["id"])
        text = msg.get("text") or ""
        if len(text) > MAX_TEXT_LENGTH:
            log.info("Chat %s: (ignored: message over %d characters)", chat_id, MAX_TEXT_LENGTH)
            return
        if not self._within_rate_limit(chat_id):
            return
        command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text.startswith("/") else "(text)"
        if not self.access.can_use(chat_id):
            if command[1:] in OPEN_COMMANDS:
                log.info("Chat %s (not allowed): %s", chat_id, command)
                self._reply(chat_id, getattr(self.handler, f"cmd_{command[1:]}")(chat_id, ""))
                return
            log.info("Chat %s is not allowed (%s); sent the 'not open yet' reply", chat_id,
                     "private mode" if self.access.mode == "private" else "denied")
            self._reply(chat_id, NOT_OPEN)
            if command == "/start":
                self._access_request(chat_id)
            return
        reply = self.handler.handle(chat_id, text)
        known = command == "(text)" or self.handler.is_known(chat_id, command[1:])
        log.info("Chat %s: %s", chat_id, command if known else "(unknown command)")
        self._reply(chat_id, reply)

    def _within_rate_limit(self, chat_id: int) -> bool:
        """At most RATE_LIMIT commands per chat per RATE_WINDOW seconds (the owner is exempt).

        The first command over the limit gets one polite reply; the rest are dropped silently.
        """
        if chat_id == self.access.owner:
            return True
        now = self._clock()
        if len(self._recent) > 1000:           # forget chats that went quiet
            self._recent = {c: q for c, q in self._recent.items() if q and now - q[-1] < RATE_WINDOW}
            self._told_slow &= set(self._recent)
        recent = self._recent.setdefault(chat_id, deque())
        while recent and now - recent[0] >= RATE_WINDOW:
            recent.popleft()
        if len(recent) >= RATE_LIMIT:
            if chat_id not in self._told_slow:
                self._told_slow.add(chat_id)
                log.info("Chat %s: over %d commands a minute; told to slow down", chat_id, RATE_LIMIT)
                self._reply(chat_id, TOO_FAST)
            else:
                log.debug("Chat %s: over the rate limit; ignored", chat_id)
            return False
        recent.append(now)
        self._told_slow.discard(chat_id)
        return True

    def _reply(self, chat_id: int, text: str) -> None:
        result = self.client.send(chat_id, text)
        if not result.ok:
            log.warning("Reply to chat %s failed: %s", chat_id, result.error)

    def _access_request(self, chat_id: int) -> None:
        """Tell the owner someone wants in: once per chat per 24 hours."""
        now = self._clock()
        self._requested = {c: t for c, t in self._requested.items() if now - t < ACCESS_REQUEST_EVERY}
        if chat_id in self._requested:
            log.info("Chat %s asked again; the owner was already told in the last 24 h", chat_id)
            return
        result = self.client.send(self.access.owner, access_request_text(chat_id))
        if result.ok:
            self._requested[chat_id] = now
            log.info("Access request from chat %s sent to the owner", chat_id)
        else:
            log.warning("Access request from chat %s could not be sent to the owner: %s", chat_id, result.error)
