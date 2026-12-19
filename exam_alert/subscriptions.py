"""Who gets which notice: per-user filters, CEN parsing, and the access mode."""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass, field

from .boards import DEFAULT_BOARD, GROUPS, exam_board, exams_in_title, has_regions, is_in_group

MAX_FOLLOWS = 20

# Category keys users pick with /category, and the start of the category name in
# sources.yaml they stand for ("Post-exam (answer keys, results)" -> "post").
CATEGORY_KEYS = {"pre": "pre-exam", "exam": "exam", "post": "post-exam"}
CATEGORY_LABELS = {"pre": "Pre-exam", "exam": "Exam", "post": "Post-exam"}
_CATEGORY_ALIASES = {
    "pre": "pre", "preexam": "pre", "pre-exam": "pre", "notification": "pre", "notifications": "pre",
    "application": "pre", "applications": "pre",
    "exam": "exam", "admit": "exam", "admitcard": "exam", "admit-card": "exam",
    "post": "post", "postexam": "post", "post-exam": "post", "result": "post", "results": "post",
    "answerkey": "post", "answer-key": "post",
}

# A CEN in a title: "(06/2024) ..." or "(RPF 01/2024) ...". RPF notices number
# their CENs separately, so "RPF 01/2024" is a different exam from "01/2024".
_CEN_IN_TITLE = re.compile(r"(?<![\d/])(RPF\s*)?(\d{1,2})\s*/\s*(20\d\d)(?![\d/])", re.IGNORECASE)
_CEN_ARG = re.compile(r"^(?:CEN\s*(?:NO\.?)?\s*)?(RPF\s*)?(\d{1,2})\s*[/\-.]\s*(20\d\d)$", re.IGNORECASE)


def _cen(prefix: str | None, number: str, year: str) -> str:
    return f"{'RPF ' if prefix else ''}{int(number):02d}/{year}"


def cens_in_title(title: str) -> set[str]:
    """Every CEN mentioned in a notice title, normalised like '06/2024' or 'RPF 01/2024'."""
    return {_cen(m.group(1), m.group(2), m.group(3)) for m in _CEN_IN_TITLE.finditer(title or "")}


def parse_cen(text: str) -> str | None:
    """A CEN typed by a user ('06/2024', '6/2024', 'CEN 06/2024', 'RPF 01/2024'), or None."""
    m = _CEN_ARG.match(re.sub(r"\s+", " ", (text or "").strip()))
    if not m or int(m.group(2)) == 0:
        return None
    return _cen(m.group(1), m.group(2), m.group(3))


def parse_category(text: str) -> str | None:
    return _CATEGORY_ALIASES.get(re.sub(r"[\s_]", "", (text or "").lower()))


def category_key(category: str | None) -> str | None:
    """'Post-exam (answer keys, results)' -> 'post'."""
    if not category:
        return None
    head = category.split("(")[0].strip().lower()
    for key, prefix in CATEGORY_KEYS.items():
        if head == prefix:
            return key
    return None


@dataclass
class Filters:
    """What one user asked for. Nothing set and all=False means they get nothing yet.

    `boards` is the exam boards they want (RRB, UPSC, the defence group); everyone
    who used the bot before boards existed has exactly ["rrb"]. The other filters
    narrow those boards down. Follows narrow only their own board: CENs are RRB
    exams, named exams belong to their board, and a followed exam reaches them
    even from a board they didn't pick. Regions only exist on RRB.
    """
    all: bool = False
    cens: list[str] = field(default_factory=list)         # RRB CENs, e.g. '06/2024'
    regions: list[str] = field(default_factory=list)      # source names of RRB regions
    categories: list[str] = field(default_factory=list)   # keys of CATEGORY_KEYS
    boards: list[str] = field(default_factory=lambda: [DEFAULT_BOARD])
    exams: list[str] = field(default_factory=list)        # named exams, e.g. 'upsc:cds:2027'

    @property
    def active(self) -> bool:
        return self.all or bool(self.cens or self.exams or self.regions or self.categories)

    @property
    def follows(self) -> int:
        return len(self.cens) + len(self.exams)

    def covers(self, board: str, title: str) -> bool:
        """True if the notice is on one of the boards (or groups) this user picked."""
        if board in self.boards:
            return True
        return any(g in self.boards and is_in_group(g, title, board) for g in GROUPS)

    def matches(self, title: str, source: str, category: str | None, board: str = DEFAULT_BOARD) -> bool:
        """A notice matches if it is on their boards (or a followed exam) and passes every filter
        they set for its board (/all: no filter)."""
        cen_hit = bool(self.cens) and board == DEFAULT_BOARD and bool(cens_in_title(title) & set(self.cens))
        exam_hit = bool(self.exams) and bool(exams_in_title(title, board) & set(self.exams))
        followed = cen_hit or exam_hit
        if not (followed or self.covers(board, title)):
            return False
        if self.all:
            return True
        if not self.active:
            return False
        # Follows narrow down their own board only (CENs exist only on RRB).
        board_follows = (bool(self.cens) and board == DEFAULT_BOARD) or \
            any(exam_board(e) == board for e in self.exams)
        if board_follows and not followed:
            return False
        if self.regions and has_regions(board) and source not in self.regions:
            return False
        if self.categories:
            key = category_key(category)
            if key is None:
                # RRB notices always have a stage (the tab they're under). On other boards a
                # notice whose stage can't be told is sent rather than silently missed.
                if board == DEFAULT_BOARD:
                    return False
            elif key not in self.categories:
                return False
        return True

    def to_json(self) -> str:
        return json.dumps({"all": self.all, "cens": self.cens, "regions": self.regions,
                           "categories": self.categories, "boards": self.boards, "exams": self.exams},
                          separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str | None) -> "Filters":
        d = json.loads(text or "{}")
        # Filters saved before boards existed were RRB-only, and stay so.
        boards = list(d["boards"]) if isinstance(d.get("boards"), list) else [DEFAULT_BOARD]
        return cls(all=bool(d.get("all")), cens=list(d.get("cens") or []),
                   regions=list(d.get("regions") or []), categories=list(d.get("categories") or []),
                   boards=boards, exams=list(d.get("exams") or []))


