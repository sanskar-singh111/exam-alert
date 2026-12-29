"""Send sample alerts in the current layout to the OWNER chat only, each marked PREVIEW.

For checking how messages look on a phone before a deploy. The samples are made by the
app's own code (alerts, check-in, /help) in a throwaway database in a temporary folder:
the live database is never opened, and no one but the owner (TELEGRAM_CHAT_ID in .env)
is ever sent anything. Without --send it only prints the messages.

Run it where .env is, e.g. on the server:

    sudo -u examalert /opt/exam-alert/venv/bin/python /opt/exam-alert/scripts/send_preview.py
    sudo -u examalert /opt/exam-alert/venv/bin/python /opt/exam-alert/scripts/send_preview.py --send

The samples are (--only picks some, e.g. --only ibps,rbi: names that contain one of the words):
  1. an RRB alert on many regions (as read by someone with /region Mumbai, Patna)
  2. a UPSC alert
  3. an RRB alert with the "Update: previous entry" line
  4. an IBPS alert
  5. an IBPS alert for the Regional Rural Banks exam, whose title has "RRB" in it
  6. an RBI alert
  7. the daily check-in (with example numbers)
  8. /help as the owner sees it
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from exam_alert.alerts import IST, dispatch                        # noqa: E402
from exam_alert.commands import CommandHandler                      # noqa: E402
from exam_alert.config import SourceConfig, load_sources            # noqa: E402
from exam_alert.models import Notice, utc_now                       # noqa: E402
from exam_alert.scheduler import heartbeat_text                     # noqa: E402
from exam_alert.storage import NoticeStore                          # noqa: E402
from exam_alert.subscriptions import Access, Filters                # noqa: E402
from exam_alert.telegram import (Button, SendResult, TelegramNotifier, console_text,  # noqa: E402
                                 load_credentials)

DEFAULT_ENV = Path("/opt/exam-alert/.env")
SAMPLE_OWNER = 1   # chat ID inside the throwaway database only; never sent to


class _Collect:
    """Stands in for Telegram while the samples are made: keeps the messages, sends nothing."""

    def __init__(self):
        self.messages: list[tuple[str, Button | None]] = []

    def send(self, chat_id: int, text: str, button: Button | None = None) -> SendResult:
        self.messages.append((text, button))
        return SendResult(ok=True, message_id=len(self.messages))

    def edit(self, chat_id: int, message_id: int, text: str, button: Button | None = None) -> SendResult:
        return SendResult(ok=True, message_id=message_id)


class _ExampleDay(NoticeStore):
    """The throwaway database has no history, so the check-in gets numbers like a normal day's."""

    def stats_since(self, since: datetime) -> dict[str, int]:
        return {"checks": 2112, "checks_ok": 2112, "checks_failed": 0, "notices_found": 4,
                "notices_alerted": 4, "users": 37, "users_blocked": 2, "user_messages": 58}


def _region_page(src: SourceConfig) -> str:
    return src.url   # a page that opens, so the button can be tried


