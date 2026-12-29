"""Exam boards: the UPSC source, /exam, follows by exam name, and keeping existing users on RRB only."""

import json
import sqlite3

import pytest

from exam_alert.adapters.upsc import UpscWhatsNewAdapter
from exam_alert.alerts import dispatch
from exam_alert.boards import exams_in_title, parse_exams, upsc_category
from exam_alert.commands import CommandHandler
from exam_alert.config import ConfigError, SourceConfig, load_sources
from exam_alert.engine import check_source
from exam_alert.models import Notice, group_key, utc_now
from exam_alert.storage import SCHEMA_VERSION, NoticeStore
from exam_alert.subscriptions import Access, Filters

from .conftest import FakeFetcher, load_fixture
from .test_alerts import OWNER, SOURCES as RRB_SOURCES, FakeNotifier, url_for

UPSC_URL = "https://www.upsc.gov.in/home/"
UPSC = SourceConfig(name="UPSC", label="UPSC", url=UPSC_URL, selector="-", board="upsc",
                    adapter="upsc_whats_new")
SOURCES = RRB_SOURCES + [UPSC]
ALICE, BOB, CAROL, DAVE, ERIN = 2001, 2002, 2003, 2004, 2005

CDS = "Examination Notification: Combined Defence Services Examination (I), 2027"
NDA = "Marks of Recommended Candidates: National Defence Academy and Naval Academy Examination (I), 2026"
CSE = "e - Summon: Civil Services (Main) Examination, 2026"
# A UPSC title whose notice number looks exactly like an RRB CEN.
TRAP = "Examination Notification: Combined Defence Services Examination (I), 2027 - Notice No. 06/2024"
RRB_TITLE = "(06/2024) Exam Results (21-12-2026)"
POST = "Post-exam (answer keys, results)"


def upsc_notices(titles):
    return [Notice(t, f"https://www.upsc.gov.in/uploads/2026/12/doc-{i}.pdf", "UPSC", category=upsc_category(t),
                   board="upsc") for i, t in enumerate(titles)]


def rrb_notice(title=RRB_TITLE, region="Mumbai"):
    return Notice(title, url_for(region, "06/2024"), f"RRB {region}", category=POST)


@pytest.fixture
def store(tmp_path):
    s = NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER)
    for src in SOURCES:
        s.mark_baselined(src.name)
    yield s
    s.close()


def handed(store, chat):
    """Titles handed to a chat (pending or sent), by source."""
    return [(r[0], r[1]) for r in store.conn.execute(
        "SELECT n.source, n.title FROM deliveries d JOIN notices n ON n.id = d.notice_id WHERE d.chat_id = ?",
        (chat,))]


# --- the UPSC source ----------------------------------------------------------

def test_upsc_adapter_reads_the_whats_new_list_from_the_real_page():
    notices = UpscWhatsNewAdapter(UPSC, None).parse(load_fixture("upsc_home.html"), UPSC_URL)
    assert len(notices) == 55 and len({n.hash for n in notices}) == 55
    assert all(n.board == "upsc" and n.source == "UPSC" for n in notices)
    assert sum(n.url.startswith("https://www.upsc.gov.in/") for n in notices) >= 50   # e-Admit cards: upsconline
    assert all(n.url.startswith("https://") for n in notices)
    assert all(n.group_key.startswith("upsc|") for n in notices)
    by_title = {n.title: n for n in notices}
    cds = by_title["Examination Notification: Combined Defence Services Examination (I), 2027"]
    assert cds.url == "https://www.upsc.gov.in/latest-updates/examinations/22911"
    assert cds.category.startswith("Pre-exam")
    final = by_title["Final Result: Indian Economic Service - Indian Statistical Service Examination, 2026"]
    assert final.category.startswith("Post-exam")


def test_upsc_page_without_the_list_gives_no_notices_so_the_check_fails(store):
    assert UpscWhatsNewAdapter(UPSC, None).parse(b"<html><body>Maintenance</body></html>", UPSC_URL) == []
    fetcher = FakeFetcher({UPSC_URL: b"<html><body>Maintenance</body></html>"})
    result = check_source(UPSC, store, fetcher)      # baselined in the fixture
    assert result.error and "EmptyPage" in result.error


