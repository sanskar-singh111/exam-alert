"""Exam boards (RRB, UPSC) and the exams people can /follow by name.

A board is set per source in sources.yaml (`board: upsc`). Each person picks the
boards they want with /exam. RRB notices are followed by CEN number; boards
without CEN numbers are followed by exam name (/follow cds, /follow cse 2027).

"defence" is not a board of its own: it is the defence officer exams of other
boards (for now UPSC's CDS and NDA & NA), so /exam defence gives those without
the rest of UPSC.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

DEFAULT_BOARD = "rrb"


@dataclass(frozen=True)
class Board:
    key: str
    label: str
    about: str               # one line for /exam
    has_regions: bool = False  # /region applies (RRB's 21 regional pages)
    uses_cens: bool = False    # /follow by CEN number applies


BOARDS: dict[str, Board] = {
    "rrb": Board("rrb", "RRB", "Railway Recruitment Boards (NTPC, Group D, ALP, JE, RPF, ...)",
                 has_regions=True, uses_cens=True),
    "upsc": Board("upsc", "UPSC", "Union Public Service Commission (CSE, CDS, NDA, CAPF, ESE, ...)"),
}

# Groups people can pick with /exam like a board. Members are (board, exam key).
DEFENCE = "defence"
GROUPS: dict[str, tuple[str, str, frozenset[tuple[str, str]]]] = {
    DEFENCE: ("Defence", "Defence officer exams: CDS and NDA & NA (from UPSC)",
              frozenset({("upsc", "cds"), ("upsc", "nda")})),
}

_BOARD_ALIASES = {
    "rrb": "rrb", "rrbs": "rrb", "railway": "rrb", "railways": "rrb", "rpf": "rrb",
    "upsc": "upsc",
    "defence": DEFENCE, "defense": DEFENCE,
}


def board_label(key: str) -> str:
    if key in BOARDS:
        return BOARDS[key].label
    if key in GROUPS:
        return GROUPS[key][0]
    return key.upper()


def parse_board(word: str) -> str | None:
    """A board or group typed by a user ('UPSC', 'railways', 'defense'), or None."""
    return _BOARD_ALIASES.get(re.sub(r"[\s_.-]", "", (word or "").lower()))


def has_regions(board: str) -> bool:
    b = BOARDS.get(board)
    return bool(b and b.has_regions)


# --- exams followed by name --------------------------------------------------

@dataclass(frozen=True)
class Exam:
    key: str                  # 'cds'
    board: str                # 'upsc'
    label: str                # 'CDS'
    title_pattern: str        # regex on the lower-cased notice title
    aliases: tuple[str, ...]  # what people may type (lower case)


EXAMS: tuple[Exam, ...] = (
    Exam("cse", "upsc", "CSE (Civil Services)", r"civil services",
         ("cse", "ias", "civil services", "civil service", "upsc cse")),
    Exam("cds", "upsc", "CDS", r"combined defen[cs]e services",
         ("cds", "combined defence services", "combined defense services")),
    Exam("nda", "upsc", "NDA & NA", r"national defen[cs]e academy",
         ("nda", "nda na", "nda & na", "nda and na", "nda&na", "national defence academy")),
    Exam("capf", "upsc", "CAPF (ACs)", r"central armed police forces|\bcapf\b",
         ("capf", "capf ac", "capf acs", "central armed police forces")),
    Exam("ifos", "upsc", "IFoS (Indian Forest Service)", r"indian forest service",
         ("ifos", "indian forest service")),
    Exam("ese", "upsc", "ESE (Engineering Services)", r"engineering services",
         ("ese", "engineering services")),
    Exam("cms", "upsc", "CMS (Combined Medical Services)", r"combined medical services",
         ("cms", "combined medical services")),
    Exam("iesiss", "upsc", "IES/ISS", r"indian economic service|indian statistical service",
         ("ies/iss", "ies iss", "iesiss", "indian economic service", "indian statistical service")),
    Exam("geo", "upsc", "Geo-Scientist", r"geo-?scientist",
         ("geo", "geo-scientist", "geoscientist", "combined geo-scientist")),
)
EXAMS_BY_KEY = {e.key: e for e in EXAMS}
_YEAR = re.compile(r"\b(20\d\d)\b")
# Longest aliases first, so 'nda & na' wins over 'nda'. An optional year may follow.
_ALIASES = sorted(((a, e) for e in EXAMS for a in e.aliases), key=lambda p: -len(p[0]))
_EXAM_ARG = re.compile(
    r"(?<![\w&/])(" + "|".join(re.escape(a) for a, _ in _ALIASES) + r")(?![\w&/])"
    r"(?:\s*(?:[-,]\s*)?(?:\(?\s*(?:i{1,2}|[12])\s*\)?\s*[,-]?\s*)?(20\d\d))?", re.IGNORECASE)
_ALIAS_EXAM = {a: e for a, e in _ALIASES}


def exam_key(board: str, key: str, year: int | None = None) -> str:
    """How a followed exam is stored: 'upsc:cds' or 'upsc:cds:2027'."""
    return f"{board}:{key}" + (f":{year}" if year else "")


def exam_label(stored: str) -> str:
    """'upsc:cds:2027' -> 'CDS 2027'."""
    parts = stored.split(":")
    exam = EXAMS_BY_KEY.get(parts[1]) if len(parts) > 1 else None
    label = exam.label if exam else stored
    return f"{label} {parts[2]}" if len(parts) > 2 else label


def exam_board(stored: str) -> str:
    return stored.split(":", 1)[0]


def exams_in_title(title: str, board: str) -> set[str]:
    """Every stored follow key a notice title matches: {'upsc:cds', 'upsc:cds:2027'}."""
    text = (title or "").lower()
    found: set[str] = set()
    for e in EXAMS:
        if e.board != board:
            continue
        m = re.search(e.title_pattern, text)
        if not m:
            continue
        found.add(exam_key(board, e.key))
        # The year that belongs to the exam: right after its name ('... Examination (I), 2027'),
        # else the first year anywhere in the title.
        near = _YEAR.search(text, m.end(), m.end() + 45) or _YEAR.search(text)
        if near:
            found.add(exam_key(board, e.key, int(near.group(1))))
    return found


def is_in_group(group: str, title: str, board: str) -> bool:
    members = GROUPS[group][2]
    return any((board, k.split(":")[1]) in members for k in exams_in_title(title, board))


def parse_exams(text: str, boards: set[str] | None = None) -> tuple[list[str], str]:
    """Exams named in `text` (stored keys, in order) and whatever was left that isn't one.

    'cds 2027, nda' -> (['upsc:cds:2027', 'upsc:nda'], ''). A leading 'upsc' is allowed.
    Only exams of `boards` are accepted (all boards when None).
    """
    clean = re.sub(r"\s+", " ", text or "").strip()
    clean = re.sub(r"(?<![\w])upsc(?![\w])", " ", clean, flags=re.IGNORECASE)
    found: list[str] = []
    for m in _EXAM_ARG.finditer(clean):
        exam = _ALIAS_EXAM[m.group(1).lower()]
        if boards is not None and exam.board not in boards:
            continue
        key = exam_key(exam.board, exam.key, int(m.group(2)) if m.group(2) else None)
        if key not in found:
            found.append(key)
    leftover = clean
    for m in sorted(_EXAM_ARG.finditer(clean), key=lambda m: -m.start()):
        if boards is None or _ALIAS_EXAM[m.group(1).lower()].board in boards:
            leftover = leftover[:m.start()] + " " + leftover[m.end():]
    leftover = re.sub(r"(?<![\w])(and|exam|examination)(?![\w])", " ", leftover, flags=re.IGNORECASE)
    return found, leftover.strip(" ,;&\n\t")


# --- stage (category) of a notice on boards without tabs ----------------------

# Same heads as RRB's tabs, so /category pre|exam|post works the same on every board.
UPSC_CATEGORIES = {
    "pre": "Pre-exam (notifications, advertisements)",
    "exam": "Exam (admit cards, timetables, interviews)",
    "post": "Post-exam (answer keys, results, marks)",
}
# Checked in this order; the first match wins.
_UPSC_STAGE_WORDS = (
    ("post", ("answer key", "result", "marks", "reserve list", "merit", "cut-off", "cut off", "cutoff",
              "recommended")),
    ("exam", ("admit card", "summon", "interview", "time table", "timetable", "personality test",
              "schedule", "rectt test", "recruitment test")),
    ("pre", ("examination notification", "notification", "advertisement", "addendum", "corrigendum",
             "vacancy", "vacancies")),
)


def upsc_category(title: str) -> str | None:
    """Stage of a UPSC notice, or None if the title doesn't say.

    The words before the colon decide ('Rectt Test : 100 Posts of Examiner of Trade Marks'
    is a test, not marks). Only if they say nothing is the rest of the title read.
    """
    whole = re.sub(r"\s+", " ", title or "")
    for text in (notice_kind(title), whole):
        text = text.lower().replace("trade marks", "")
        for stage, words in _UPSC_STAGE_WORDS:
            if any(w in text for w in words):
                return UPSC_CATEGORIES[stage]
    return None


# --- what kind of notice it is, in plain words, for the first line of an alert ---
# Only for display. Who gets a notice with /category (pre, exam, post) is decided
# by the RRB tab or upsc_category above, never by these words.

STAGE_UNKNOWN = "Notice"
# Checked in this order on the kind of notice (see notice_kind); the first match wins.
_STAGE_LABELS = (
    ("Answer key", ("answer key", "objection")),
    ("Selection list", ("selection list",)),
    ("Merit list", ("merit list",)),
    ("Reserve list", ("reserve list",)),
    ("Cut-off", ("cut-off", "cut off", "cutoff")),
    ("Result", ("result",)),
    ("Marks", ("marks", "score card", "scorecard")),
    ("Admit card", ("admit card", "call letter", "summon")),
    ("Exam city", ("city intimation", "exam city")),
    ("Mock test", ("mock test",)),
    ("Document verification", ("document verification",)),
    ("Medical exam", ("medical exam",)),
    ("Interview schedule", ("interview",)),
    ("Exam schedule", ("schedule", "time table", "timetable", "date sheet")),
    ("Application", ("application",)),
    ("Special notice", ("special notice",)),
    ("Indicative notice", ("indicative notice",)),
    ("Notification", ("notification", "advertisement")),
    ("Addendum", ("addendum",)),
    ("Corrigendum", ("corrigendum",)),
    ("Recruitment test", ("rectt test", "recruitment test")),
)
_CEN_PREFIX = re.compile(r"^\s*\((?:rpf\s*)?\d{1,2}\s*/\s*\d{4}\)\s*", re.IGNORECASE)
_DATE_SUFFIX = re.compile(r"\s*\(\d{1,2}-\d{1,2}-\d{4}\)\s*$")


def notice_kind(title: str) -> str:
    """The part of a title that says what kind of notice it is.

    RRB: '(06/2024) Selection List (19-12-2026)' -> 'Selection List'.
    UPSC: 'Final Result: Engineering Services ...' -> 'Final Result' (the words before the colon,
    so 'Addendum: ... Trade Marks ...' is not read as marks).
    """
    text = _DATE_SUFFIX.sub("", _CEN_PREFIX.sub("", title or ""))
    if ":" in text:
        text = text.split(":", 1)[0]
    return re.sub(r"\s+", " ", text).strip()


def stage_label(title: str) -> str:
    """What the notice is, e.g. 'Result', 'Document verification', 'Exam city'; 'Notice' if unknown."""
    kind = notice_kind(title).lower()
    for label, words in _STAGE_LABELS:
        if any(w in kind for w in words):
            return label
    return STAGE_UNKNOWN