def build_samples(sources: list[SourceConfig], folder: Path) -> list[tuple[str, str, Button | None]]:
    """(name, text, button) of each sample, made by the app's own code."""
    rrb = {s.label: s for s in sources if s.board == "rrb"}
    upsc = next(s for s in sources if s.board == "upsc")
    now = utc_now()
    store = NoticeStore(folder / "preview.db", owner_chat_id=SAMPLE_OWNER)
    for s in sources:
        store.mark_baselined(s.name)
        store.record_check(s.name, ok=True, when=now)
    # The reader chose /region Mumbai, Patna: those come first, then the region it was found on.
    store.save_user(SAMPLE_OWNER, Filters(all=True, boards=["rrb", "upsc"],
                                          regions=[rrb["Mumbai"].name, rrb["Patna"].name]))
    access = Access(owner=SAMPLE_OWNER)
    out = _Collect()

    # 1. RRB, many regions: first found on Prayagraj, then on 17 more.
    title = "(06/2024) Selection List (19-12-2026)"
    first = rrb["Prayagraj"]
    store.add_new([Notice(title, _region_page(first), first.name, seen_at=now - timedelta(seconds=5),
                          category="Post-exam (answer keys, results)")])
    others = ["Mumbai", "Patna", "Ajmer", "Bhopal", "Chennai", "Kolkata", "Ranchi", "Jammu", "Malda",
              "Guwahati", "Siliguri", "Chandigarh", "Bilaspur", "Gorakhpur", "Ahmedabad", "Bengaluru",
              "Bhubaneswar"]
    store.add_new([Notice(title, _region_page(rrb[r]), rrb[r].name, seen_at=now,
                          category="Post-exam (answer keys, results)") for r in others])
    dispatch(store, out, sources, access, now=now)

    # 2. UPSC
    store.add_new([Notice("Final Result: Combined Defence Services Examination (II), 2026", upsc.url,
                          upsc.name, seen_at=now, board="upsc")])
    dispatch(store, out, sources, access, now=now)

    # 3. The same link already had older dated lines on that page: an update.
    siliguri = rrb["Siliguri"]
    link = _region_page(siliguri) + "#document-verification"
    store.add_new([Notice(f"(06/2024) Document Verification ({d})", link, siliguri.name,
                          seen_at=now - timedelta(days=40)) for d in ("31-10-2026", "15-11-2026")],
                  is_baseline=True)
    store.add_new([Notice("(06/2024) Document Verification (19-12-2026)", link, siliguri.name, seen_at=now)])
    dispatch(store, out, sources, access, now=now)

    # 4-6. IBPS (the second one is Regional Rural Banks, not Railways) and RBI. Real titles.
    ibps = next(s for s in sources if s.board == "ibps")
    rbi = next(s for s in sources if s.name == "RBI Results")
    for src, title, url in (
            (ibps, "CRP-PO/MTs-XVI: Corrigendum dated 24.12.2026 in connection with CRP-PO/MTs-XVI (24 Dec 2026)",
             "https://www.ibps.in/index.php/management-trainees-xvi/"),
            (ibps, "CRP-RRBs-XV: Scores of Online Preliminary Examination for CRP-RRBs-XV - Officers Scale I "
                   "(18 Dec 2026)", "https://www.ibps.in/index.php/rural-bank-xv/"),
            (rbi, "Scorecard and Cut-off Marks for Recruitment of Officers in Grade \u2018B\u2019 (DR) \u2013 General "
                  "Cadre - PY 2026 (29 Oct 2026)",
             "https://www.rbi.org.in/Scripts/Res_Ofcr_GRD_B_Gn_PH_II_2026.aspx")):
        store.add_new([Notice(title, url, src.name, seen_at=now, board=src.board)])
        dispatch(store, out, sources, access, now=now)
    store.close()

    day = _ExampleDay(folder / "preview.db", owner_chat_id=SAMPLE_OWNER)
    checkin = heartbeat_text(day, sources, datetime.now(IST).replace(hour=9, minute=0, second=0, microsecond=0))
    help_text = CommandHandler(day, sources, access, version="preview").handle(SAMPLE_OWNER, "/help")
    day.close()

    names = ["RRB alert, many regions", "UPSC alert", "RRB alert with the Update line", "IBPS alert",
             "IBPS alert, Regional Rural Banks", "RBI alert"]
    samples = [(name, text, button) for name, (text, button) in zip(names, out.messages)]
    if len(out.messages) != len(names):
        raise RuntimeError(f"expected {len(names)} sample alerts, made {len(out.messages)}")
    return samples + [("Daily check-in", checkin, None), ("/help (owner)", help_text, None)]


def marked(i: int, total: int, text: str) -> str:
    return f"<b>PREVIEW {i} of {total}</b>\n\n{text}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Send sample messages, marked PREVIEW, to the owner chat only.")
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV,
                        help=f".env with TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (default {DEFAULT_ENV})")
    parser.add_argument("--sources", type=Path, default=ROOT / "sources.yaml")
    parser.add_argument("--only", default="", help="comma-separated words; only samples whose name has one of them")
    parser.add_argument("--send", action="store_true", help="really send them (otherwise only print)")
    args = parser.parse_args()

    sources = load_sources(args.sources)
    with tempfile.TemporaryDirectory(prefix="exam-alert-preview-") as tmp:
        samples = build_samples(sources, Path(tmp))
    words = [w.strip().lower() for w in args.only.split(",") if w.strip()]
    if words:
        samples = [s for s in samples if any(w in s[0].lower() for w in words)]
        if not samples:
            print(f"No sample matches --only {args.only}.", file=sys.stderr)
            return 1
    total = len(samples)

    if not args.send:
        for i, (name, text, button) in enumerate(samples, 1):
            print(f"----- {i}. {name}\n{console_text(marked(i, total, text), button)}\n")
        print("Only printed. Add --send to send them to the owner chat.")
        return 0

    creds = load_credentials(args.env_file)
    if creds is None:
        print(f"No TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID in {args.env_file}.", file=sys.stderr)
        return 1
    owner = int(creds.chat_id)
    bot = TelegramNotifier(creds.token)
    for i, (name, text, button) in enumerate(samples, 1):
        result = bot.send(owner, marked(i, total, text), button=button)
        if not result.ok:
            print(f"{i}. {name}: not sent ({result.error}). Stopping.", file=sys.stderr)
            return 1
        print(f"{i}. {name}: sent to the owner chat (message {result.message_id})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
