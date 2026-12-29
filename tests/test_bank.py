"""IBPS and RBI: reading their pages, follows by name, the bank group, and nobody getting them unasked.

'RRB' means two things here: the Railway boards (board 'rrb') and IBPS's Regional Rural Banks exam
('ibps:rrb'). Several tests make sure the two never mix.
"""

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

import exam_alert.adapters.html_list as html_list
from exam_alert.adapters import build_adapter
from exam_alert.alerts import dispatch
from exam_alert.boards import (BOARDS, category_from_title, exam_label, exams_in_title, parse_exams, stage_label)
from exam_alert.commands import RRB_MEANINGS, CommandHandler
from exam_alert.config import load_sources
from exam_alert.engine import check_source
from exam_alert.models import Notice, utc_now
from exam_alert.scheduler import plan_start_times
from exam_alert.storage import NoticeStore
from exam_alert.subscriptions import Access, Filters, category_key

from .conftest import FakeFetcher, load_fixture
from .test_alerts import OWNER, FakeNotifier
from .test_boards import (ALICE, BOB, CAROL, CDS, DAVE, ERIN, OLD_USERS, RRB_TITLE, handed, make_v5_db, rrb_notice,
                          upsc_notices)

LIVE = {s.name: s for s in load_sources("sources.yaml")}    # the real configuration
SOURCES = list(LIVE.values())
IBPS, RBI_VAC, RBI_RES = LIVE["IBPS"], LIVE["RBI Vacancies"], LIVE["RBI Results"]
IBPS_UPD = LIVE["IBPS Updates"]
BANK = [IBPS, IBPS_UPD, RBI_VAC, RBI_RES]
PAGES = {IBPS.url: load_fixture("ibps_home.html"), IBPS_UPD.url: load_fixture("ibps_updates.html"), RBI_VAC.url: load_fixture("rbi_vacancies.html"),
         RBI_RES.url: load_fixture("rbi_results.html")}
CAPTCHA = b"<html><body><b>What code is in the image?</b> Your support ID is: 1.</body></html>"

# Real titles from ibps.in (the RRB one from 18 Dec 2026).
IBPS_RRB = "CRP-RRBs-XV: Scores of Online Preliminary Examination for CRP-RRBs-XV - Officers Scale I (18 Dec 2026)"
IBPS_PO = "CRP-PO/MTs-XVI: Corrigendum dated 24.12.2026 in connection with CRP-PO/MTs-XVI (24 Dec 2026)"
IBPS_CSA = "CRP-CSA-XVI: Result Status of Online Preliminary Examination for CRP-CSA-XVI (17 Dec 2026)"
IBPS_SPL = "CRP-SPL-XVI: Corrigendum dated 24.12.2026 in connection with CRP-SPL-XVI (24 Dec 2026)"
RBI_B = "Scorecard and Cut-off Marks for Recruitment of Officers in Grade ‘B’ (DR) – General Cadre - PY 2026 (29 Oct 2026)"
RBI_ASST = "Recruitment for the Post of Assistant – PY 2025: Display of Roll Number of Finally Selected Candidates"


class Clock29Dec:
    """The day the pages were saved; each page is read a second after the one before, as in real life."""
    reads = 0

    @classmethod
    def now(cls):
        cls.reads += 1
        return datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc) + timedelta(seconds=cls.reads)


@pytest.fixture(autouse=True)
def the_day_the_pages_were_saved(monkeypatch):
    monkeypatch.setattr(html_list, "utc_now", Clock29Dec.now)


@pytest.fixture
def store(tmp_path):
    s = NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER)
    for src in SOURCES:
        s.mark_baselined(src.name)
    yield s
    s.close()


@pytest.fixture
def bot(store):
    return CommandHandler(store, SOURCES, Access(owner=OWNER, mode="public"))


def parse(src, page=None):
    return build_adapter(src, None).parse(page or PAGES[src.url], base_url=src.url)


def bank_notices():
    return [replace(n, silent=False) for src in BANK for n in parse(src)] + [
        Notice(IBPS_RRB, "https://www.ibps.in/index.php/rural-bank-xv/", "IBPS", board="ibps")]


def filters(store, chat):
    return store.get_user(chat).filters


# --- reading the pages --------------------------------------------------------

