"""Command line entry point: `python -m exam_alert`."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from . import PROJECT_ROOT
from .alerts import DispatchReport, dispatch
from .config import ConfigError, load_sources
from .engine import CheckResult, run_once
from .fetcher import Fetcher
from .lock import SingleInstance
from .logging_setup import redact_secret, setup_logging
from .storage import MigrationError, NoticeStore
from .subscriptions import Access, AccessError, max_users_from_env
from .telegram import ConsoleNotifier, RateLimiter, TelegramNotifier, load_credentials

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
          + (f", {report.edits_made} message(s) edited" if report.edits_made else "")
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

    creds = None
    if args.console:
        notifier = ConsoleNotifier()
        load_dotenv(args.env_file, override=False)
        owner_text = os.environ.get("TELEGRAM_CHAT_ID", "").strip() or "0"
    else:
        creds = load_credentials(args.env_file)
        if creds is None:
            log.error("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in %s "
                      "(see .env.example), or run with --console.", args.env_file)
            return EXIT_CONFIG
        redact_secret(creds.token)
        limiter = RateLimiter()   # shared by alerts and command replies
        notifier = TelegramNotifier(creds.token, limiter=limiter)
        owner_text = creds.chat_id
    try:
        access = Access.from_env(owner=int(owner_text))
        from .commands import DEFAULT_MAX_USERS
        max_users = max_users_from_env(DEFAULT_MAX_USERS)
    except ValueError as exc:   # AccessError, or a chat ID that isn't a number
        log.error("Config error: %s", exc if isinstance(exc, AccessError) else f"TELEGRAM_CHAT_ID: {exc}")
        return EXIT_CONFIG

    lock = SingleInstance(args.db.with_suffix(".lock"))
    if not lock.acquire():
        log.error("Another copy of exam_alert is already running with %s; exiting.", args.db)
        return EXIT_ALREADY_RUNNING

    fetcher = Fetcher()
    try:
        try:
            store = NoticeStore(args.db, owner_chat_id=access.owner)
        except MigrationError as exc:
            log.error("Database upgrade failed: %s", exc)
            return EXIT_CONFIG
        access.load(store.access_entries())   # the owner's /allow and /deny
        with store:
            if args.once:
                results = run_once(sources, store, fetcher, force=args.force)
                report = dispatch(store, notifier, sources, access)
                print_summary(results, report)
                checked = [r for r in results if not r.skipped]
                return 1 if checked and all(r.error for r in checked) else 0
            from .scheduler import Runner
            poller = None
            if creds is not None:
                from .commands import CommandHandler, Poller
                # Its own database connection and HTTP session: it runs on its own thread.
                command_store = NoticeStore(args.db, owner_chat_id=access.owner)
                poller = Poller(TelegramNotifier(creds.token, limiter=limiter), command_store,
                                CommandHandler(command_store, sources, access, max_users=max_users), access)
                log.info("Access mode: %s (%d chat(s) in .env, %d with /allow, %d denied); max %d users; code %s",
                         access.mode, len(access.allowed), len(access.granted), len(access.revoked),
                         max_users, poller.handler.version)
            runner = Runner(sources, store, fetcher, notifier, access, poller)
            from .healthcheck import HealthPinger, url_from_env
            health_url = url_from_env()
            if health_url:
                redact_secret(health_url)   # anyone with the URL could ping it
                runner.pinger = HealthPinger(health_url, runner.health)
            try:
                runner.run_forever()
            finally:
                if poller:
                    poller.store.close()
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
