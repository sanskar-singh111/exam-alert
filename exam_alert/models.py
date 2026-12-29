"""The Notice record and the normalisation rules used for de-duplication."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

_WHITESPACE = re.compile(r"\s+")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def normalize_title(title: str) -> str:
    """Make a title stable across cosmetic re-renders.

    - NFKC folds look-alike Unicode forms (works for Hindi/Devanagari too).
    - Zero-width characters and non-breaking spaces are dropped/collapsed.
    - Whitespace is collapsed and the text is case-folded.
    """
    text = unicodedata.normalize("NFKC", title or "")
    text = text.replace("​", "").replace("﻿", "")
    text = _WHITESPACE.sub(" ", text).strip()
    return text.casefold()


def normalize_url(url: str) -> str:
    """Make a URL stable across cosmetic re-renders.

    Lower-cases scheme and host, drops the #fragment and default ports,
    sorts query parameters and percent-encodes consistently, so
    ``?b=2&a=1 `` and ``?a=1&b=2`` (or a space vs ``%20``) hash the same.
    """
    parts = urlsplit((url or "").strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        host = f"{host}:{port}"
    path = quote(unquote(parts.path), safe="/:@!$&'()*+,;=-._~") or "/"
    query_pairs = sorted(parse_qsl(parts.query, keep_blank_values=True))
    query = urlencode(query_pairs, quote_via=quote, safe="/:@!$'()*+,;-._~")
    return urlunsplit((scheme, host, path, query, ""))


_TITLE_DATE = re.compile(r"\((\d{1,2})-(\d{1,2})-(\d{4})\)\s*$")


def title_date(title: str) -> date | None:
    """The date RRB puts at the end of a title, e.g. '... (16-11-2026)' -> 16 Nov 2026."""
    m = _TITLE_DATE.search(title or "")
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def group_key(title: str, board: str = "rrb") -> str:
    """Notices with the same normalised title on the same board are one alert (e.g. a
    national notice listed on all 21 RRB regional pages, each with its own link).

    RRB keys are the bare title, as they were before other boards existed, so
    stored RRB history keeps matching. Other boards' keys start with the board,
    so a UPSC title never merges with an RRB one.
    """
    title_key = normalize_title(title)
    return title_key if board == "rrb" else f"{board}|{title_key}"


def notice_hash(title: str, url: str) -> str:
    """SHA-256 of normalised title + normalised URL. This is the dedup key."""
    key = normalize_title(title) + "\n" + normalize_url(url)
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Notice:
    title: str
    url: str
    source: str
    seen_at: datetime = field(default_factory=utc_now)
    category: str | None = None   # e.g. which tab of the page it was listed under
    board: str = "rrb"            # exam board of its source (sources.yaml `board:`)
    silent: bool = False          # recorded, but never alerted (not an exam notice, or an old one)
    match: str = ""               # the text to group by, when two pages show the same notice under
                                  # slightly different titles (default: the title)

    @property
    def hash(self) -> str:
        return notice_hash(self.title, self.url)

    @property
    def group_key(self) -> str:
        if self.match:      # words only: "CRP- PO" is "CRP-PO", but "Scale I & II" is not "Scale III"
            return group_key(re.sub(r"[\W_]+", " ", normalize_title(self.match)), self.board)
        return group_key(self.title, self.board)
