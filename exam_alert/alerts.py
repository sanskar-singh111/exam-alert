"""Turn pending notices into Telegram messages and deliver them safely.

Delivery rules:
- Notices with the same normalised title are ONE alert listing every region
  they appeared on. Per-region rows stay in the DB.
- A group waits until every source has been checked once since it was first
  seen (one full cycle), so the region list is complete. Safety cap: it is
  sent anyway after `max_wait`.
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
from .storage import NoticeStore, OutboxItem, StoredNotice
from .telegram import MESSAGE_LIMIT, Notifier, utf16_len

log = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
MAX_TITLE_CHARS = 400
MAX_REGION_NAMES = 3
STALE_HEARTBEAT = timedelta(hours=12)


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


@dataclass
class Message:
    text: str
    blocks: list[Block]


HEADER_RESERVE = 80   # room for the header line


def pack_messages(blocks: list[Block], limit: int = MESSAGE_LIMIT) -> list[Message]:
    """Fit blocks into as few messages as possible, each under `limit`."""
    budget = limit - HEADER_RESERVE
    chunks: list[list[Block]] = []
    current: list[Block] = []
    size = 0
    for b in blocks:
        n = utf16_len(b.text) + 2   # + blank line between blocks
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
        messages.append(Message(text=text, blocks=chunk))
    return messages


# --- dispatch -------------------------------------------------------------

@dataclass
class DispatchReport:
    messages_sent: int = 0
    notices_alerted: int = 0
    notices_waiting: int = 0     # pending, waiting for the cycle to complete
    merged: int = 0              # duplicates of already-alerted titles
    failed_messages: int = 0
    errors: list[str] = field(default_factory=list)


def dispatch(store: NoticeStore, notifier: Notifier, sources: list[SourceConfig],
             now: datetime | None = None, max_wait: timedelta | None = None) -> DispatchReport:
    now = now or utc_now()
    report = DispatchReport()
    if max_wait is None:
        max_wait = timedelta(minutes=2 * max((s.check_interval_minutes for s in sources), default=15))
    labels = {s.name: s.label or s.name for s in sources}
    last_checked = {s.name: store.last_checked(s.name) for s in sources}

    # 1. Rows whose title was already alerted (or baselined) are tracked, not re-sent.
    pending = store.pending_notices()
    known = store.known_group_keys(r.group_key for r in pending)
    merged_ids = [r.id for r in pending if r.group_key in known]
    if merged_ids:
        store.set_status(merged_ids, "merged")
        report.merged = len(merged_ids)
        log.info("%d new row(s) match notices already alerted; tracked without a new alert", len(merged_ids))
    pending = [r for r in pending if r.group_key not in known]

    # 2. Group by title; keep only groups whose check cycle is complete.
    blocks: list[Block] = []
    for g in group_notices(pending, [s.name for s in sources]):
        if cycle_complete(g.first_seen, last_checked, now, max_wait):
            blocks.append(Block(format_group(g, labels, len(sources)), notice_ids=g.row_ids, is_notice=True))
        else:
            report.notices_waiting += 1

    # 3. Health / heartbeat messages.
    for item in store.pending_outbox():
        if item.kind == "heartbeat" and now - item.created_at > STALE_HEARTBEAT:
            store.mark_outbox_sent([item.id], message_id=None)   # too old to be useful
            continue
        if item.wait_for_cycle and not cycle_complete(item.created_at, last_checked, now, max_wait):
            continue
        blocks.append(Block(format_outbox(item, labels), outbox_ids=[item.id]))

    # 4. Send. Mark as sent only after Telegram confirms each message.
    for msg in pack_messages(blocks):
        result = notifier.send(msg.text)
        if result.ok:
            for b in msg.blocks:
                if b.notice_ids:
                    store.set_status(b.notice_ids, "sent", message_id=result.message_id)
                if b.outbox_ids:
                    store.mark_outbox_sent(b.outbox_ids, message_id=result.message_id)
            report.messages_sent += 1
            report.notices_alerted += sum(b.is_notice for b in msg.blocks)
            log.info("Message %s delivered (%d block(s))", result.message_id, len(msg.blocks))
            continue
        report.failed_messages += 1
        report.errors.append(result.error or "unknown error")
        log.error("Sending failed: %s. Will retry next cycle.", result.error)
        if not result.permanent:
            break   # Telegram/network trouble: stop now, keep the rest pending
    return report
