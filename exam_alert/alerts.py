"""Turn pending notices into Telegram messages and deliver them safely.

Delivery rules:
- Notices with the same normalised title are ONE alert listing every region
  they appeared on. Per-region rows stay in the DB.
- A new notice is sent as soon as it is first seen on any region; nothing
  waits for the other regions.
- When the same notice then shows up on more regions, the message already
  sent is EDITED to update its region list: at most one edit per message
  every EDIT_MIN_GAP, and no edits once EDIT_WINDOW has passed since it was
  sent. Later regions are still recorded, just not shown. A failed edit is
  logged and skipped; it never causes a second alert.
- A row is marked "sent" only after Telegram confirms the message that
  contained it. Failed sends stay pending and are retried next time.
"""

from __future__ import annotations

import html
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .config import SourceConfig
from .models import utc_now
from .storage import AlertMessage, NoticeStore, OutboxItem, StoredNotice
from .telegram import MESSAGE_LIMIT, Notifier, utf16_len

log = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
MAX_TITLE_CHARS = 400
MAX_REGION_NAMES = 3
STALE_HEARTBEAT = timedelta(hours=12)
EDIT_MIN_GAP = timedelta(minutes=2)    # at most one edit per message in this time
EDIT_WINDOW = timedelta(hours=3)       # no edits after this long since the message was sent
REGION_GROWTH_RESERVE = 60             # room left per notice for its region list to grow by edits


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


def group_notices(rows: list[StoredNotice], source_order: list[str]) -> list[NoticeGroup]:
    """One group per normalised title, oldest first."""
    rank = {name: i for i, name in enumerate(source_order)}
    groups: dict[str, NoticeGroup] = {}
    for r in sorted(rows, key=lambda r: (r.seen_at, rank.get(r.source, 1_000), r.id)):
        g = groups.get(r.group_key)
        if g is None:
            g = groups[r.group_key] = NoticeGroup(
                key=r.group_key, title=r.title, category=r.category, url=r.url,
                first_seen=r.seen_at, sources=[])
        if r.source not in g.sources:
            g.sources.append(r.source)
        if g.category is None and r.category:
            g.category = r.category
        g.row_ids.append(r.id)
    for g in groups.values():
        g.sources.sort(key=lambda s: rank.get(s, 1_000))
    return list(groups.values())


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


def format_regions(labels: list[str], total_sources: int) -> str:
    if total_sources > 1 and len(labels) == total_sources:
        return f"All {total_sources} regions"
    shown = ", ".join(labels[:MAX_REGION_NAMES])
    extra = len(labels) - MAX_REGION_NAMES
    return f"{shown} +{extra} more" if extra > 0 else shown


def format_group(g: NoticeGroup, labels: dict[str, str], total_sources: int) -> str:
    title = g.title if len(g.title) <= MAX_TITLE_CHARS else g.title[:MAX_TITLE_CHARS - 1] + "…"
    lines = [f"📌 <b>{html.escape(title)}</b>"]
    if g.category:
        lines.append(f"🗂 {html.escape(g.category)}")
    lines.append(f'🔗 <a href="{html.escape(g.url, quote=True)}">Open notice</a>')
    region_labels = [labels.get(s, s) for s in g.sources]
    lines.append(f"📍 Appeared on: {html.escape(format_regions(region_labels, total_sources))}")
    lines.append(f"🕒 Found {fmt_ist(g.first_seen)}")
    return "\n".join(lines)


def format_outbox(item: OutboxItem, labels: dict[str, str]) -> str:
    name = html.escape(labels.get(item.source or "", item.source or ""))
    info = json.loads(item.detail) if item.kind != "heartbeat" and item.detail else {}
    if item.kind == "source_down":
        since = fmt_ist(datetime.fromisoformat(info["since"])) if info.get("since") else "?"
        error = html.escape(str(info.get("error", ""))[:300])
        return (f"⚠️ <b>{name} is failing</b>: {info.get('failures')} checks in a row since {since}.\n"
                f"Last error: {error}\nYou'll get one message when it recovers.")
    if item.kind == "source_recovered":
        return f"✅ <b>{name} is working again</b> after {info.get('failures')} failed checks."
    return item.detail or ""   # heartbeat: pre-formatted