def test_ibps_cards_become_readable_titles_with_a_date_and_a_stage():
    notices = parse(IBPS)
    assert [n.title for n in notices] == [
        IBPS_PO, IBPS_SPL,
        "CRP-CSA-XVI: Corrigendum dated 23.12.2026 in connection with CRP-CSA-XVI (23 Dec 2026)",
        "CRP-CSA-XVI: Updated Vacancies as on 23.12.2026 for Common Recruitment Process for CRP-CSA-XVI (23 Dec 2026)"]
    assert notices[0].url == "https://www.ibps.in/index.php/management-trainees-xvi/"
    assert all(n.board == "ibps" and not n.silent and category_key(n.category) == "pre" for n in notices)


def test_rbi_pages_keep_every_row_and_silence_only_contract_posts():
    vacancies, results = parse(RBI_VAC), parse(RBI_RES)
    assert (len(vacancies), len(results)) == (10, 20)
    assert [n.title for n in vacancies if not n.silent] == [
        "Recruitment for the Post of Officers in Grade ‘A’ (Direct Recruit-DR) (On Probation-OP) (General) in Combined "
        "Seniority Group (CSG) Cadre - Panel Year (PY) - 2026 in Reserve Bank of India (RBI) (4 Dec 2026)"]
    silent = [n.title for n in results if n.silent]
    assert len(silent) == 3 and all("Engagement" in t for t in silent)
    assert {category_key(n.category) for n in vacancies} == {"pre"}
    assert {category_key(n.category) for n in results} == {"post"}
    # These rows start with an empty link; the real one is used.
    score = next(n for n in results if n.title == RBI_B)
    assert score.url == "https://www.rbi.org.in/Scripts/Res_Ofcr_GRD_B_Gn_PH_II_2026.aspx"
    # The same title on two dates is two notices.
    patna = [n for n in vacancies if "Patna" in n.title]
    assert len(patna) == 2 and len({n.group_key for n in patna}) == 2


def test_an_old_ibps_card_that_moves_up_is_recorded_without_an_alert(store):
    page = PAGES[IBPS.url]
    check_source(IBPS, store, FakeFetcher({IBPS.url: page}))
    old = page.replace(b"Posted on 24 Dec, 2026", b"Posted on 10 Dec, 2026").replace(b"24.12.2026", b"10.12.2026")
    result = check_source(IBPS, store, FakeFetcher({IBPS.url: old}))
    assert result.error is None and result.new == []
    fresh = page.replace(b"Posted on 24 Dec, 2026", b"Posted on 28 Dec, 2026").replace(b"24.12.2026", b"28.12.2026")
    assert len(check_source(IBPS, store, FakeFetcher({IBPS.url: fresh})).new) == 2


# --- the two IBPS pages are one source of alerts ------------------------------

SCORES = "Scores of Online Preliminary Examination for CRP-RRBs-XV - Officers Scale I"
RRB_PAGE = "https://www.ibps.in/index.php/rural-bank-xv/"


def home_page(*cards):
    return "".join(f'<div class="custom-card"><a href="{url}"><h3 class="heading-details">{head}</h3></a>'
                   f'<span class="crpdate">Posted on {day}</span><p class="sub-heading">{text}</p></div>'
                   for head, day, text, url in cards).encode()


def updates_page(*rows):
    return ('<div class="elementor-shortcode">' + "".join(
        f'<a href="{url}"><div class="detail-list"><div class="detail-first-heading">{day}</div>'
        f'<div class="detail-second-heading">{text}</div></div></a>' for day, text, url in rows) + "</div>").encode()


@pytest.fixture
def ibps_bot(store):
    """Checks one IBPS page at a given minute and sends what is due, like the live bot."""
    store.save_user(ALICE, Filters(all=True, boards=["ibps"]))
    store.save_user(BOB, Filters(boards=[], exams=["ibps:rrb"]))
    notifier = FakeNotifier()
    start = utc_now()

    def check(src, page, minute=0):
        assert check_source(src, store, FakeFetcher({src.url: page})).error is None
        report = dispatch(store, notifier, SOURCES, Access(owner=OWNER, mode="public"),
                          now=start + timedelta(minutes=minute))
        assert report.edits_made == 0
        return notifier
    return check


