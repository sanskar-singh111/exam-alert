"""Command line entry point: `python -m exam_alert`."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from . import PROJECT_ROOT
from .alerts import DispatchReport, dispatch
from .config import ConfigError, load_sources
from .engine import CheckResult, run_once
from .fetcher import Fetcher
from .lock import SingleInstance
from .logging_setup import redact_secret, setup_logging
from .storage import NoticeStore
from .telegram import ConsoleNotifier, TelegramNotifier, load_credentials

log = logging.getLogger("exam_alert")

EXIT_CONFIG = 2
EXIT_ALREADY_RUNNING = 3


def print_summary(results: list[CheckResult], report: DispatchReport) -> None:
    checked = [r for r in results if not r.skipped]
    baseline = [r for r in checked if r.baseline]
    failed = [r for r in checked if r.error]
    new_rows = sum(len(r.new) for r in checked)
    parts = [f"Checked {len(checked)} source(s)", f"{new_rows} new row(s)"]
    if baseline:
        parts.append(f"{len(baseline)} baselined ({sum(r.total for r in baseline)} notices stored silently)")
    if failed:
        parts.append(f"{len(failed)} failed")
    if len(results) > len(checked):
        parts.append(f"{len(results) - len(checked)} skipped (not due yet)")
    print("\n" + ", ".join(parts), flush=True)
    print(f"Alerts: {report.notices_alerted} notice(s) in {report.messages_sent} message(s)"
          + (f", {report.notices_waiting} waiting for the rest of the cycle" if report.notices_waiting else "")
          + (f", {report.merged} duplicate row(s) merged" if report.merged else "")
          + (f", {report.failed_messages} message(s) FAILED (will retry)" if report.failed_messages else ""),
          flush=True)
    for r in failed:
        print(f"  FAILED {r.source}: {r.error}", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="exam_alert", description="Watch exam websites for new notices.")
    parser.add_argument("--once", action="store_true", help="check due sources one time, send alerts, exit")
    parser.add_argument("--force", action="store_true",
                        help="with --once: check every source now, ignoring check_interval_minutes")
    parser.add_argument("--console", action="store_true",
                        help="print alerts here instead of sending them to Telegram")
    parser.add_argument("--config", type=Path, default=PROJECT_ROOT / "sources.yaml")
    parser.add_argument("--db", type=Path, default=PROJECT_ROOT / "data" / "notices.db")
    parser.add_argument("--env-file", type=Path, default=PROJECT_ROOT / ".env")
    parser.add_argument("--log-dir", type=Path, default=PROJECT_ROOT / "logs")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug output on console")
    parser.add_argument("-q", "--quiet", action="store_true", help="only warnings on console (for services)")
    args = parser.parse_args(argv)

    setup_logging(args.log_dir, verbose=args.verbose, quiet=args.quiet)
    try:
        sources = load_sources(args.config)
    except ConfigError as exc:
        log.error("Config error: %s", exc)
        return EXIT_CONFIG

    if args.console:
        notifier = ConsoleNotifier()
    else:
        creds = load_credentials(args.env_file)
        if creds is None:
            log.error("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in %s "
                      "(see .env.example), or run with --console.", args.env_file)
            return EXIT_CONFIG
        redact_secret(creds.token)
        notifier = TelegramNotifier(creds)

    lock = SingleInstance(args.db.with_suffix(".lock"))
    if not lock.acquire():
        log.error("Another copy of exam_alert is already running with %s; exiting.", args.db)
        return EXIT_ALREADY_RUNNING

    fetcher = Fetcher()
    try:
        with NoticeStore(args.db) as store:
            if args.once:
                results = run_once(sources, store, fetcher, force=args.force)
                report = dispatch(store, notifier, sources)
                print_summary(results, report)
                checked = [r for r in results if not r.skipped]
                return 1 if checked and all(r.error for r in checked) else 0
            from .scheduler import Runner
            Runner(sources, store, fetcher, notifier).run_forever()
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