def test_upsc_first_check_is_a_silent_baseline_then_new_items_alert(tmp_path):
    with NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER) as s:
        page = load_fixture("upsc_home.html")
        first = check_source(UPSC, s, FakeFetcher({UPSC_URL: page}))
        assert first.baseline and s.count("UPSC", "baseline") == 55
        assert dispatch(s, FakeNotifier(), SOURCES, Access(owner=OWNER)).notices_alerted == 0
        extra = (b'<script>self.__next_f.push([1,"{\\"category\\":[\\"whats-new\\"],\\"id\\":\\"x1\\",'
                 b'\\"title\\":\\"Final Result: Combined Defence Services Examination (II), 2026\\",'
                 b'\\"date\\":\\"2026-12-20 10:00:00\\",\\"link\\":\\"/latest-updates/exam-documents/29001\\"}"])'
                 b'</script>')
        second = check_source(UPSC, s, FakeFetcher({UPSC_URL: page.replace(b"</body>", extra + b"</body>")}))
        assert [n.title for n in second.new] == ["Final Result: Combined Defence Services Examination (II), 2026"]
        notifier = FakeNotifier()
        dispatch(s, notifier, SOURCES, Access(owner=OWNER))
        (text,) = notifier.sent
        assert "Combined Defence Services Examination (II), 2026" in text
        assert text.startswith("<b>UPSC  |  Result</b>\n\n") and "Region" not in text
        assert notifier.buttons[0].url == "https://www.upsc.gov.in/latest-updates/exam-documents/29001"


def test_sources_yaml_has_upsc_and_unknown_boards_are_rejected(tmp_path):
    sources = load_sources("sources.yaml")
    assert [s.board for s in sources].count("rrb") == 21
    (upsc,) = [s for s in sources if s.board == "upsc"]
    assert upsc.adapter == "upsc_whats_new" and upsc.url == UPSC_URL
    bad = tmp_path / "s.yaml"
    bad.write_text("sources:\n  - {name: X, url: 'https://x.gov.in', selector: a, board: ssc}\n")
    with pytest.raises(ConfigError, match="unknown board"):
        load_sources(bad)


# --- exam names, stages and grouping ------------------------------------------

def test_exam_names_in_titles_and_typed_by_users():
    assert exams_in_title(CDS, "upsc") == {"upsc:cds", "upsc:cds:2027"}
    assert exams_in_title(NDA, "upsc") == {"upsc:nda", "upsc:nda:2026"}
    assert exams_in_title(CSE, "upsc") == {"upsc:cse", "upsc:cse:2026"}
    assert exams_in_title(CDS, "rrb") == set()
    assert parse_exams("cds 2027, NDA") == (["upsc:cds:2027", "upsc:nda"], "")
    assert parse_exams("upsc civil services") == (["upsc:cse"], "")
    assert parse_exams("CDS-I 2027") == (["upsc:cds:2027"], "")
    assert parse_exams("NTPC") == ([], "NTPC")


def test_upsc_stage_is_read_from_the_title():
    assert upsc_category(CDS).startswith("Pre-exam")
    assert upsc_category(CSE).startswith("Exam")
    assert upsc_category(NDA).startswith("Post-exam")
    assert upsc_category("Common mistakes done while filling OMR Sheet") is None


def test_upsc_stage_comes_from_the_words_before_the_colon():
    # Real titles: the post's name ('Trade Marks') says nothing about the stage.
    assert upsc_category("Rectt Test : 100 Posts of Examiner of Trade Marks & Geographical Indications").startswith("Exam")
    assert upsc_category("Addendum: 100 Posts of Examiner of Trade Marks & Geographical Indications").startswith("Pre-exam")
    assert upsc_category("Rectt Test : 03 Posts of Law Officer, Government of NCT of Delhi").startswith("Exam")
    assert upsc_category("Marks of Recommended Candidates: Civil Services Examination, 2026").startswith("Post-exam")
    # Nothing before the colon says it: the rest is read, but 'Trade Marks' never counts as marks.
    assert upsc_category("Examiner of Trade Marks: Interview Schedule").startswith("Exam")
    assert upsc_category("Notices: 100 Posts of Examiner of Trade Marks") is None


def test_group_keys_stay_as_before_for_rrb_and_never_mix_boards():
    assert group_key(RRB_TITLE) == "(06/2024) exam results (21-12-2026)"       # same as stored history
    assert group_key("Final Result", "upsc") == "upsc|final result"
    assert Notice("Final Result", "u", "RRB Mumbai").group_key != Notice("Final Result", "v", "UPSC",
                                                                         board="upsc").group_key


# --- who gets what ------------------------------------------------------------

