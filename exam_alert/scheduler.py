"""Continuous running with APScheduler: staggered checks, dispatch, heartbeat."""

from __future__ import annotations

import logging
import signal
import threading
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
from .telegram import Notifier

log = logging.getLogger(__name__)

DISPATCH_EVERY_SECONDS = 60
HEARTBEAT_HOUR_IST = 9


def plan_start_times(sources: list[SourceConfig], last_checked: dict[str, datetime | None],
                     now: datetime) -> dict[str, datetime]:
    """First check time per source, spread evenly across the interval.

    With 21 sources every 15 minutes that is one request about every 43 seconds
    instead of 21 at once. A source checked recently (e.g. before a restart)
    waits out the rest of its interval.
    """
    if not sources:
        return {}
    spacing = timedelta(minutes=min(s.check_interval_minutes for s in sources)) / len(sources)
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


def heartbeat_text(store: NoticeStore, sources: list[SourceConfig], now: datetime) -> str:
    st = store.stats_since(now - timedelta(hours=24))
    failing = [s.label or s.name for s in sources if s.name in set(store.failing_sources())]
    lines = [
        f"💓 <b>Daily check-in</b>, {now.astimezone(IST):%d %b %Y}",
        f"Last 24 h: {st['checks']:,} checks ({st['checks_failed']:,} failed), "
        f"{st['notices_found']} new notice(s) found, {st['notices_alerted']} alerted.",
    ]
    if failing:
        lines.append("Currently failing: " + ", ".join(failing))
    else:
        lines.append(f"All {len(sources)} sources are working.")
    return "\n".join(lines)


class Runner:
    """Owns the scheduler and runs every job one at a time (SQLite-friendly)."""

    def __init__(self, sources: list[SourceConfig], store: NoticeStore, fetcher: Fetcher,
                 notifier: Notifier):
        self.sources, self.store, self.fetcher, self.notifier = sources, store, fetcher, notifier
        self.scheduler = BackgroundScheduler(
            timezone=IST,
            executors={"default": ThreadPoolExecutor(max_workers=1)},
            job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 120},
        )

    def add_jobs(self, now: datetime | None = None) -> None:
        now = now or utc_now()
        starts = plan_start_times(self.sources, {s.name: self.store.last_checked(s.name)
                                                 for s in self.sources}, now)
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
            id="heartbeat", name="daily heartbeat")

    # Each job catches everything so one bad run never kills the scheduler.
    def _check(self, src: SourceConfig) -> None:
        try:
            check_source(src, self.store, self.fetcher)
        except Exception:
            log.exception("%s: unexpected error during check", src.name)

    def _dispatch(self) -> None:
        try:
            report = dispatch(self.store, self.notifier, self.sources)
            if report.messages_sent or report.failed_messages:
                log.info("Dispatch: %d message(s) sent, %d notice(s) alerted, %d waiting, %d failed",
                         report.messages_sent, report.notices_alerted, report.notices_waiting,
                         report.failed_messages)
        except Exception:
            log.exception("Unexpected error while sending alerts")

    def _heartbeat(self) -> None:
        try:
            now = utc_now()
            self.store.enqueue("heartbeat", detail=heartbeat_text(self.store, self.sources, now),
                               wait_for_cycle=False, when=now)
            self.store.prune_checks()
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
        log.info("Running: %d sources, checks staggered across the interval. Press Ctrl+C to stop.",
                 len(self.sources))
        try:
            while not stop.wait(1):   # short waits keep Ctrl+C responsive on Windows
                pass
        finally:
            self.scheduler.shutdown(wait=True)
            log.info("Stopped cleanly.")
