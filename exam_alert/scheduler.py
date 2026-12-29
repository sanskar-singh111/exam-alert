"""Continuous running with APScheduler: staggered checks, dispatch, heartbeat, bot commands."""

from __future__ import annotations

import logging
import signal
import threading
import time
from datetime import datetime, timedelta

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from .alerts import IST, dispatch
from .config import SourceConfig
from .engine import check_source
from .fetcher import Fetcher
from .models import utc_now
from .storage import NoticeStore
from .subscriptions import Access
from .telegram import Notifier

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .commands import Poller
    from .healthcheck import HealthPinger

log = logging.getLogger(__name__)

DISPATCH_EVERY_SECONDS = 60
HEARTBEAT_HOUR_IST = 9
# The app may not be running at 9:00 (computer asleep, server rebooting). The
# check-in is then sent when it runs again, if that is within this long after
# 9:00 (APScheduler would otherwise skip it).
HEARTBEAT_GRACE = timedelta(hours=12)
SLEEP_GAP_SECONDS = 90   # a jump this big in the clock means the computer was asleep
# Health (for the HEALTHCHECK_URL ping): a region check finished this recently,
# and the dispatcher ran this recently (it runs every minute).
CHECK_STALE_AFTER = timedelta(minutes=10)
DISPATCH_STALE_AFTER = timedelta(minutes=5)


def plan_start_times(sources: list[SourceConfig], last_checked: dict[str, datetime | None],
                     now: datetime) -> dict[str, datetime]:
    """First check time per source, spread out evenly.

    With 21 sources every 15 minutes that is one request about every 43 seconds
    instead of 21 at once. The gap follows from all sources together, so one that is
    checked more often doesn't squeeze the others into a burst. A source checked recently (e.g. before a restart)
    waits out the rest of its interval.
    """
    if not sources:
        return {}
    spacing = timedelta(minutes=1 / sum(1 / s.check_interval_minutes for s in sources))
    earliest = now + timedelta(seconds=5)
    desired = []
    for s in sources:
        last = last_checked.get(s.name)
        due = last + timedelta(minutes=s.check_interval_minutes) if last else earliest
        desired.append((max(due, earliest), s.name))
    desired.sort()
    starts: dict[str, datetime] = {}
    previous = None
    for when, name in desired:
        if previous is not None and when < previous + spacing:
            when = previous + spacing
        starts[name] = previous = when
    return starts


def heartbeat_due_at_start(store: NoticeStore, now: datetime) -> bool:
    """True if today's 9:00 check-in was missed (the app wasn't running) and it isn't too late."""
    today_9 = now.astimezone(IST).replace(hour=HEARTBEAT_HOUR_IST, minute=0, second=0, microsecond=0)
    if not (today_9 <= now < today_9 + HEARTBEAT_GRACE):
        return False
    last = store.last_heartbeat_at()
    return last is None or last < today_9


def heartbeat_text(store: NoticeStore, sources: list[SourceConfig], now: datetime) -> str:
    st = store.stats_since(now - timedelta(hours=24))
    failing = [s.label or s.name for s in sources if s.name in set(store.failing_sources())]
    local = now.astimezone(IST)
    late = local.hour > HEARTBEAT_HOUR_IST or (local.hour == HEARTBEAT_HOUR_IST and local.minute >= 5)
    head = f"<b>Daily check-in</b>\n{local.day} {local:%b %Y}"
    if late:
        head += f"\nSent late at {int(local.strftime('%I'))}:{local:%M %p} (the app wasn't running at 9:00)"
    sections = [
        head,
        "<b>Last 24 hours</b>\n"
        f"Checks: {st['checks']:,} ({st['checks_failed']:,} failed)\n"
        f"Notices: {st['notices_found']} found, {st['notices_alerted']} alerted",
        "<b>Sources</b>\n" + (f"Failing now: {', '.join(failing)}" if failing
                              else f"All {len(sources)} working"),
    ]
    if st["users"]:
        sections.append(
            f"<b>Users</b>\nTotal: {st['users']}"
            + (f" ({st['users_blocked']} blocked the bot)" if st["users_blocked"] else "")
            + f"\nAlert messages to them: {st['user_messages']}")
    return "\n\n".join(sections)