def test_filters_by_board():
    rrb_all = Filters(all=True)
    assert rrb_all.matches(RRB_TITLE, "RRB Mumbai", POST) and not rrb_all.matches(CDS, "UPSC", None, "upsc")
    upsc_all = Filters(all=True, boards=["upsc"])
    assert upsc_all.matches(CSE, "UPSC", None, "upsc") and not upsc_all.matches(RRB_TITLE, "RRB Mumbai", POST)
    defence = Filters(all=True, boards=["defence"])
    assert defence.matches(CDS, "UPSC", None, "upsc") and defence.matches(NDA, "UPSC", None, "upsc")
    assert not defence.matches(CSE, "UPSC", None, "upsc")
    # A CEN follow never matches a UPSC title, even one with the same number in it.
    assert not Filters(cens=["06/2024"]).matches(TRAP, "UPSC", None, "upsc")
    assert not Filters(cens=["06/2024"], boards=["rrb", "upsc"], exams=["upsc:nda"]).matches(TRAP, "UPSC", None, "upsc")


def test_follows_narrow_only_their_own_board():
    f = Filters(boards=["rrb", "upsc"], exams=["upsc:cds"])
    assert f.matches(CDS, "UPSC", None, "upsc") and not f.matches(CSE, "UPSC", None, "upsc")
    assert f.matches(RRB_TITLE, "RRB Patna", POST)                  # RRB isn't narrowed by a UPSC follow
    year = Filters(boards=[], exams=["upsc:cds:2026"])
    assert not year.matches(CDS, "UPSC", None, "upsc")               # CDS 2027, not 2026
    # A followed exam reaches them even though UPSC isn't one of their boards.
    assert Filters(exams=["upsc:nda"]).matches(NDA, "UPSC", None, "upsc")


def test_region_is_rrb_only_and_unknown_upsc_stage_still_reaches_category_users():
    f = Filters(boards=["rrb", "upsc"], regions=["RRB Mumbai"], categories=["post"])
    assert f.matches(NDA, "UPSC", upsc_category(NDA), "upsc")      # region doesn't apply to UPSC
    assert not f.matches(CDS, "UPSC", upsc_category(CDS), "upsc")  # but the stage does (pre)
    assert f.matches("Notices: 22 Posts of Drugs Inspector", "UPSC", None, "upsc")   # stage unknown: sent
    assert not f.matches(RRB_TITLE, "RRB Patna", POST)


def test_old_filters_without_boards_are_rrb_only():
    old = Filters.from_json('{"all":true,"cens":[],"regions":[],"categories":[]}')
    assert old.boards == ["rrb"] and not old.matches(CDS, "UPSC", None, "upsc")
    assert Filters.from_json(Filters(boards=[]).to_json()).boards == []


# --- the upgrade: everyone who used the bot stays on RRB only -----------------

OLD_USERS = {   # filters exactly as stored before boards existed (schema v5)
    ALICE: {"all": True, "cens": [], "regions": [], "categories": []},
    BOB: {"all": False, "cens": [], "regions": [], "categories": ["post"]},
    CAROL: {"all": False, "cens": ["06/2024"], "regions": [], "categories": []},
    DAVE: {"all": False, "cens": [], "regions": ["RRB Mumbai"], "categories": []},
}


def make_v5_db(path):
    with NoticeStore(path, owner_chat_id=OWNER) as s:
        for src in SOURCES:
            s.mark_baselined(src.name)
    conn = sqlite3.connect(path)
    for chat, f in OLD_USERS.items():
        conn.execute("INSERT INTO users (chat_id, filters, created_at, updated_at) VALUES (?, ?, ?, ?)",
                     (chat, json.dumps(f, separators=(",", ":")), utc_now().isoformat(), utc_now().isoformat()))
    conn.execute("PRAGMA user_version = 5")
    conn.commit()
    conn.close()


def test_upgrade_writes_rrb_into_every_existing_users_filters(tmp_path):
    db = tmp_path / "vm.db"
    make_v5_db(db)
    with NoticeStore(db, owner_chat_id=OWNER) as s:
        assert s.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 7
        for chat, before in OLD_USERS.items():
            stored = json.loads(s.conn.execute("SELECT filters FROM users WHERE chat_id = ?", (chat,)).fetchone()[0])
            assert stored == {**before, "boards": ["rrb"]}
    with NoticeStore(db, owner_chat_id=OWNER) as s:   # opening again changes nothing
        assert s.get_user(ALICE).filters == Filters(all=True)