class AccessError(ValueError):
    pass


@dataclass(frozen=True, eq=False)
class Access:
    """Who may use the bot. The owner always can, gets every notice, and alone gets health messages.

    Two lists say who else may: ALLOWED_CHAT_IDS in .env (`allowed`, fixed until a
    restart) and the owner's /allow and /deny (`granted` / `revoked`, kept in the
    database and changed while running). One Access object is shared by the command
    thread and the alert thread, so a change takes effect at once for both.
    """
    owner: int
    mode: str = "private"                  # private | public
    allowed: frozenset[int] = frozenset()  # ALLOWED_CHAT_IDS: extra chats allowed in private mode
    granted: set[int] = field(default_factory=set)   # /allow
    revoked: set[int] = field(default_factory=set)   # /deny of a chat .env or public mode would let in
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def can_use(self, chat_id: int) -> bool:
        if chat_id == self.owner:
            return True
        with self._lock:
            if chat_id in self.revoked:
                return False
            return self.mode == "public" or chat_id in self.allowed or chat_id in self.granted

    def needs_revoke_entry(self, chat_id: int) -> bool:
        """True if only an explicit 'denied' entry can keep this chat out (.env or public mode lets it in)."""
        return self.mode == "public" or chat_id in self.allowed

    def load(self, entries: dict[int, bool]) -> None:
        """Entries from the database: chat ID -> True (/allow) or False (/deny)."""
        with self._lock:
            self.granted.clear()
            self.revoked.clear()
            for chat, ok in entries.items():
                (self.granted if ok else self.revoked).add(chat)

    def grant(self, chat_id: int) -> None:
        with self._lock:
            self.revoked.discard(chat_id)
            self.granted.add(chat_id)

    def revoke(self, chat_id: int) -> None:
        with self._lock:
            self.granted.discard(chat_id)
            if self.needs_revoke_entry(chat_id):
                self.revoked.add(chat_id)

    def is_named(self, chat_id: int) -> bool:
        """True if this chat is allowed by name (.env or /allow) and not denied."""
        with self._lock:
            return chat_id not in self.revoked and (chat_id in self.allowed or chat_id in self.granted)

    def allowed_chats(self) -> set[int]:
        """Chats allowed by name (.env or /allow), minus /deny; never the owner."""
        with self._lock:
            return (set(self.allowed) | self.granted) - self.revoked - {self.owner}

    @classmethod
    def from_env(cls, owner: int, environ=os.environ) -> "Access":
        mode = (environ.get("ACCESS_MODE") or "private").strip().lower()
        if mode not in ("private", "public"):
            raise AccessError(f"ACCESS_MODE must be 'private' or 'public', not {mode!r}")
        allowed = set()
        for part in re.split(r"[,\s]+", environ.get("ALLOWED_CHAT_IDS") or ""):
            if not part:
                continue
            try:
                allowed.add(int(part))
            except ValueError:
                raise AccessError(f"ALLOWED_CHAT_IDS: {part!r} is not a chat ID") from None
        return cls(owner=owner, mode=mode, allowed=frozenset(allowed))


def max_users_from_env(default: int, environ=os.environ) -> int:
    """MAX_USERS from .env: how many people (not counting the owner) may use the bot."""
    text = (environ.get("MAX_USERS") or "").strip()
    if not text:
        return default
    try:
        value = int(text)
    except ValueError:
        raise AccessError(f"MAX_USERS must be a whole number, not {text!r}") from None
    if value < 1:
        raise AccessError("MAX_USERS must be at least 1")
    return value
