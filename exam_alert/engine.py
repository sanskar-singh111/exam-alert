"""The generic engine: check each source, dedup, baseline, schedule."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable

from .adapters import build_adapter
from .config import SourceConfig
from .fetcher import Fetcher
from .models import Notice, utc_now
from .storage import NoticeStore

log = logging.getLogger(__name__)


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
        store.record_check(src.name, ok=False, error=result.error)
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
    else:
        result.new = store.add_new(notices)
        log.info("%s: %d on page, %d new", src.name, len(notices), len(result.new))
    store.record_check(src.name, ok=True)
    return result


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


def run_forever(sources: list[SourceConfig], store: NoticeStore, fetcher: Fetcher,
                on_results: Callable[[list[CheckResult]], None],
                sleep: Callable[[float], None] = time.sleep) -> None:
    """Loop: check whatever is due, then sleep until the next source is due."""
    log.info("Watching %d sources. Press Ctrl+C to stop.", len(sources))
    while True:
        results = run_once(sources, store, fetcher)
        if any(not r.skipped for r in results):
            on_results(results)
        sleep(_seconds_until_next_due(sources, store))


def _seconds_until_next_due(sources: list[SourceConfig], store: NoticeStore) -> float:
    now = utc_now()
    waits = []
    for src in sources:
        last = store.last_checked(src.name)
        due_at = (last or now) + timedelta(minutes=src.check_interval_minutes)
        waits.append((due_at - now).total_seconds())
    return max(30.0, min(waits, default=300.0))