def test_existing_users_with_all_category_post_and_follow_get_zero_upsc_notices(tmp_path):
    """The promise of the upgrade: /all, /category post and /follow 06/2024 users get no UPSC notice at all."""
    db = tmp_path / "vm.db"
    make_v5_db(db)
    with NoticeStore(db, owner_chat_id=OWNER) as s:
        s.save_user(ERIN, Filters())                              # a new user: /start only
        all_upsc = UpscWhatsNewAdapter(UPSC, None).parse(load_fixture("upsc_home.html"), UPSC_URL)
        s.add_new(all_upsc + upsc_notices([TRAP]) + [rrb_notice()])
        access = Access(owner=OWNER, allowed=frozenset(OLD_USERS) | {ERIN})
        notifier = FakeNotifier()
        dispatch(s, notifier, SOURCES, access)

        upsc_titles = {n.title for n in all_upsc} | {TRAP}
        assert len(upsc_titles) == 56
        for chat in (ALICE, BOB, CAROL, DAVE, ERIN):
            got = handed(s, chat)
            assert [t for src, t in got if src == "UPSC"] == [], chat
            assert not any(t in text for t in upsc_titles for text in notifier.texts_for(chat)), chat
            assert "UPSC  |" not in "".join(notifier.texts_for(chat))
        # They still get their RRB notices exactly as before.
        for chat in (ALICE, BOB, CAROL, DAVE):
            assert handed(s, chat) == [("RRB Mumbai", RRB_TITLE)], chat
        assert handed(s, ERIN) == []
        # The owner gets everything, UPSC included.
        assert {t for src, t in handed(s, OWNER) if src == "UPSC"} == upsc_titles


# --- commands -----------------------------------------------------------------

@pytest.fixture
def bot(store):
    return CommandHandler(store, SOURCES, Access(owner=OWNER, allowed=frozenset({ALICE, BOB, CAROL})))


def filters(store, chat):
    return store.get_user(chat).filters


def test_exam_for_someone_who_gets_nothing_yet_means_every_notice_of_that_board(bot, store):
    bot.handle(ALICE, "/start")
    reply = bot.handle(ALICE, "/exam UPSC")
    assert "every notice from UPSC" in reply
    assert filters(store, ALICE) == Filters(all=True, boards=["upsc"])
    bot.handle(BOB, "/exam defence")
    assert filters(store, BOB) == Filters(all=True, boards=["defence"])
    assert "Every notice from Defence." in bot.handle(BOB, "/list")


def test_exam_adds_to_what_someone_already_gets(bot, store):
    bot.handle(ALICE, "/category post")
    assert "Added UPSC" in bot.handle(ALICE, "/exam upsc")
    assert filters(store, ALICE) == Filters(categories=["post"], boards=["rrb", "upsc"])
    assert "already have UPSC" in bot.handle(ALICE, "/exam upsc")
    assert "Removed RRB" in bot.handle(ALICE, "/unexam railways")
    assert filters(store, ALICE).boards == ["upsc"]
    assert "so you won't get alerts" in bot.handle(ALICE, "/unexam all")
    assert "every notice from RRB and UPSC" in bot.handle(ALICE, "/all")      # no board left: /all is all


def test_exam_lists_boards_and_rejects_unknown_ones(bot, store):
    listing = bot.handle(ALICE, "/exam")
    assert "<b>rrb</b>" in listing and "<b>upsc</b>" in listing and "<b>defence</b>" in listing
    assert "don't know the exam board “ssc”" in bot.handle(ALICE, "/exam ssc")
    assert "Which board?" in bot.handle(ALICE, "/unexam")
    assert store.get_user(ALICE) is None


def test_follow_by_exam_name(bot, store):
    reply = bot.handle(ALICE, "/follow cds 2027, nda")
    assert "Following CDS 2027, NDA &amp; NA." in reply and "isn't one of your boards" in reply
    assert filters(store, ALICE).exams == ["upsc:cds:2027", "upsc:nda"]
    bot.handle(ALICE, "/follow 06/2024")
    assert "Exams: CDS 2027, NDA &amp; NA (3/20)" in bot.handle(ALICE, "/list")
    assert "Stopped following CDS 2027" in bot.handle(ALICE, "/unfollow cds")
    assert "/exam upsc" in bot.handle(ALICE, "/follow upsc")
    assert "couldn't read “ntpcx”" in bot.handle(ALICE, "/follow ntpcx")
    bot.handle(ALICE, "/unfollow all")
    assert filters(store, ALICE).exams == [] and filters(store, ALICE).cens == []


def test_region_says_it_is_rrb_only(bot, store):
    bot.handle(ALICE, "/exam upsc")
    assert "RRB isn't one of your boards" in bot.handle(ALICE, "/region Mumbai")
    bot.handle(BOB, "/all")
    bot.handle(BOB, "/exam upsc")
    assert "Regions only apply to RRB notices." in bot.handle(BOB, "/region Mumbai")
    assert "don't know the region “upsc”" in bot.handle(BOB, "/region UPSC")       # not a region


