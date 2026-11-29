"""Who gets which notice: per-user filters, CEN parsing, and the access mode."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field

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
    """What one user asked for. Empty and all=False means they get nothing yet."""
    all: bool = False
    cens: list[str] = field(default_factory=list)
    regions: list[str] = field(default_factory=list)      # source names from sources.yaml
    categories: list[str] = field(default_factory=list)   # keys of CATEGORY_KEYS

    @property
    def active(self) -> bool:
        return self.all or bool(self.cens or self.regions or self.categories)

    def matches(self, title: str, source: str, category: str | None) -> bool:
        """A notice matches if it passes EVERY filter the user set (/all: no filter)."""
        if self.all:
            return True
        if not self.active:
            return False
        if self.cens and not (cens_in_title(title) & set(self.cens)):
            return False
        if self.regions and source not in self.regions:
            return False
        if self.categories and category_key(category) not in self.categories:
            return False
        return True

    def to_json(self) -> str:
        return json.dumps({"all": self.all, "cens": self.cens, "regions": self.regions,
                           "categories": self.categories}, separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str | None) -> "Filters":
        d = json.loads(text or "{}")
        return cls(all=bool(d.get("all")), cens=list(d.get("cens") or []),
                   regions=list(d.get("regions") or []), categories=list(d.get("categories") or []))


class AccessError(ValueError):
    pass


@dataclass(frozen=True)
class Access:
    """Who may use the bot. The owner always can, gets every notice, and alone gets health messages."""
    owner: int
    mode: str = "private"                  # private | public
    allowed: frozenset[int] = frozenset()  # extra chats allowed in private mode

    def can_use(self, chat_id: int) -> bool:
        return chat_id == self.owner or self.mode == "public" or chat_id in self.allowed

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
