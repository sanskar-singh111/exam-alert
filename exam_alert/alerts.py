"""Turn pending notices into Telegram messages and deliver them safely.

Delivery rules:
- One notice per message. Notices with the same normalised title on the same
  board are ONE alert listing every region they appeared on. Per-region rows
  stay in the DB. The link is an "Open notice" button under the message.
- A new notice is sent as soon as it is first seen on any region; nothing
  waits for the other regions.
- When the same notice then shows up on more regions, the message already
  sent is EDITED to update its region list: at most one edit per message
  every EDIT_MIN_GAP, and no edits once EDIT_WINDOW has passed since it was
  sent. A failed edit is logged and skipped; it never causes a second alert.
- A region that shows the notice for the first time AFTER that window gets a
  short separate alert of its own (later regions are then edited into that
  one). A region already recorded for the notice never alerts again.
- A line that reuses the link of an older line with an earlier date says
  "Update: previous entry <date>".
- A row is marked "sent" only after Telegram confirms the message that
  contained it. Failed sends stay pending and are retried next time.
- Each alert message records the LAYOUT it was sent in. Only messages in the
  current layout are edited, so a change of layout never rewrites old alerts.
- All of this is per chat: each user gets the notices matching their filters
  (the owner gets everything), with their own messages, edits and late-region
  alerts. Health messages and check-ins go to the owner only. A chat that
  blocked the bot (403) is not sent anything more.
"""

from __future__ import annotations

import html
import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .boards import BOARDS, DEFAULT_BOARD, board_label, has_regions, stage_label, title_note
from .config import SourceConfig
from .models import title_date, utc_now
from .storage import AlertMessage, NoticeStore, OutboxItem, StoredNotice, User
from .subscriptions import Access
from .telegram import MESSAGE_LIMIT, Button, Notifier, utf16_len

log = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
MAX_TITLE_CHARS = 400
MAX_REGION_NAMES = 3
STALE_HEARTBEAT = timedelta(hours=12)
EDIT_MIN_GAP = timedelta(minutes=2)    # at most one edit per message in this time
EDIT_WINDOW = timedelta(hours=3)       # no edits after this long since the message was sent
# The layout of alert messages. Raise it whenever their text changes: messages sent in
# an older layout are then left exactly as they are (never edited into the new one).
#   1  several notices per message, "Appeared on:" lines (until Dec 2026)
#   2  one notice per message: "RRB  |  Result", the title, Regions/Found, an "Open notice" button
LAYOUT = 2
BUTTON_TEXT = "Open notice"
HEADER_SEP = "  |  "
MAX_ERROR_CHARS = 300                  # of a source's last error in a health warning


# --- the sources, by board -------------------------------------------------

@dataclass
class Catalog:
    """What alerts need to know about the configured sources."""
    labels: dict[str, str]          # source name -> short label ("Mumbai", "UPSC")
    order: list[str]                # source names in config order
    boards: dict[str, str]          # source name -> board
    region_totals: dict[str, int]   # board -> number of its sources ("All 21 regions")

    @classmethod
    def from_sources(cls, sources: list[SourceConfig]) -> "Catalog":
        totals: dict[str, int] = {}
        for s in sources:
            totals[s.board] = totals.get(s.board, 0) + 1
        return cls(labels={s.name: s.label or s.name for s in sources}, order=[s.name for s in sources],
                   boards={s.name: s.board for s in sources}, region_totals=totals)

    def board_of(self, source: str) -> str:
        """A source no longer in sources.yaml: RRB if it was an RRB region, else no board."""
        if source in self.boards:
            return self.boards[source]
        return DEFAULT_BOARD if source.startswith("RRB ") else ""


# --- grouping -------------------------------------------------------------

@dataclass
class NoticeGroup:
    key: str
    title: str
    category: str | None
    url: str                 # link from the first region it was seen on
    first_seen: datetime
    sources: list[str]       # source names, in config order
    row_ids: list[int] = field(default_factory=list)
    first_source: str = ""   # region of the row whose link is shown
    first_id: int = 0
    first_alerted: datetime | None = None   # set = new region for a notice alerted earlier
    previous_entry: date | None = None      # set = re-dated line reusing an older line's link