def test_the_real_ibps_pages_show_the_same_notices_under_the_same_key():
    home, updates = parse(IBPS), parse(IBPS_UPD)
    assert (len(home), len(updates)) == (4, 23)
    assert {n.group_key for n in home} <= {n.group_key for n in updates}
    assert len({n.group_key for n in updates}) == 23
    assert sum(not n.silent for n in updates) == 5              # the 4 cards, and one they had already lost
    assert "Scores of Online Preliminary Examination for CRP-CSA-XVI (23 Dec 2026)" in [n.title for n in updates]


@pytest.mark.parametrize("home_first", [True, False])
@pytest.mark.parametrize("gap", [0, 10, 24 * 60, 4 * 24 * 60])   # minutes; long after the 3 hour edit window too
def test_a_notice_on_both_ibps_pages_is_alerted_once(ibps_bot, home_first, gap):
    pages = [(IBPS, home_page(("CRP-RRBs-XV", "28 Dec, 2026", SCORES, RRB_PAGE))),
             # other spacing, dash and link, as the site's own entries sometimes have
             (IBPS_UPD, updates_page(("28 Dec 26", SCORES.replace("CRP-RRBs", "CRP- RRBs").replace(" - ", " – "),
                                      RRB_PAGE.replace("https", "http"))))]
    first, second = pages if home_first else pages[::-1]
    ibps_bot(*first)
    notifier = ibps_bot(*second, minute=gap)
    for chat in (OWNER, ALICE, BOB):
        assert len(notifier.texts_for(chat)) == 1, chat
    assert notifier.edits == []


def test_the_updates_page_catches_what_the_four_cards_missed(ibps_bot):
    ibps_bot(IBPS, home_page(("CRP-RRBs-XV", "28 Dec, 2026", SCORES, RRB_PAGE)))
    notifier = ibps_bot(IBPS_UPD, updates_page(
        ("28 Dec 26", SCORES, RRB_PAGE), ("28 Dec 26", "Online Exam Call Letter for CRP-SPL-XVI", "https://www.ibps.in/s"),
        ("01 Jul 26", "Notification for Common Recruitment Process for CRP- PO/MTs-XVI", "https://www.ibps.in/p")), 5)
    assert len(notifier.texts_for(ALICE)) == 2 and "Call Letter for CRP-SPL-XVI" in notifier.texts_for(ALICE)[-1]
    assert len(notifier.texts_for(BOB)) == 1                     # follows IBPS RRB only


def test_similar_ibps_notices_stay_apart(ibps_bot):
    texts = ["Call Letter for Scale I & II", "Call Letter for Scale III", "Call Letter for Scale I"]
    notifier = ibps_bot(IBPS, home_page(*[("CRP-RRBs-XV", "28 Dec, 2026", t, RRB_PAGE) for t in texts],
                                        ("CRP-RRBs-XV", "27 Dec, 2026", texts[0], RRB_PAGE)))
    assert len(notifier.texts_for(ALICE)) == 4


def test_ibps_is_checked_every_5_minutes_without_squeezing_the_rrb_pages():
    assert (IBPS.check_interval_minutes, IBPS_UPD.check_interval_minutes) == (5, 15)
    starts = sorted(plan_start_times(SOURCES, {}, utc_now()).values())
    assert min((b - a).total_seconds() for a, b in zip(starts, starts[1:])) > 30


@pytest.mark.parametrize("title, silent", [
    ("Recruitment for Internal Audit Officers", False), ("Recruitment for International Relations Officers", False),
    ("Examination on Contraction of Credit", False), ("Recruitment for Consultancy Cell Officers", False),
    ("Selection of Interns", True), ("Summer Internship 2027", True), ("Young Professional", True),
    ("Doctors on Contractual Basis", True), ("Part- Time Medical Consultants", True), ("Pharmacists, Mumbai", True),
])
def test_rbi_exclusions_match_whole_words_only(title, silent):
    page = f'<table class="tablebg"><tr><td><a href="x.aspx?Id=1">{title}</a></td></tr></table>'.encode()
    assert [n.silent for n in parse(RBI_VAC, page)] == [silent]


def test_contract_posts_are_never_alerted_and_do_not_make_the_page_look_empty(store):
    page = PAGES[RBI_VAC.url]
    only_contract = page.replace("Recruitment for the Post of Officers in Grade ‘A’".encode(), b"Engagement of Pharmacist")
    result = check_source(RBI_VAC, store, FakeFetcher({RBI_VAC.url: only_contract}))
    assert result.error is None and result.total == 10 and result.new == []
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES, Access(owner=OWNER))
    assert notifier.sent == [] and store.count("RBI Vacancies", "baseline") == 10