# --- packing into messages ------------------------------------------------

@dataclass
class Block:
    text: str
    notice_ids: list[int] = field(default_factory=list)
    outbox_ids: list[int] = field(default_factory=list)
    is_notice: bool = False
    group_key: str | None = None
    reserve: int = 0          # extra room to keep free for later edits of this block


@dataclass
class Message:
    text: str
    blocks: list[Block]
    header: str = ""


HEADER_RESERVE = 80   # room for the header line


def pack_messages(blocks: list[Block], limit: int = MESSAGE_LIMIT) -> list[Message]:
    """Fit blocks into as few messages as possible, each under `limit`."""
    budget = limit - HEADER_RESERVE
    chunks: list[list[Block]] = []
    current: list[Block] = []
    size = 0
    for b in blocks:
        n = utf16_len(b.text) + 2 + b.reserve   # + blank line between blocks
        if current and size + n > budget:
            chunks.append(current)
            current, size = [], 0
        current.append(b)
        size += n
    if current:
        chunks.append(current)

    messages = []
    for i, chunk in enumerate(chunks, 1):
        notices = sum(b.is_notice for b in chunk)
        if notices:
            header = f"🔔 <b>{notices} new notice{'s' if notices != 1 else ''}</b>"
        else:
            header = "ℹ️ <b>exam-alert</b>"
        if len(chunks) > 1:
            header += f" (part {i}/{len(chunks)})"
        text = header + "\n\n" + "\n\n".join(b.text for b in chunk)
        assert utf16_len(text) <= limit, "block too large for one message"
        messages.append(Message(text=text, blocks=chunk, header=header))
    return messages


# --- dispatch -------------------------------------------------------------

@dataclass
class DispatchReport:
    messages_sent: int = 0
    notices_alerted: int = 0
    merged: int = 0              # duplicates of already-alerted titles
    failed_messages: int = 0
    edits_made: int = 0          # region lists updated in messages already sent
    edits_failed: int = 0
    edits_waiting: int = 0       # a change is ready but the message was edited < EDIT_MIN_GAP ago
    errors: list[str] = field(default_factory=list)


def dispatch(store: NoticeStore, notifier: Notifier, sources: list[SourceConfig],
             now: datetime | None = None, max_wait: timedelta | None = None) -> DispatchReport:
    now = now or utc_now()
    report = DispatchReport()
    if max_wait is None:
        max_wait = timedelta(minutes=2 * max((s.check_interval_minutes for s in sources), default=15))
    labels = {s.name: s.label or s.name for s in sources}
    order = [s.name for s in sources]
    last_checked = {s.name: store.last_checked(s.name) for s in sources}

    # 1. Rows whose title was already alerted (or baselined) are tracked, not re-sent.
    #    If the alert is recent, step 4 adds their region to it by an edit.
    pending = store.pending_notices()
    known = store.known_group_keys(r.group_key for r in pending)
    merged_ids = [r.id for r in pending if r.group_key in known]
    if merged_ids:
        store.set_status(merged_ids, "merged")
        report.merged = len(merged_ids)
        log.info("%d new row(s) match notices already alerted; tracked without a new alert", len(merged_ids))
    pending = [r for r in pending if r.group_key not in known]

    # 2. New notices: send now, one block per title.
    notice_blocks = [Block(format_group(g, labels, len(sources)), notice_ids=g.row_ids, is_notice=True,
                           group_key=g.key, reserve=REGION_GROWTH_RESERVE)
                     for g in group_notices(pending, order)]
    connection_ok = _send_all(pack_messages(notice_blocks), store, notifier, report, now)

    # 3. Health / heartbeat messages, in their own messages so notice messages can be edited.
    outbox_blocks: list[Block] = []
    for item in store.pending_outbox():
        if item.kind == "heartbeat" and now - item.created_at > STALE_HEARTBEAT:
            store.mark_outbox_sent([item.id], message_id=None)   # too old to be useful
            continue
        if item.wait_for_cycle and not cycle_complete(item.created_at, last_checked, now, max_wait):
            continue
        outbox_blocks.append(Block(format_outbox(item, labels), outbox_ids=[item.id]))
    if connection_ok:
        connection_ok = _send_all(pack_messages(outbox_blocks), store, notifier, report, now)

    # 4. Update the region list of recent alerts that appeared on more regions.
    if connection_ok:
        _edit_recent_alerts(store, notifier, labels, order, len(sources), now, report)
    return report