def group_notices(rows: list[StoredNotice], source_order: list[str]) -> list[NoticeGroup]:
    """One group per normalised title, oldest first."""
    rank = {name: i for i, name in enumerate(source_order)}
    groups: dict[str, NoticeGroup] = {}
    for r in sorted(rows, key=lambda r: (r.seen_at, rank.get(r.source, 1_000), r.id)):
        g = groups.get(r.group_key)
        if g is None:
            g = groups[r.group_key] = NoticeGroup(
                key=r.group_key, title=r.title, category=r.category, url=r.url,
                first_seen=r.seen_at, sources=[], first_source=r.source, first_id=r.id)
        if r.source not in g.sources:
            g.sources.append(r.source)
        if g.category is None and r.category:
            g.category = r.category
        g.row_ids.append(r.id)
    for g in groups.values():
        g.sources.sort(key=lambda s: rank.get(s, 1_000))
    return list(groups.values())


def annotate_groups(store: NoticeStore, chat_id: int, groups: list[NoticeGroup], before: datetime) -> None:
    """Fill in `first_alerted` (from this chat's earlier alerts) and `previous_entry`."""
    if not groups:
        return
    earliest: dict[str, datetime] = {}
    for r in store.delivered_rows(chat_id, (g.key for g in groups)):
        if r.status == "sent" and r.alerted_at and r.alerted_at < before:
            if r.group_key not in earliest or r.alerted_at < earliest[r.group_key]:
                earliest[r.group_key] = r.alerted_at
    for g in groups:
        g.first_alerted = earliest.get(g.key)
        g.previous_entry = previous_entry_date(store, g)


def previous_entry_date(store: NoticeStore, g: NoticeGroup) -> date | None:
    """Most recent date of another line with the same link on the same page, if older than this one."""
    own = title_date(g.title)
    older = [d for t in store.other_titles_with_url(g.first_source, g.url, g.first_id)
             if (d := title_date(t)) is not None and (own is None or d < own)]
    return max(older, default=None)


def cycle_complete(since: datetime, last_checked: dict[str, datetime | None],
                   now: datetime, max_wait: timedelta) -> bool:
    """True once every source was checked at/after `since`, or max_wait passed."""
    if now - since >= max_wait:
        return True
    return all(t is not None and t >= since for t in last_checked.values())


# --- formatting -----------------------------------------------------------

def fmt_ist(dt: datetime) -> str:
    """e.g. '5 Nov 2026, 9:15 AM IST'"""
    t = dt.astimezone(IST)
    return f"{t.day} {t:%b %Y}, {int(t.strftime('%I'))}:{t:%M %p} IST"


def fmt_when(dt: datetime) -> str:
    """Short IST time for people reading on a phone, e.g. '19 Dec, 5:24 PM'."""
    t = dt.astimezone(IST)
    return f"{t.day} {t:%b}, {int(t.strftime('%I'))}:{t:%M %p}"


def fmt_day(d: date, today: date | None = None) -> str:
    """'15 Nov', with the year only when it isn't the current one ('15 Nov 2025')."""
    today = today or datetime.now(IST).date()
    return f"{d.day} {d:%b}" + (f" {d:%Y}" if d.year != today.year else "")


def ordered_regions(g: NoticeGroup, catalog: Catalog, own: list[str] = ()) -> list[str]:
    """Region labels in reading order: the chat's own /region regions first, then the region
    the notice was found on (the page the button opens), then the rest alphabetically."""
    own_first = [s for s in own if s in g.sources]
    found = [g.first_source] if g.first_source in g.sources and g.first_source not in own_first else []
    rest = sorted((s for s in g.sources if s not in own_first and s not in found),
                  key=lambda s: catalog.labels.get(s, s).lower())
    return [catalog.labels.get(s, s) for s in own_first + found + rest]


def format_regions(labels: list[str], total_sources: int) -> str:
    if total_sources > 1 and len(labels) == total_sources:
        return f"All {total_sources} regions"
    shown = ", ".join(labels[:MAX_REGION_NAMES])
    extra = len(labels) - MAX_REGION_NAMES
    return f"{shown} +{extra} more" if extra > 0 else shown


def alert_header(g: NoticeGroup, catalog: Catalog) -> str:
    """First line: board and stage, e.g. '<b>RRB  |  Result</b>'."""
    board = catalog.board_of(g.first_source)
    name = board_label(board) if board else catalog.labels.get(g.first_source, g.first_source)
    return f"<b>{html.escape(name)}{HEADER_SEP}{stage_label(g.title, board or DEFAULT_BOARD)}</b>"