def test_a_captcha_page_counts_as_a_failed_check(store):
    result = check_source(RBI_RES, store, FakeFetcher({RBI_RES.url: CAPTCHA}))
    assert result.error and "EmptyPage" in result.error and store.count("RBI Results") == 0


def test_the_first_check_of_each_new_source_is_silent(tmp_path):
    with NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER) as s:
        s.save_user(ALICE, Filters(all=True, boards=["rrb", "upsc", "ibps", "rbi", "bank"]))
        for src in BANK:
            assert check_source(src, s, FakeFetcher(PAGES)).baseline
            assert check_source(src, s, FakeFetcher(PAGES)).new == []
        notifier = FakeNotifier()
        dispatch(s, notifier, SOURCES, Access(owner=OWNER, mode="public"))
        assert notifier.attempts == 0 and s.count(status="baseline") == 57


# --- stage words --------------------------------------------------------------

@pytest.mark.parametrize("text, label, stage", [
    ("Online Exam Call Letter for CRP-RRBs-XV-Officer Scale-I, II & III", "Admit card", "exam"),
    ("Scores of Online Preliminary Examination for CRP-RRBs-XV - Officers Scale I", "Result", "post"),
    ("Result Status of Online Preliminary Examination for CRP-CSA-XVI", "Result", "post"),
    ("Online Registration for CRP-PO/MTs-XVII", "Notification", "pre"),
    ("Detailed Notification for CRP-SPL-XVII", "Notification", "pre"),
    ("Updated Vacancies as on 23.12.2026 for Common Recruitment Process for CRP-CSA-XVI", "Vacancies", "pre"),
    ("Corrigendum dated 24.12.2026 in connection with CRP-PO/MTs-XVI", "Corrigendum", "pre"),
    ("Provisional Allotment for CRP-PO/MTs-XV", "Allotment", "post"),
    ("Provisional Allotment under Reserve List for CRP-PO/MTs-XV", "Reserve list", "post"),
    ("Interview Call Letter for candidates shortlisted for CRP-SPL-XVI", "Admit card", "exam"),
    ("Tentative Calendar of Online CRP for RRBs and PSBs", "Exam schedule", "pre"),
    ("Link for Capturing Aadhaar Consent / Aadhaar Number for CRP-RRBs-XV", "Notice", None),
])
def test_ibps_stage_words(text, label, stage):
    title = f"CRP-X: {text} (24 Dec 2026)"
    assert stage_label(title, "ibps") == label
    assert category_key(category_from_title(title, "ibps")) == stage


def test_rbi_stage_words():
    assert stage_label(RBI_B, "rbi") == "Result" and stage_label(RBI_ASST, "rbi") == "Result"
    assert stage_label("Recruitment for the Post of Officers in Grade ‘A’ - PY 2026", "rbi") == "Notification"
    assert stage_label("Extension of last date for submission of Application - Assistant", "rbi") == "Last date extended"


# --- exam names, and RRB versus RRB -------------------------------------------

def test_exams_are_recognised_in_real_titles():
    assert exams_in_title(IBPS_PO, "ibps") == {"ibps:po"}
    assert exams_in_title(IBPS_CSA, "ibps") == {"ibps:clerk"}
    assert exams_in_title(IBPS_SPL, "ibps") == {"ibps:so"}
    assert exams_in_title(IBPS_RRB, "ibps") == {"ibps:rrb"}
    assert exams_in_title(RBI_B, "rbi") == {"rbi:gradeb"}
    assert exams_in_title(RBI_ASST, "rbi") == {"rbi:assistant"}
    assert exams_in_title("Recruitment of Assistant Manager (Rajbhasha) in Grade ‘A’", "rbi") == set()


def test_exam_names_people_type():
    assert parse_exams("ibps po, clerk so") == (["ibps:po", "ibps:clerk", "ibps:so"], "")
    assert parse_exams("RBI Grade-B, assistant") == (["rbi:gradeb", "rbi:assistant"], "")
    for text in ("ibps rrb", "IBPS-RRB", "ibps rrbs", "rrb po", "RRB Clerk", "regional rural banks"):
        assert parse_exams(text) == (["ibps:rrb"], ""), text
    assert parse_exams("ibps po 2027, cds 2027") == (["ibps:po", "upsc:cds:2027"], "")     # no year for bank exams
    assert parse_exams("rrb") == ([], "rrb")               # never guessed
    assert exam_label("ibps:rrb") == "IBPS RRB (Regional Rural Banks)"