def _send_all(messages: list[Message], store: NoticeStore, notifier: Notifier,
              report: DispatchReport, now: datetime) -> bool:
    """Send messages; mark each one only after Telegram confirms it.

    Returns False if Telegram/the network looks down (the caller sends nothing more).
    """
    for msg in messages:
        result = notifier.send(msg.text)
        if result.ok:
            notice_ids = [i for b in msg.blocks for i in b.notice_ids]
            if notice_ids:
                store.record_alert_message(result.message_id, msg.header,
                                           [b.group_key for b in msg.blocks if b.is_notice],
                                           msg.text, notice_ids, when=now)
            outbox_ids = [i for b in msg.blocks for i in b.outbox_ids]
            if outbox_ids:
                store.mark_outbox_sent(outbox_ids, message_id=result.message_id)
            report.messages_sent += 1
            report.notices_alerted += sum(b.is_notice for b in msg.blocks)
            log.info("Message %s delivered (%d block(s))", result.message_id, len(msg.blocks))
            continue
        report.failed_messages += 1
        report.errors.append(result.error or "unknown error")
        log.error("Sending failed: %s. Will retry next cycle.", result.error)
        if not result.permanent:
            return False   # Telegram/network trouble: stop now, keep the rest pending
    return True


def render_alert(store: NoticeStore, msg: AlertMessage, labels: dict[str, str], order: list[str],
                 total_sources: int) -> str:
    """The text a sent alert message should have now, with every region seen so far."""
    groups = {g.key: g for g in group_notices(store.rows_for_groups(msg.group_keys), order)}
    blocks = [format_group(groups[k], labels, total_sources) for k in msg.group_keys if k in groups]
    return msg.header + "\n\n" + "\n\n".join(blocks)


def _edit_recent_alerts(store: NoticeStore, notifier: Notifier, labels: dict[str, str], order: list[str],
                        total_sources: int, now: datetime, report: DispatchReport) -> None:
    for msg in store.editable_alert_messages(sent_after=now - EDIT_WINDOW):
        text = render_alert(store, msg, labels, order, total_sources)
        if text == msg.last_text:
            continue
        if utf16_len(text) > MESSAGE_LIMIT:
            log.warning("Message %s would be too long after the edit; not editing it again", msg.message_id)
            store.record_edit(msg.message_id, ok=False, when=now, error="too long", close=True)
            report.edits_failed += 1
            continue
        if (msg.last_edit_at and now - msg.last_edit_at < EDIT_MIN_GAP) or \
                (msg.next_edit_after and now < msg.next_edit_after):
            report.edits_waiting += 1
            continue
        result = notifier.edit(msg.message_id, text)
        if result.ok:
            store.record_edit(msg.message_id, ok=True, when=now, text=text)
            report.edits_made += 1
            log.info("Message %s edited: region list updated", msg.message_id)
            continue
        report.edits_failed += 1
        retry_at = now + timedelta(seconds=result.retry_after) if result.retry_after else None
        store.record_edit(msg.message_id, ok=False, when=now, error=result.error,
                          close=result.permanent, next_edit_after=retry_at)
        if result.permanent:
            log.warning("Could not edit message %s (%s); leaving it as it is", msg.message_id, result.error)
        else:
            log.warning("Could not edit message %s (%s); will try again later", msg.message_id, result.error)