def format_alert(g: NoticeGroup, catalog: Catalog, own_regions: list[str] = ()) -> str:
    """One notice, laid out to be read at a glance on a phone:

        <b>RRB  |  Result</b>

        (06/2024) Selection List (19-12-2026)

        Regions: Mumbai, Patna, Ajmer +18 more
        Found: 19 Dec, 5:24 PM
        Update: previous entry 15 Nov
        Late region: first alerted 18 Dec, 9:40 AM

    The link is not in the text: it is the "Open notice" button (alert_button).
    `own_regions`: the reader's /region regions (source names), listed first.
    """
    title = g.title if len(g.title) <= MAX_TITLE_CHARS else g.title[:MAX_TITLE_CHARS - 1] + "…"
    facts = []
    board = catalog.board_of(g.first_source)
    if has_regions(board) or board not in BOARDS:
        labels = ordered_regions(g, catalog, own_regions)
        regions = format_regions(labels, catalog.region_totals.get(board, 0))
        facts.append(f"{'Region' if len(labels) == 1 else 'Regions'}: {html.escape(regions)}")
    note = title_note(g.title, board)
    if note:
        facts.append(html.escape(note))
    facts.append(f"Found: {fmt_when(g.first_seen)}")
    if g.previous_entry:
        facts.append(f"Update: previous entry {fmt_day(g.previous_entry, g.first_seen.astimezone(IST).date())}")
    if g.first_alerted:
        facts.append(f"Late region: first alerted {fmt_when(g.first_alerted)}")
    return "\n\n".join([alert_header(g, catalog), html.escape(title), "\n".join(facts)])


def alert_button(g: NoticeGroup) -> Button:
    return Button(BUTTON_TEXT, g.url)


# --- health messages and check-ins (owner only) ---------------------------

def _outbox_info(item: OutboxItem) -> dict:
    return json.loads(item.detail) if item.kind != "heartbeat" and item.detail else {}


def _since(info: dict) -> str:
    return fmt_when(datetime.fromisoformat(info["since"])) if info.get("since") else "unknown"


def _error(info: dict, limit: int = MAX_ERROR_CHARS) -> str:
    error = str(info.get("error") or "unknown")
    return html.escape(error if len(error) <= limit else error[:limit - 1] + "…")


def format_outbox(items: list[OutboxItem], labels: dict[str, str]) -> list[tuple[str, list[OutboxItem]]]:
    """(text, the items it carries) for outbox items of ONE kind: a check-in each, warnings together.

    Several sources failing (or recovering) at once is one message, not one per source;
    if that would be too long for Telegram it is split into parts, each carrying its own items.
    """
    kind = items[0].kind
    if kind in ("many_failing", "many_recovered"):
        return [(_format_many(item, labels), [item]) for item in items]
    if kind not in ("source_down", "source_recovered"):
        return [(item.detail or "", [item]) for item in items]   # heartbeat: pre-formatted
    names = [html.escape(labels.get(i.source or "", i.source or "")) for i in items]
    infos = [_outbox_info(i) for i in items]
    if len(items) == 1:
        name, info = names[0], infos[0]
        if kind == "source_down":
            return [(f"<b>Warning: {name} is failing</b>\n\n"
                     f"Failed checks: {info.get('failures')} in a row\n"
                     f"Since: {_since(info)}\n"
                     f"Last error: {_error(info)}\n\n"
                     "You'll get one message when it recovers.", items)]
        return [(f"<b>Recovered: {name} is working again</b>\n\n"
                 f"It failed {info.get('failures')} checks in a row before this.", items)]
    if kind == "source_down":
        head = f"Warning: {len(items)} sources are failing"
        blocks = [f"<b>{n}</b>\n{i.get('failures')} failed checks since {_since(i)}\nError: {_error(i, 150)}"
                  for n, i in zip(names, infos)]
        footer = "You'll get one message when they recover."
        sep = "\n\n"
    else:
        head = f"Recovered: {len(items)} sources are working again"
        blocks = [f"{n}: after {i.get('failures')} failed checks" for n, i in zip(names, infos)]
        footer, sep = "", "\n"
    return [(text, [items[i] for i in idx]) for text, idx in _split(head, blocks, footer, sep)]


def _format_many(item: OutboxItem, labels: dict[str, str]) -> str:
    """Many sources failing within an hour (each only now and then), or that being over."""
    info = _outbox_info(item)

    def names(key: str) -> str:
        return html.escape(", ".join(labels.get(s, s) for s in info.get(key, [])))
    if item.kind == "many_failing":
        return ("<b>Warning: many sources are failing</b>\n\n"
                f"Failed in the last hour: {len(info['failing'])} of {info['checked']} sources\n"
                f"Which: {names('failing')}\n"
                f"Last error: {_error(info)}\n\n"
                "Alerts may come late. You'll get one message when this is over.")
    still = f"\nStill failing: {names('still')}" if info.get("still") else ""
    return ("<b>Recovered: most sources are working again</b>\n\n" if still
            else "<b>Recovered: all sources are working again</b>\n\n") + (
        f"Failed checks during this time: {info['failed']} of {info['checks']}{still}")