def test_help_and_start_show_the_new_commands(bot):
    help_text = bot.handle(ALICE, "/help")
    for cmd in ("/exam upsc", "/unexam rrb", "/follow cds 2027", "/follow 06/2024", "/region Mumbai"):
        assert cmd in help_text
    start = bot.handle(ALICE, "/start")
    assert "RRB and UPSC" in start and "/exam upsc" in start and "/exam defence" in start


def test_rrb_alerts_look_the_same_with_upsc_configured(store):
    s = store
    s.add_new([Notice(RRB_TITLE, url_for(src.label, "06/2024"), src.name, category=POST) for src in RRB_SOURCES]
              + upsc_notices([CDS]))
    notifier = FakeNotifier()
    dispatch(s, notifier, SOURCES, Access(owner=OWNER))
    rrb, upsc = notifier.sent                      # one message each
    assert rrb.startswith("<b>RRB  |  Result</b>") and "\nRegions: All 21 regions\n" in rrb
    assert upsc.startswith("<b>UPSC  |  Notification</b>") and "Region" not in upsc


# --- the stage word on the first line of an alert -----------------------------

def test_every_rrb_kind_of_notice_gets_a_word_that_says_what_it_is():
    from exam_alert.boards import stage_label
    expected = {
        "Exam Results": "Result", "Selection List": "Selection list",
        "Objection Tracker": "Answer key",
        "E-Call Letters": "Admit card",
        "Notification": "Notification", "Indicative Notice": "Indicative notice",
        "Application (Special Notice)": "Application", "Special Notice on Examination": "Special notice",
        "City Intimation (Exam)": "Exam city", "Exam Schedule": "Exam schedule", "Mock Test Link": "Mock test",
        "Document Verification": "Document verification", "Medical Examination": "Medical exam",
        "Something New": "Notice",
    }
    for kind, label in expected.items():
        assert stage_label(f"(06/2024) {kind} (19-12-2026)") == label, kind
        assert stage_label(f"(RPF 01/2024) {kind} (19-12-2026)") == label, kind


def test_upsc_stage_word_comes_from_the_words_before_the_colon():
    from exam_alert.boards import stage_label
    assert stage_label("Final Result: Engineering Services (Main) Examination, 2026") == "Result"
    assert stage_label("Written Results: 07 posts of Scientist-B in Ministry of Earth Sciences") == "Result"
    assert stage_label("Marks of Recommended Candidates: Indian Economic Service, 2026") == "Marks"
    assert stage_label("Reserve List: Engineering Services (Main) Examination, 2025") == "Reserve list"
    assert stage_label("Provisional Answer Key: Combined Section Officers LDCE - 2026") == "Answer key"
    assert stage_label("e-Admit Card: Combined Section Officers LDCE - 2026") == "Admit card"
    assert stage_label("e - Summon: Civil Services (Main) Examination, 2026") == "Admit card"
    assert stage_label("Interview Schedule: Civil Services (Main) Examination, 2026") == "Interview schedule"
    assert stage_label("Examination Time Table: Engineering Services (Preliminary) Examination, 2027") \
        == "Exam schedule"
    assert stage_label(CDS) == "Notification"
    assert stage_label("Advertisement No. - 15 - 2026") == "Notification"
    assert stage_label("Rectt Test : 80 Posts of Assistant Provident Fund Commissioner") == "Recruitment test"
    # 'Trade Marks' after the colon is not marks; a kind nothing matches is a plain 'Notice'.
    assert stage_label("Addendum: 100 Posts of Examiner of Trade Marks & Geographical Indications") == "Addendum"
    assert stage_label("Notices: 22 Posts of Assistant Drugs Controller") == "Notice"
    assert stage_label("Common mistakes done while filling OMR Sheet") == "Notice"


def test_the_stage_word_does_not_change_who_gets_a_notice():
    from exam_alert.subscriptions import category_key
    # /category still follows the RRB tab: a Selection List under Post-exam stays 'post'.
    assert category_key("Post-exam (answer keys, results)") == "post"
    f = Filters(all=False, boards=["rrb"], categories=["post"])
    assert f.matches("(06/2024) Selection List (19-12-2026)", "RRB Mumbai", POST, "rrb")
    assert not f.matches("(06/2024) Selection List (19-12-2026)", "RRB Mumbai", "Exam (admit cards)", "rrb")
