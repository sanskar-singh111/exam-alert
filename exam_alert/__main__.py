"""Command line entry point: `python -m exam_alert [--once] [--force]`."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from . import PROJECT_ROOT
from .config import ConfigError, load_sources
from .engine import CheckResult, run_forever, run_once
from .fetcher import Fetcher
from .logging_setup import setup_logging
from .storage import NoticeStore

log = logging.getLogger("exam_alert")


def print_results(results: list[CheckResult]) -> None:
    checked = [r for r in results if not r.skipped]
    for r in checked:
        for n in r.new:
            print(f"\n[NEW] {n.source}\n      {n.title}\n      {n.url}", flush=True)

    new_total = sum(len(r.new) for r in checked)
    baseline = [r for r in checked if r.baseline]
    failed = [r for r in checked if r.error]
    skipped = len(results) - len(checked)
    print(
        f"\nChecked {len(checked)} source(s): {new_total} new notice(s)"
        + (f", {len(baseline)} baselined ({sum(r.total for r in baseline)} notices stored silently)" if baseline else "")
        + (f", {len(failed)} failed" if failed else "")
        + (f", {skipped} skipped (not due yet)" if skipped else ""),
        flush=True,
    )
    for r in failed:
        print(f"  FAILED {r.source}: {r.error}", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="exam_alert", description="Watch exam websites for new notices.")
    parser.add_argument("--once", action="store_true", help="check due sources one time and exit")
    parser.add_argument("--force", action="store_true",
                        help="with --once: check every source now, ignoring check_interval_minutes")
    parser.add_argument("--config", type=Path, default=PROJECT_ROOT / "sources.yaml")
    parser.add_argument("--db", type=Path, default=PROJECT_ROOT / "data" / "notices.db")
    parser.add_argument("--log-dir", type=Path, default=PROJECT_ROOT / "logs")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug output on console")
    args = parser.parse_args(argv)

    setup_logging(args.log_dir, verbose=args.verbose)
    try:
        sources = load_sources(args.config)
    except ConfigError as exc:
        log.error("Config error: %s", exc)
        return 2

    fetcher = Fetcher()
    with NoticeStore(args.db) as store:
        if args.once:
            results = run_once(sources, store, fetcher, force=args.force)
            print_results(results)
            checked = [r for r in results if not r.skipped]
            # Exit code 1 only if every checked source failed.
            return 1 if checked and all(r.error for r in checked) else 0
        try:
            run_forever(sources, store, fetcher, on_results=print_results)
        except KeyboardInterrupt:
            log.info("Stopped by user.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
