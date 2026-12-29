"""The generic engine: check a source, dedup, baseline, track health."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .adapters import build_adapter
from .config import SourceConfig
from .fetcher import Fetcher
from .models import Notice, utc_now
from .storage import NoticeStore

log = logging.getLogger(__name__)

FAILURE_ALERT_THRESHOLD = 5   # warn once after this many failed checks in a row
# Many sources failing now and then (as on 21 Dec 2026, when RRB pages came back blank
# for 3 hours) never gives one source 5 failures in a row. So also warn once when this
# many different sources had a failed check within the window; over when it is back to
# the lower number. On a normal day at most 2 fail in any hour.
MANY_WINDOW = timedelta(hours=1)
MANY_FAILING = 6
MANY_OVER = 2
MANY_STATE = "many_failing_since"   # bot_state key; empty = not happening
MANY_SOURCE = "*"                   # stands for "several sources" in the outbox


@dataclass
class CheckResult:
    source: str
    new: list[Notice] = field(default_factory=list)
    total: int = 0            # notices currently on the page
    baseline: bool = False    # True = first run, everything stored silently
    skipped: bool = False     # not due yet
    error: str | None = None


def is_due(store: NoticeStore, src: SourceConfig, now: datetime) -> bool:
    last = store.last_checked(src.name)
    return last is None or now - last >= timedelta(minutes=src.check_interval_minutes)


def check_source(src: SourceConfig, store: NoticeStore, fetcher: Fetcher) -> CheckResult:
    """Fetch one source and store what's new. Never raises."""
    result = CheckResult(source=src.name)
    try:
        notices = build_adapter(src, fetcher).fetch()
    except Exception as exc:  # one broken site must not stop the others
        result.error = f"{type(exc).__name__}: {exc}"
        log.error("%s: check failed: %s", src.name, result.error)
        _track_health(store, src, ok=False, error=result.error)
        return result

    result.total = len(notices)
    if not store.is_baselined(src.name):
        stored = store.add_new(notices, is_baseline=True)
        result.baseline = True
        if notices:
            store.mark_baselined(src.name)
            log.info("%s: baseline recorded (%d notices on page, %d stored)",
                     src.name, len(notices), len(stored))
        else:
            # Don't lock in an empty baseline: a broken selector would make the
            # whole page look "new" once it's fixed.
            log.warning("%s: no notices found; baseline postponed to next check", src.name)
    elif not notices:
        # The page had notices before, so an empty one means the site had a hiccup or
        # changed the layout. Count it as a failed check, so a lasting layout change
        # gives the usual single warning instead of silently stopping all alerts.
        result.error = "EmptyPage: no notices found on the page (the site layout may have changed)"
        log.error("%s: check failed: %s", src.name, result.error)
        _track_health(store, src, ok=False, error=result.error)
        return result
    else:
        for n in store.add_new([n for n in notices if n.silent], is_baseline=True):
            log.info("%s: recorded without an alert: %s", src.name, n.title)
        result.new = store.add_new([n for n in notices if not n.silent])
        log.info("%s: %d on page, %d new", src.name, len(notices), len(result.new))
    _track_health(store, src, ok=True, on_page=len(notices), new_count=len(result.new))
    return result


def _track_health(store: NoticeStore, src: SourceConfig, ok: bool, error: str | None = None,
                  on_page: int = 0, new_count: int = 0) -> None:
    """Queue ONE warning after N failures in a row, and ONE 'recovered' message."""
    change = store.record_check(src.name, ok=ok, error=error, on_page=on_page, new_count=new_count)
    if not ok and change.failures_now >= FAILURE_ALERT_THRESHOLD and not change.alert_sent:
        detail = {"failures": change.failures_now, "error": error,
                  "since": change.failing_since.isoformat() if change.failing_since else None}
        store.enqueue("source_down", src.name, json.dumps(detail))
        store.set_health_alert(src.name, True)
        log.warning("%s: %d failures in a row; warning queued", src.name, change.failures_now)
    elif ok and change.alert_sent:
        store.set_health_alert(src.name, False)
        if store.cancel_unsent("source_down", src.name):
            log.info("%s recovered before its warning went out; neither will be sent", src.name)
        else:
            store.enqueue("source_recovered", src.name, json.dumps({"failures": change.failures_before}))
            log.info("%s recovered after %d failures; message queued", src.name, change.failures_before)
    track_many_failing(store)


def track_many_failing(store: NoticeStore, now: datetime | None = None) -> None:
    """Queue ONE warning when many sources fail within an hour, and ONE message when that is over."""
    now = now or utc_now()
    failing, checked, error = store.failures_since(now - MANY_WINDOW)
    since = store.get_state(MANY_STATE)
    if not since and len(failing) >= MANY_FAILING:
        store.set_state(MANY_STATE, now.isoformat())
        store.enqueue("many_failing", MANY_SOURCE, json.dumps(
            {"failing": failing, "checked": checked, "error": error}), wait_for_cycle=False, when=now)
        log.warning("%d of %d sources failed in the last hour; warning queued", len(failing), checked)
    elif since and len(failing) <= MANY_OVER:
        store.set_state(MANY_STATE, "")
        if store.cancel_unsent("many_failing", MANY_SOURCE):
            log.info("Sources recovered before the warning went out; neither will be sent")
        else:
            checks, failed = store.checks_between(datetime.fromisoformat(since) - MANY_WINDOW)
            store.enqueue("many_recovered", MANY_SOURCE, json.dumps(
                {"checks": checks, "failed": failed, "still": store.failing_sources()}), wait_for_cycle=False, when=now)
            log.info("Most sources are working again; message queued")


def run_once(sources: list[SourceConfig], store: NoticeStore, fetcher: Fetcher,
             force: bool = False) -> list[CheckResult]:
    """Check every source that is due (or all of them if force=True)."""
    results = []
    now = utc_now()
    for src in sources:
        if not force and not is_due(store, src, now):
            log.debug("%s: not due yet; skipping", src.name)
            results.append(CheckResult(source=src.name, skipped=True))
            continue
        results.append(check_source(src, store, fetcher))
    return results