def test_railway_rrb_and_ibps_rrb_never_match_each_other():
    railway_all, railway_cen = Filters(all=True), Filters(cens=["06/2024"])
    for f in (railway_all, railway_cen, Filters(regions=["RRB Mumbai"]), Filters(categories=["post"])):
        assert not f.matches(IBPS_RRB, "IBPS", None, "ibps")
    follower = Filters(boards=[], exams=["ibps:rrb"])
    assert follower.matches(IBPS_RRB, "IBPS", None, "ibps")
    for title in (RRB_TITLE, "RRB Regional Rural Bank (06/2024) Exam Results"):    # even with the words in it
        assert not follower.matches(title, "RRB Mumbai", None, "rrb")
    assert not follower.matches(IBPS_PO, "IBPS", None, "ibps")


def test_typing_rrb_alone_changes_nothing_and_explains_both(bot, store):
    for command in ("/follow rrb", "/follow RRBs", "/exam ibps rrb", "/exam IBPS-RRB"):
        assert bot.handle(ALICE, command).startswith(RRB_MEANINGS), command
        assert store.get_user(ALICE) is None, command
    bot.handle(ALICE, "/exam rrb, ibps")
    assert filters(store, ALICE).boards == ["rrb", "ibps"]           # with a comma: both boards
    assert "/unfollow ibps rrb" in bot.handle(ALICE, "/unexam ibps rrb")
    assert filters(store, ALICE).boards == ["rrb", "ibps"]
    assert "Following IBPS RRB (Regional Rural Banks)." in bot.handle(BOB, "/follow ibps rrb")
    assert filters(store, BOB).exams == ["ibps:rrb"] and filters(store, BOB).cens == []


def test_an_ibps_rrb_alert_says_it_is_not_railways(store):
    store.add_new([Notice(IBPS_RRB, "https://www.ibps.in/x", "IBPS", board="ibps"), rrb_notice(),
                   Notice(IBPS_PO, "https://www.ibps.in/y", "IBPS", board="ibps")])
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES, Access(owner=OWNER))
    ibps_rrb = next(t for t in notifier.sent if "CRP-RRBs" in t)
    assert ibps_rrb.startswith("<b>IBPS  |  Result</b>") and "Region:" not in ibps_rrb
    assert "\nRRB here: Regional Rural Banks, not Railways\n" in ibps_rrb
    assert sum("Regional Rural Banks" in t for t in notifier.sent) == 1


# --- commands -----------------------------------------------------------------

def test_exam_bank_is_ibps_and_rbi_only(bot, store):
    bot.handle(ALICE, "/start")
    assert "every notice from Bank (IBPS and RBI)" in bot.handle(ALICE, "/exam bank")
    f = filters(store, ALICE)
    assert f == Filters(all=True, boards=["bank"])
    assert f.matches(IBPS_PO, "IBPS", None, "ibps") and f.matches(RBI_B, "RBI Results", None, "rbi")
    assert not f.matches(CDS, "UPSC", None, "upsc") and not f.matches(RRB_TITLE, "RRB Mumbai", None, "rrb")
    reply = bot.handle(ALICE, "/follow ibps po")
    assert "isn't one of your boards" not in reply                  # it's part of bank
    f = filters(store, ALICE)
    assert f.matches(IBPS_PO, "IBPS", None, "ibps") and not f.matches(IBPS_CSA, "IBPS", None, "ibps")
    assert f.matches(RBI_B, "RBI Results", None, "rbi")             # the follow narrows IBPS only


def test_follow_bank_exams(bot, store):
    reply = bot.handle(ALICE, "/follow rbi grade b 2026")
    assert "Following RBI Grade B." in reply and "without a year" in reply and "/exam rbi would add" in reply
    assert filters(store, ALICE).exams == ["rbi:gradeb"]
    assert "is an exam, not a board" in bot.handle(ALICE, "/exam ibps po")
    assert "/exam ibps" in bot.handle(ALICE, "/follow ibps")
    assert "Stopped following RBI Grade B" in bot.handle(ALICE, "/unfollow grade b")
    listing = bot.handle(ALICE, "/exam")
    assert all(f"<b>{b}</b>" in listing for b in ("rrb", "upsc", "ibps", "rbi", "defence", "bank"))