def _split(head: str, blocks: list[str], footer: str, sep: str,
           limit: int = MESSAGE_LIMIT) -> list[tuple[str, list[int]]]:
    """'<b>head</b>' + blocks + footer in as few messages under `limit` as possible,
    with the indexes of the blocks each one holds."""
    room = limit - utf16_len(head) - utf16_len(footer) - 40    # bold tags, "(part 9/9)", blank lines
    chunks: list[list[int]] = [[]]
    size = 0
    for i, b in enumerate(blocks):
        n = utf16_len(b) + len(sep)
        if chunks[-1] and size + n > room:
            chunks.append([])
            size = 0
        chunks[-1].append(i)
        size += n
    out = []
    for i, chunk in enumerate(chunks, 1):
        part = f" (part {i}/{len(chunks)})" if len(chunks) > 1 else ""
        out.append((f"<b>{head}{part}</b>\n\n" + sep.join(blocks[j] for j in chunk)
                    + (f"\n\n{footer}" if footer else ""), chunk))
    return out


# --- messages ---------------------------------------------------------------

@dataclass
class Message:
    text: str
    notice_ids: list[int] = field(default_factory=list)
    outbox_ids: list[int] = field(default_factory=list)
    group_key: str | None = None     # set = a notice alert (one notice per message)
    header: str = ""                 # first line, kept for the record
    button: Button | None = None
    is_late: bool = False            # a new region for a notice alerted earlier


def notice_message(g: NoticeGroup, catalog: Catalog, own_regions: list[str] = ()) -> Message:
    return Message(text=format_alert(g, catalog, own_regions), notice_ids=g.row_ids, group_key=g.key,
                   header=alert_header(g, catalog), button=alert_button(g), is_late=g.first_alerted is not None)


def outbox_messages(items: list[OutboxItem], labels: dict[str, str]) -> list[Message]:
    """Each check-in on its own; warnings of the same kind together. In the order queued."""
    groups: list[list[OutboxItem]] = []
    by_kind: dict[str, list[OutboxItem]] = {}
    for item in items:
        if item.kind in ("source_down", "source_recovered"):
            if item.kind not in by_kind:
                by_kind[item.kind] = []
                groups.append(by_kind[item.kind])
            by_kind[item.kind].append(item)
        else:
            groups.append([item])
    return [Message(text=text, outbox_ids=[i.id for i in carried])
            for group in groups for text, carried in format_outbox(group, labels)]


# --- dispatch -------------------------------------------------------------

@dataclass
class DispatchReport:
    messages_sent: int = 0
    notices_alerted: int = 0
    merged: int = 0              # duplicates of titles a chat already got
    late_regions: int = 0        # rows sent as a separate alert: new region after the edit window
    failed_messages: int = 0
    edits_made: int = 0          # region lists updated in messages already sent
    edits_failed: int = 0
    edits_waiting: int = 0       # a change is ready but the message was edited < EDIT_MIN_GAP ago
    silent: int = 0              # rows of titles that existed before watching started
    chats: int = 0               # chats something was sent to
    blocked: list[int] = field(default_factory=list)   # chats that turned out to have blocked the bot
    errors: list[str] = field(default_factory=list)


def recipients(row: StoredNotice, users: list[User], access: Access, board: str = DEFAULT_BOARD) -> list[int]:
    """Chats that get this row: the owner always, plus every allowed user whose filters match."""
    chats = [access.owner]
    for u in users:
        if u.chat_id != access.owner and not u.blocked and access.can_use(u.chat_id) \
                and u.filters.matches(row.title, row.source, row.category, board):
            chats.append(u.chat_id)
    return chats