class Runner:
    """Owns the scheduler and runs every job one at a time (SQLite-friendly)."""

    def __init__(self, sources: list[SourceConfig], store: NoticeStore, fetcher: Fetcher,
                 notifier: Notifier, access: Access, poller: "Poller | None" = None,
                 pinger: "HealthPinger | None" = None):
        self.sources, self.store, self.fetcher, self.notifier = sources, store, fetcher, notifier
        self.access, self.poller, self.pinger = access, poller, pinger
        # Set by the jobs, read by health(); plain assignments, safe across threads.
        self.last_check_done: datetime | None = None
        self.last_dispatch_done: datetime | None = None
        self.scheduler = BackgroundScheduler(
            timezone=IST,
            executors={"default": ThreadPoolExecutor(max_workers=1)},
            job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 120},
        )

    def add_jobs(self, now: datetime | None = None) -> None:
        now = now or utc_now()
        last_checked = {s.name: self.store.last_checked(s.name) for s in self.sources}
        # Checks from before a restart count, so pings go on while recently checked
        # sources wait out their interval.
        self.last_check_done = max((t for t in last_checked.values() if t), default=None)
        starts = plan_start_times(self.sources, last_checked, now)
        for src in self.sources:
            self.scheduler.add_job(
                self._check, IntervalTrigger(minutes=src.check_interval_minutes, start_date=starts[src.name]),
                args=[src], id=f"check:{src.name}", name=f"check {src.name}")
            log.debug("%s: first check at %s", src.name, starts[src.name].astimezone(IST))
        self.scheduler.add_job(
            self._dispatch, IntervalTrigger(seconds=DISPATCH_EVERY_SECONDS, start_date=now + timedelta(seconds=30)),
            id="dispatch", name="send alerts")
        self.scheduler.add_job(
            self._heartbeat, CronTrigger(hour=HEARTBEAT_HOUR_IST, minute=0, timezone=IST),
            id="heartbeat", name="daily heartbeat",
            misfire_grace_time=int(HEARTBEAT_GRACE.total_seconds()))
        if heartbeat_due_at_start(self.store, now):
            log.info("Today's 9:00 check-in was missed; sending it now")
            self.scheduler.add_job(self._heartbeat, "date", run_date=now + timedelta(seconds=20),
                                   id="heartbeat-catchup", name="missed daily heartbeat")

    # Each job catches everything so one bad run never kills the scheduler.
    def _check(self, src: SourceConfig) -> None:
        try:
            result = check_source(src, self.store, self.fetcher)
        except Exception:
            log.exception("%s: unexpected error during check", src.name)
            return
        self.last_check_done = utc_now()   # also when the site failed: the check itself ran
        if result.new:
            self._dispatch()   # alert (or update the region list) right away, not on the next tick

    def _dispatch(self) -> None:
        try:
            report = dispatch(self.store, self.notifier, self.sources, self.access)
            if report.messages_sent or report.failed_messages or report.edits_made or report.edits_failed:
                log.info("Dispatch: %d message(s) sent to %d chat(s), %d notice block(s), %d failed; "
                         "%d edit(s) made, %d failed, %d waiting",
                         report.messages_sent, report.chats, report.notices_alerted, report.failed_messages,
                         report.edits_made, report.edits_failed, report.edits_waiting)
        except Exception:
            log.exception("Unexpected error while sending alerts")
        self.last_dispatch_done = utc_now()

    def health(self, now: datetime | None = None) -> tuple[bool, str]:
        """(True, "") if a region check finished and the dispatcher ran recently."""
        now = now or utc_now()
        if not self.scheduler.running:
            return False, "the scheduler is not running"
        if self.last_check_done is None or now - self.last_check_done > CHECK_STALE_AFTER:
            return False, f"no region check finished in the last {CHECK_STALE_AFTER.seconds // 60} min"
        if self.last_dispatch_done is None or now - self.last_dispatch_done > DISPATCH_STALE_AFTER:
            return False, f"the dispatcher has not run in the last {DISPATCH_STALE_AFTER.seconds // 60} min"
        return True, ""

    def _heartbeat(self) -> None:
        try:
            now = utc_now()
            self.store.enqueue("heartbeat", detail=heartbeat_text(self.store, self.sources, now),
                               wait_for_cycle=False, when=now)
            self.store.prune_checks()
            purged = self.store.purge_blocked(days=30)
            if purged:
                log.info("Deleted %d user(s) who blocked the bot over 30 days ago", purged)
        except Exception:
            log.exception("Could not build the daily heartbeat")
        self._dispatch()

    def run_forever(self) -> None:
        """Run until Ctrl+C (or SIGTERM from launchd); finish the current job first."""
        stop = threading.Event()

        def request_stop(signum, _frame):
            log.info("Stop requested (signal %s); finishing the current job...", signum)
            stop.set()

        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):   # SIGBREAK = Ctrl+Break on Windows
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), request_stop)

        self.add_jobs()
        self.scheduler.start()
        if self.poller:
            self.poller.start()
        if self.pinger:
            self.pinger.start()
        log.info("Running: %d sources, checks staggered across the interval. Press Ctrl+C to stop.",
                 len(self.sources))
        try:
            last = time.time()
            while not stop.wait(1):   # short waits keep Ctrl+C responsive on Windows
                now = time.time()
                if now - last > SLEEP_GAP_SECONDS:
                    # One line instead of APScheduler's "missed by" warning for every job.
                    log.info("Resumed after %.0f min paused (the computer was probably asleep); "
                             "skipped checks run on their next turn", (now - last) / 60)
                last = now
        finally:
            if self.pinger:
                self.pinger.stop()   # no ping on the way out: a stopped app should alert
            if self.poller:
                self.poller.stop()
            self.scheduler.shutdown(wait=True)
            log.info("Stopped cleanly.")