def test_help_start_and_unofficial_note_name_the_new_boards(bot):
    from exam_alert import PROJECT_ROOT
    from exam_alert.commands import PRIVACY_TEXT, TERMS_TEXT, UNOFFICIAL, WELCOME_ALLOWED
    start, help_text = bot.handle(ALICE, "/start"), bot.handle(ALICE, "/help")
    assert "RRB, UPSC, IBPS and RBI" in start and "/exam bank" in start and "/follow ibps po" in help_text
    texts = [UNOFFICIAL, TERMS_TEXT] + [(PROJECT_ROOT / n).read_text(encoding="utf-8")
                                        for n in ("README.md", "PRIVACY.md", "TERMS.md", "scripts/set_bot_profile.py")]
    for text in texts:
        assert "IBPS" in text and "RBI" in text
    assert "/exam bank" in WELCOME_ALLOWED and "up to 8" in PRIVACY_TEXT


# --- existing users get nothing from the new boards ---------------------------

def test_existing_users_get_zero_ibps_and_rbi_notices_unless_they_choose_them(tmp_path):
    """Everyone from before, plus people who had added UPSC, defence, exams and every board there was."""
    db = tmp_path / "vm.db"
    make_v5_db(db)
    with NoticeStore(db, owner_chat_id=OWNER) as s:
        for src in SOURCES:
            s.mark_baselined(src.name)
        before = {ERIN: Filters(),
                  3001: Filters(all=True, boards=["rrb", "upsc"]),                      # /exam all, before this
                  3002: Filters(boards=["rrb", "upsc", "defence"], categories=["pre", "exam", "post"]),
                  3003: Filters(boards=[], exams=["upsc:cds", "upsc:cse"], cens=["06/2024"]),
                  3004: Filters(boards=["upsc"], regions=["RRB Mumbai"])}
        for chat, f in before.items():
            s.save_user(chat, f)
        existing = [*OLD_USERS, *before]
        s.save_user(4001, Filters(all=True, boards=["bank"]))                           # these two chose them
        s.save_user(4002, Filters(boards=[], exams=["ibps:rrb"]))
        stored = {c: s.conn.execute("SELECT filters FROM users WHERE chat_id = ?", (c,)).fetchone()[0] for c in existing}

        bank = bank_notices()
        assert len(bank) == 58                                     # contract posts and old ones included
        s.add_new(bank + upsc_notices([CDS]) + [rrb_notice()])
        notifier = FakeNotifier()
        dispatch(s, notifier, SOURCES, Access(owner=OWNER, mode="public"))

        for chat in existing:
            assert [x for x in handed(s, chat) if x[0] in {b.name for b in BANK}] == [], chat
            assert not any(t.startswith(("<b>IBPS", "<b>RBI")) for t in notifier.texts_for(chat)), chat
            assert s.conn.execute("SELECT filters FROM users WHERE chat_id = ?", (chat,)).fetchone()[0] == stored[chat]
        for chat in (ALICE, BOB, CAROL, DAVE, 3001):
            assert ("RRB Mumbai", RRB_TITLE) in handed(s, chat), chat                   # what they had still works
        assert ("UPSC", CDS) in handed(s, 3001) and ("UPSC", CDS) in handed(s, 3003)
        assert len(handed(s, 4001)) == 58 and ("IBPS", IBPS_RRB) in handed(s, 4002)
        assert all("RRBs" in title for _, title in handed(s, 4002)) and len(handed(s, 4002)) == 3
        assert json.loads(stored[ALICE])["boards"] == ["rrb"]
    assert set(BOARDS) == {"rrb", "upsc", "ibps", "rbi"}


# --- the preview script --------------------------------------------------------

def test_preview_samples_include_ibps_rrb_and_rbi(tmp_path):
    from scripts.send_preview import build_samples
    samples = {name: text for name, text, _ in build_samples(SOURCES, tmp_path)}
    assert samples["IBPS alert"].startswith("<b>IBPS  |  Corrigendum</b>")
    assert "not Railways" in samples["IBPS alert, Regional Rural Banks"]
    assert samples["RBI alert"].startswith("<b>RBI  |  Result</b>") and len(samples) == 8