def dispatch(store: NoticeStore, notifier: Notifier, sources: list[SourceConfig], access: Access,
             now: datetime | None = None, max_wait: timedelta | None = None) -> DispatchReport:
    now = now or utc_now()
    report = DispatchReport()
    if max_wait is None:
        max_wait = timedelta(minutes=2 * max((s.check_interval_minutes for s in sources), default=15))
    catalog = Catalog.from_sources(sources)
    labels = catalog.labels
    last_checked = {s.name: store.last_checked(s.name) for s in sources}

    # 1. Hand out new rows to the chats that want them. A title that existed before
    #    we started watching (baseline) is never alerted to anyone.
    def decide(rows: list[StoredNotice], users: list[User]):
        status = store.title_status(r.group_key for r in rows)
        silent, deliver = [], {}
        for r in rows:
            seen = status.get(r.group_key, set())
            if seen and "done" not in seen:
                silent.append(r.id)
            else:
                deliver[r.id] = recipients(r, users, access, catalog.board_of(r.source))
        return silent, deliver

    store.drop_orphan_deliveries()
    _, report.silent, _ = store.hand_out(decide)
    connection_ok = True

    # 2. Each chat: new notices (and late regions) are sent now; known ones are edited in.
    for chat in store.chats_with_pending():
        if chat != access.owner:
            user = store.get_user(chat)
            if user is None or user.blocked or not access.can_use(chat):
                store.drop_pending(chat)   # e.g. removed from ALLOWED_CHAT_IDS meanwhile
                continue
        connection_ok = _deliver_to_chat(store, notifier, chat, catalog, now, report, access.owner)
        if not connection_ok:
            break

    # 3. Health / heartbeat messages (owner only), in their own messages.
    ready: list[OutboxItem] = []
    for item in store.pending_outbox():
        if item.kind == "heartbeat" and now - item.created_at > STALE_HEARTBEAT:
            store.mark_outbox_sent([item.id], message_id=None)   # too old to be useful
            continue
        if item.wait_for_cycle and not cycle_complete(item.created_at, last_checked, now, max_wait):
            continue
        ready.append(item)
    if connection_ok:
        connection_ok = _send_all(access.owner, outbox_messages(ready, labels), store, notifier, report, now,
                                  access.owner)

    # 4. Update the region list of recent alerts that appeared on more regions.
    if connection_ok:
        _edit_recent_alerts(store, notifier, catalog, now, report, access.owner)
    return report


def _deliver_to_chat(store: NoticeStore, notifier: Notifier, chat: int, catalog: Catalog,
                     now: datetime, report: DispatchReport, owner: int) -> bool:
    # Rows whose title this chat already got are tracked, not re-sent. They are
    # attached to the chat's latest alert for that title, so the edit step adds
    # their region while that alert is recent. A region seeing the title for the
    # first time after the latest alert's edit window gets its own alert. Boards without
    # regions never do that: a second page showing the same notice is not news.
    all_pending = store.pending_deliveries(chat)
    latest: dict[str, StoredNotice] = {}       # newest sent row per title
    recorded: dict[str, set[str]] = {}         # regions this chat already has per title
    for r in store.delivered_rows(chat, (r.group_key for r in all_pending)):
        recorded.setdefault(r.group_key, set()).add(r.source)
        if r.status == "sent" and r.alerted_at and (
                r.group_key not in latest or r.alerted_at > latest[r.group_key].alerted_at):
            latest[r.group_key] = r
    pending: list[StoredNotice] = []
    merge_into: dict[int | None, list[int]] = {}
    late = 0
    for r in all_pending:
        if r.group_key not in recorded:
            pending.append(r)
            continue
        last = latest.get(r.group_key)
        board = catalog.board_of(r.source)
        regional = has_regions(board) or board not in BOARDS
        if regional and last and now - last.alerted_at >= EDIT_WINDOW and r.source not in recorded[r.group_key]:
            pending.append(r)
            late += 1
        else:
            merge_into.setdefault(last.message_id if last else None, []).append(r.id)
    merged = 0
    for message_id, ids in merge_into.items():
        store.merge_deliveries(chat, ids, message_id)
        merged += len(ids)
    report.merged += merged
    report.late_regions += late
    if merged:
        log.info("Chat %s: %d new row(s) match notices it already got; tracked without a new alert", chat, merged)
    if late:
        log.info("Chat %s: %d row(s) are a new region for a notice alerted over %s ago; sending a separate alert",
                 chat, late, EDIT_WINDOW)

    groups = group_notices(pending, catalog.order)
    annotate_groups(store, chat, groups, before=now)
    if groups:
        report.chats += 1
    own = _own_regions(store, chat)
    return _send_all(chat, [notice_message(g, catalog, own) for g in groups], store, notifier, report, now, owner)


def _own_regions(store: NoticeStore, chat: int) -> list[str]:
    """The regions this chat chose with /region (source names), shown first in its alerts."""
    user = store.get_user(chat)
    return list(user.filters.regions) if user else []


def _send_all(chat: int, messages: list[Message], store: NoticeStore, notifier: Notifier,
              report: DispatchReport, now: datetime, owner: int) -> bool:
    """Send messages to one chat, one at a time; mark each one only after Telegram confirms it.

    Returns False if Telegram/the network looks down (the caller sends nothing more).
    A chat that blocked the bot is marked and skipped; the others carry on.
    """
    for msg in messages:
        result = notifier.send(chat, msg.text, button=msg.button)
        if result.ok:
            if msg.notice_ids and not store.record_alert_message(
                    chat, result.message_id, msg.header, [msg.group_key], msg.text, msg.notice_ids,
                    when=now, layout=LAYOUT):
                log.info("Chat %s left (/stop) while its message was being sent; nothing kept", chat)
                return True
            if msg.outbox_ids:
                store.mark_outbox_sent(msg.outbox_ids, message_id=result.message_id)
            report.messages_sent += 1
            report.notices_alerted += bool(msg.notice_ids)
            log.info("Message %s delivered to chat %s (%s)", result.message_id, chat,
                     "notice" if msg.notice_ids else "health/check-in")
            continue
        report.failed_messages += 1
        report.errors.append(result.error or "unknown error")
        if result.blocked:
            if chat == owner:
                log.error("Sending to the owner failed (%s). Will retry next cycle.", result.error)
            else:
                store.mark_blocked(chat)
                report.blocked.append(chat)
                log.warning("Chat %s blocked the bot (%s); not sending to it any more", chat, result.error)
            return True
        log.error("Sending to chat %s failed: %s. Will retry next cycle.", chat, result.error)
        if not result.permanent:
            return False   # Telegram/network trouble: stop now, keep the rest pending
    return True


def render_alert(store: NoticeStore, msg: AlertMessage, catalog: Catalog) -> tuple[str, Button | None]:
    """The text (and button) a sent alert message should have now, with every region seen so far.

    Only for messages in the current LAYOUT (one notice each); older ones are never edited.
    """
    found = group_notices(store.rows_for_message(msg.chat_id, msg.message_id, msg.group_keys), catalog.order)
    annotate_groups(store, msg.chat_id, found, before=msg.sent_at)
    groups = [g for g in found if g.key in msg.group_keys]
    if not groups:
        return msg.last_text, None
    return format_alert(groups[0], catalog, _own_regions(store, msg.chat_id)), alert_button(groups[0])


def _edit_recent_alerts(store: NoticeStore, notifier: Notifier, catalog: Catalog, now: datetime,
                        report: DispatchReport, owner: int) -> None:
    for msg in store.editable_alert_messages(sent_after=now - EDIT_WINDOW, layout=LAYOUT):
        text, button = render_alert(store, msg, catalog)
        if text == msg.last_text or button is None:
            continue
        if utf16_len(text) > MESSAGE_LIMIT:
            log.warning("Message %s would be too long after the edit; not editing it again", msg.message_id)
            store.record_edit(msg.chat_id, msg.message_id, ok=False, when=now, error="too long", close=True)
            report.edits_failed += 1
            continue
        if (msg.last_edit_at and now - msg.last_edit_at < EDIT_MIN_GAP) or \
                (msg.next_edit_after and now < msg.next_edit_after):
            report.edits_waiting += 1
            continue
        result = notifier.edit(msg.chat_id, msg.message_id, text, button=button)
        if result.ok:
            store.record_edit(msg.chat_id, msg.message_id, ok=True, when=now, text=text)
            report.edits_made += 1
            log.info("Message %s in chat %s edited: region list updated", msg.message_id, msg.chat_id)
            continue
        report.edits_failed += 1
        retry_at = now + timedelta(seconds=result.retry_after) if result.retry_after else None
        store.record_edit(msg.chat_id, msg.message_id, ok=False, when=now, error=result.error,
                          close=result.permanent, next_edit_after=retry_at)
        if result.blocked and msg.chat_id != owner:
            store.mark_blocked(msg.chat_id)
            report.blocked.append(msg.chat_id)
            log.warning("Chat %s blocked the bot (%s); not sending to it any more", msg.chat_id, result.error)
        elif result.permanent:
            log.warning("Could not edit message %s (%s); leaving it as it is", msg.message_id, result.error)
        else:
            log.warning("Could not edit message %s (%s); will try again later", msg.message_id, result.error)
            if result.retry_after is None:
                return   # network trouble: try the rest next cycle
