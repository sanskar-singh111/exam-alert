"""Title grouping, the alert layout, and alert-only-after-confirmed-send."""

from datetime import timedelta

import pytest

from exam_alert.alerts import (BUTTON_TEXT, LAYOUT, cycle_complete, dispatch, format_regions, group_notices,
                               outbox_messages)
from exam_alert.config import SourceConfig
from exam_alert.models import Notice, utc_now
from exam_alert.storage import NoticeStore, OutboxItem
from exam_alert.subscriptions import Access
from exam_alert.telegram import MESSAGE_LIMIT, SendResult, utf16_len

REGIONS = ["Ahmedabad", "Ajmer", "Bengaluru", "Bhopal", "Bhubaneswar", "Bilaspur", "Chandigarh",
           "Chennai", "Gorakhpur", "Guwahati", "Jammu", "Kolkata", "Malda", "Mumbai", "Muzaffarpur",
           "Patna", "Prayagraj", "Ranchi", "Secunderabad", "Siliguri", "Thiruvananthapuram"]
SOURCES = [SourceConfig(name=f"RRB {r}", label=r, url=f"https://rrb.indianrailways.gov.in/{r.lower()}",
                        selector="a", check_interval_minutes=15) for r in REGIONS]
T0 = utc_now() - timedelta(minutes=5)
OWNER = 1000
ACCESS = Access(owner=OWNER)


def sent(store, chat=OWNER):
    return store.count_deliveries(chat, "sent")


def merged(store, chat=OWNER):
    return store.count_deliveries(chat, "merged")


def pending(store, chat=OWNER):
    """Rows still waiting for this chat (not yet handed out, or handed out and unsent)."""
    return store.count(status="pending") + store.count_deliveries(chat, "pending")


def url_for(region: str, cen: str = "07/2026") -> str:
    return f"https://rrb.indianrailways.gov.in/getdata?loc={region.lower()}&cenum={cen}&category=Exam%20Results"


def national(title: str, regions=REGIONS, seen_at=T0, category="Post-exam") -> list[Notice]:
    return [Notice(title=title, url=url_for(r), source=f"RRB {r}", seen_at=seen_at, category=category)
            for r in regions]


class FakeNotifier:
    """Records what would be sent or edited. `outcomes` / `edit_outcomes` let a test make calls fail.

    `sent` / `edits` hold the owner's messages; `sent_to` / `edits_to` every chat's.
    `buttons` / `edit_buttons` hold the button of each of those (None = no button).
    `blocked_chats` answer 403 like a user who blocked the bot.
    """

    def __init__(self, outcomes=None, edit_outcomes=None, first_id=100, blocked_chats=()):
        self.outcomes = list(outcomes or [])
        self.edit_outcomes = list(edit_outcomes or [])
        self.sent: list[str] = []
        self.edits: list[tuple[int, str]] = []
        self.sent_to: list[tuple[int, str]] = []
        self.edits_to: list[tuple[int, int, str]] = []
        self.buttons: list = []
        self.edit_buttons: list = []
        self.attempts = 0
        self.edit_attempts = 0
        self.first_id = first_id
        self.blocked_chats = set(blocked_chats)

    def send(self, chat_id, text, button=None):
        self.attempts += 1
        assert utf16_len(text) <= MESSAGE_LIMIT
        if chat_id in self.blocked_chats:
            return SendResult(ok=False, error="403 Forbidden: bot was blocked by the user",
                              permanent=True, blocked=True)
        result = (self.outcomes.pop(0) if self.outcomes
                  else SendResult(ok=True, message_id=self.first_id + self.attempts))
        if result.ok:
            self.sent_to.append((chat_id, text))
            self.buttons.append(button)
            if chat_id == OWNER:
                self.sent.append(text)
        return result

    def edit(self, chat_id, message_id, text, button=None):
        self.edit_attempts += 1
        assert utf16_len(text) <= MESSAGE_LIMIT
        if chat_id in self.blocked_chats:
            return SendResult(ok=False, error="403 Forbidden: bot was blocked by the user",
                              permanent=True, blocked=True)
        result = self.edit_outcomes.pop(0) if self.edit_outcomes else SendResult(ok=True, message_id=message_id)
        if result.ok:
            self.edits_to.append((chat_id, message_id, text))
            self.edit_buttons.append(button)
            if chat_id == OWNER:
                self.edits.append((message_id, text))
        return result

    def texts_for(self, chat_id):
        return [t for c, t in self.sent_to if c == chat_id]

    def edits_for(self, chat_id):
        return [(m, t) for c, m, t in self.edits_to if c == chat_id]


def fail(permanent=False):
    return SendResult(ok=False, error="503 Service Unavailable" if not permanent else "400 bad", permanent=permanent)


@pytest.fixture
def store(tmp_path):
    s = NoticeStore(tmp_path / "n.db", owner_chat_id=OWNER)
    for src in SOURCES:
        s.mark_baselined(src.name)
    yield s
    s.close()


def check_all(store, when=None, sources=SOURCES):
    for src in sources:
        store.record_check(src.name, ok=True, when=when or utc_now())


# --- grouping -------------------------------------------------------------

def test_same_title_on_21_regions_is_one_group(store):
    store.add_new(national("(07/2026) Exam Results (16-11-2026)"))
    groups = group_notices(store.pending_notices(), [s.name for s in SOURCES])
    assert len(groups) == 1
    g = groups[0]
    assert g.sources == [s.name for s in SOURCES]        # config order
    assert len(g.row_ids) == 21
    assert g.category == "Post-exam"


def test_grouping_ignores_cosmetic_title_differences_but_not_real_ones(store):
    store.add_new([
        Notice("(07/2026) Exam Results (16-11-2026)", url_for("Mumbai"), "RRB Mumbai", seen_at=T0),
        Notice("  (07/2026)  EXAM results (16-11-2026) ", url_for("Patna"), "RRB Patna", seen_at=T0),
        Notice("(07/2026) Exam Results (17-11-2026)", url_for("Ajmer"), "RRB Ajmer", seen_at=T0),
    ])
    groups = group_notices(store.pending_notices(), [s.name for s in SOURCES])
    assert sorted(len(g.sources) for g in groups) == [1, 2]


def test_region_list_formatting():
    assert format_regions(REGIONS, 21) == "All 21 regions"
    assert format_regions(["Chandigarh"], 21) == "Chandigarh"
    assert format_regions(["Chandigarh", "Mumbai"], 21) == "Chandigarh, Mumbai"
    assert format_regions(REGIONS[:20], 21) == "Ahmedabad, Ajmer, Bengaluru +17 more"


# --- the layout -------------------------------------------------------------

def test_alert_layout_board_and_stage_then_title_then_facts(store):
    store.add_new(national("(06/2024) Selection List (19-12-2026)", regions=["Prayagraj", "Mumbai", "Patna"]))
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES, ACCESS)
    header, blank, title, blank2, *facts = notifier.sent[0].split("\n")
    assert header == "<b>RRB  |  Selection list</b>"
    assert (blank, blank2) == ("", "")
    assert title == "(06/2024) Selection List (19-12-2026)"
    assert facts[0] == "Regions: Mumbai, Patna, Prayagraj"
    assert facts[1].startswith("Found: ") and "IST" not in facts[1] and len(facts) == 2
    # The link is a button, never in the text.
    assert "href" not in notifier.sent[0] and "http" not in notifier.sent[0]
    button = notifier.buttons[0]
    assert button.text == BUTTON_TEXT == "Open notice"
    assert button.url == url_for("Mumbai")


def test_regions_list_the_readers_own_first_then_where_it_was_found_then_the_rest():
    from exam_alert.alerts import Catalog, NoticeGroup, ordered_regions
    catalog = Catalog.from_sources(SOURCES)
    names = [f"RRB {r}" for r in ("Ajmer", "Mumbai", "Patna", "Prayagraj", "Bhopal", "Chennai")]
    g = NoticeGroup(key="k", title="t", category=None, url="u", first_seen=T0, sources=names,
                    first_source="RRB Prayagraj")
    assert ordered_regions(g, catalog) == ["Prayagraj", "Ajmer", "Bhopal", "Chennai", "Mumbai", "Patna"]
    assert ordered_regions(g, catalog, ["RRB Patna", "RRB Mumbai", "RRB Kolkata"]) == \
        ["Patna", "Mumbai", "Prayagraj", "Ajmer", "Bhopal", "Chennai"]          # Kolkata: not on this notice
    assert ordered_regions(g, catalog, ["RRB Prayagraj"]) == ["Prayagraj", "Ajmer", "Bhopal", "Chennai",
                                                              "Mumbai", "Patna"]


def test_each_chat_sees_its_own_regions_first_and_all_21_stays_all_21(store):
    from exam_alert.subscriptions import Filters
    store.save_user(OWNER, Filters(all=True, boards=["rrb"], regions=["RRB Patna", "RRB Mumbai"]))
    store.add_new([Notice("(06/2024) Exam Results (19-12-2026)", url_for("Prayagraj"), "RRB Prayagraj",
                          seen_at=T0 - timedelta(minutes=1))])
    store.add_new(national("(06/2024) Exam Results (19-12-2026)", regions=["Ajmer", "Mumbai", "Patna", "Ranchi"]))
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES, ACCESS)
    assert "\nRegions: Patna, Mumbai, Prayagraj +2 more\n" in notifier.sent[0]
    assert notifier.buttons[0].url == url_for("Prayagraj")          # the button opens where it was found
    store.add_new(national("(07/2024) Exam Results (19-12-2026)"))
    dispatch(store, notifier, SOURCES, ACCESS)
    assert "\nRegions: All 21 regions\n" in notifier.sent[1]


def test_one_region_says_region_and_the_button_has_a_working_link(store):
    store.add_new(national("(05/2026) E-Call Letters (19-11-2026)", regions=["Malda"]))
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES, ACCESS)
    assert notifier.sent[0].startswith("<b>RRB  |  Admit card</b>")
    assert "\nRegion: Malda\n" in notifier.sent[0]
    assert notifier.buttons[0].url.startswith("https://rrb.indianrailways.gov.in/getdata?loc=malda&")


def test_each_notice_is_its_own_message(store):
    for i in range(5):
        store.add_new([Notice(f"({i:02d}/2026) Exam Results (19-12-2026)", url_for("Mumbai", f"{i:02d}/2026"),
                              "RRB Mumbai", seen_at=T0 + timedelta(seconds=i))])
    notifier = FakeNotifier()
    report = dispatch(store, notifier, SOURCES, ACCESS)
    assert report.messages_sent == 5 and report.notices_alerted == 5
    assert [t.split("\n")[2] for t in notifier.sent] == [f"({i:02d}/2026) Exam Results (19-12-2026)"
                                                         for i in range(5)]   # oldest first
    assert all(t.count("Exam Results") == 1 for t in notifier.sent)
    assert [b.url for b in notifier.buttons] == [url_for("Mumbai", f"{i:02d}/2026") for i in range(5)]
    assert sent(store) == 5 and pending(store) == 0
    layouts = {r[0] for r in store.conn.execute("SELECT layout FROM alert_messages")}
    assert layouts == {LAYOUT}


def test_several_failing_sources_are_one_warning_and_a_check_in_is_its_own_message():
    def item(i, kind, source=None, detail=None):
        return OutboxItem(id=i, kind=kind, source=source, detail=detail, created_at=T0, wait_for_cycle=True)
    down = '{"failures": 5, "error": "ConnectionError: timed out", "since": "%s"}' % T0.isoformat()
    labels = {f"RRB {r}": r for r in REGIONS}
    msgs = outbox_messages([item(1, "source_down", "RRB Mumbai", down), item(2, "heartbeat", detail="check-in"),
                            item(3, "source_down", "RRB Patna", down)], labels)
    assert [m.outbox_ids for m in msgs] == [[1, 3], [2]]
    assert msgs[0].text.startswith("<b>Warning: 2 sources are failing</b>\n\n<b>Mumbai</b>\n5 failed checks")
    one = outbox_messages([item(1, "source_down", "RRB Mumbai", down)], labels)[0].text
    assert one.startswith("<b>Warning: Mumbai is failing</b>\n\nFailed checks: 5 in a row\nSince: ")
    # 21 regions failing with long errors: split into parts, each part carries its own items.
    long = '{"failures": 5, "error": "%s", "since": "%s"}' % ("x" * 400, T0.isoformat())
    many = outbox_messages([item(i, "source_down", f"RRB {r}", long) for i, r in enumerate(REGIONS)], labels)
    assert len(many) > 1 and all(utf16_len(m.text) <= MESSAGE_LIMIT for m in many)
    assert sorted(i for m in many for i in m.outbox_ids) == list(range(21))
    assert "(part 1/" in many[0].text


def test_long_title_is_truncated_so_a_message_always_fits(store):
    store.add_new([Notice("A" * 5000, url_for("Mumbai"), "RRB Mumbai", seen_at=T0)])
    check_all(store)
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES, ACCESS)
    assert len(notifier.sent) == 1 and "…" in notifier.sent[0]


# --- dispatch: one alert per notice ---------------------------------------

def test_national_notice_becomes_one_alert_listing_all_regions(store):
    store.add_new(national("(07/2026) Exam Results (16-11-2026)"))
    check_all(store)
    notifier = FakeNotifier()
    report = dispatch(store, notifier, SOURCES, ACCESS)

    assert report.messages_sent == 1 and report.notices_alerted == 1
    text = notifier.sent[0]
    assert text.startswith("<b>RRB  |  Result</b>")
    assert "(07/2026) Exam Results (16-11-2026)" in text
    assert "Regions: All 21 regions" in text
    assert notifier.buttons == [notifier.buttons[0]] and notifier.buttons[0].url == url_for("Ahmedabad")
    assert sent(store) == 21           # every region row is tracked as sent
    assert pending(store) == 0


def test_first_sighting_on_one_region_is_sent_immediately(store):
    # Only Chandigarh has been checked since the notice appeared; nothing waits for the rest.
    check_all(store, when=T0 - timedelta(minutes=10))
    store.add_new(national("CEN 05/2026 Admit Card", regions=["Chandigarh"], seen_at=utc_now()))
    store.record_check("RRB Chandigarh", ok=True)
    notifier = FakeNotifier()

    report = dispatch(store, notifier, SOURCES, ACCESS)
    assert report.messages_sent == 1 and report.notices_alerted == 1
    assert "Region: Chandigarh" in notifier.sent[0]
    row = store.conn.execute("SELECT chat_id, state, message_id FROM deliveries").fetchone()
    assert row["chat_id"] == OWNER and row["state"] == "sent" and row["message_id"] == 101
    saved = store.conn.execute("SELECT message_id, last_text FROM alert_messages").fetchone()
    assert saved["message_id"] == 101 and saved["last_text"] == notifier.sent[0]


def test_more_regions_edit_the_same_message_instead_of_a_new_alert(store):
    now = utc_now()
    store.add_new(national("CEN 05/2026 Admit Card", regions=["Chandigarh"], seen_at=now))
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES, ACCESS, now=now)

    store.add_new(national("CEN 05/2026 Admit Card", regions=["Mumbai"], seen_at=now + timedelta(seconds=43)))
    report = dispatch(store, notifier, SOURCES, ACCESS, now=now + timedelta(seconds=45))
    assert len(notifier.sent) == 1                       # still one alert
    assert report.merged == 1 and report.edits_made == 1
    message_id, text = notifier.edits[0]
    assert message_id == 101
    assert "Regions: Chandigarh, Mumbai" in text
    assert text.splitlines()[:3] == notifier.sent[0].splitlines()[:3]    # same header and title
    assert text.splitlines()[4:] == ["Regions: Chandigarh, Mumbai"] + notifier.sent[0].splitlines()[5:]
    assert "CEN 05/2026 Admit Card" in text
    # Every edit sends the button again (an edit without it would remove it).
    assert notifier.edit_buttons == notifier.buttons and notifier.edit_buttons[0].text == "Open notice"

    dispatch(store, notifier, SOURCES, ACCESS, now=now + timedelta(minutes=10))
    assert len(notifier.edits) == 1                      # nothing changed: no edit


def test_edits_are_debounced_to_one_per_two_minutes(store):
    now = utc_now()
    store.add_new(national("CEN 06/2026 Result", regions=["Ahmedabad"], seen_at=now))
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES, ACCESS, now=now)

    t = now
    for region in ["Ajmer", "Bengaluru", "Bhopal", "Bhubaneswar"]:     # a new region every 43 s
        t += timedelta(seconds=43)
        store.add_new(national("CEN 06/2026 Result", regions=[region], seen_at=t))
        dispatch(store, notifier, SOURCES, ACCESS, now=t)
    # t+43s: edit; +86s, +129s: too soon; +172s: 2 min after the first edit, edit again.
    edit_times = len(notifier.edits)
    assert edit_times == 2
    assert "Ahmedabad, Ajmer, Bengaluru +2 more" in notifier.edits[-1][1]

    report = dispatch(store, notifier, SOURCES, ACCESS, now=t + timedelta(seconds=30))
    assert report.edits_waiting == 0 and len(notifier.edits) == 2     # already up to date


def test_pending_change_waits_for_the_gap_then_is_sent(store):
    now = utc_now()
    store.add_new(national("CEN 06/2026 Result", regions=["Ahmedabad"], seen_at=now))
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES, ACCESS, now=now)
    store.add_new(national("CEN 06/2026 Result", regions=["Ajmer"], seen_at=now))
    dispatch(store, notifier, SOURCES, ACCESS, now=now + timedelta(seconds=10))          # edit 1
    store.add_new(national("CEN 06/2026 Result", regions=["Bengaluru"], seen_at=now))
    report = dispatch(store, notifier, SOURCES, ACCESS, now=now + timedelta(seconds=70))
    assert report.edits_waiting == 1 and len(notifier.edits) == 1
    report = dispatch(store, notifier, SOURCES, ACCESS, now=now + timedelta(seconds=131))
    assert report.edits_made == 1 and "Ahmedabad, Ajmer, Bengaluru" in notifier.edits[-1][1]


def test_new_region_within_three_hours_is_an_edit(store):
    now = utc_now()
    store.add_new(national("CEN 07/2026 Result", regions=["Patna"], seen_at=now))
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES, ACCESS, now=now)

    t = now + timedelta(hours=2, minutes=59)
    store.add_new(national("CEN 07/2026 Result", regions=["Ranchi"], seen_at=t))
    report = dispatch(store, notifier, SOURCES, ACCESS, now=t)
    assert len(notifier.sent) == 1 and report.late_regions == 0
    assert report.edits_made == 1 and "Patna, Ranchi" in notifier.edits[0][1]


def test_new_region_after_three_hours_gets_a_short_separate_alert(store):
    now = utc_now()
    store.add_new(national("CEN 07/2026 Result", regions=["Patna"], seen_at=now))
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES, ACCESS, now=now)

    later = now + timedelta(hours=3, minutes=1)
    store.add_new(national("CEN 07/2026 Result", regions=["Ranchi"], seen_at=later))
    report = dispatch(store, notifier, SOURCES, ACCESS, now=later)
    assert notifier.edits == [] and len(notifier.sent) == 2
    assert report.late_regions == 1 and report.merged == 0
    late = notifier.sent[1]
    assert late.startswith("<b>RRB  |  Result</b>")
    assert late.splitlines()[-1].startswith("Late region: first alerted ")
    assert "Region: Ranchi" in late and "Patna" not in late
    assert "loc=ranchi" in notifier.buttons[1].url       # that region's own link
    assert sent(store) == 2

    # More regions within 3 h of the late alert are edited into IT, not the original.
    t = later + timedelta(minutes=5)
    store.add_new(national("CEN 07/2026 Result", regions=["Secunderabad"], seen_at=t))
    report = dispatch(store, notifier, SOURCES, ACCESS, now=t)
    assert len(notifier.sent) == 2 and report.edits_made == 1
    message_id, text = notifier.edits[0]
    assert message_id == 102
    assert "Regions: Ranchi, Secunderabad" in text and "Late region: first alerted" in text
    assert notifier.edit_buttons[0] == notifier.buttons[1]


def test_region_already_recorded_never_alerts_again(store):
    now = utc_now()
    store.add_new(national("CEN 07/2026 Result", regions=["Patna"], seen_at=now))
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES, ACCESS, now=now)
    store.add_new(national("CEN 07/2026 Result", regions=["Ranchi"], seen_at=now))   # edited in
    dispatch(store, notifier, SOURCES, ACCESS, now=now + timedelta(minutes=1))
    assert len(notifier.edits) == 1

    # Hours later both regions list the same title again with a different link.
    later = now + timedelta(hours=5)
    for region in ["Patna", "Ranchi"]:
        store.add_new([Notice("CEN 07/2026 Result", url_for(region) + "&v=2", f"RRB {region}", seen_at=later,
                              category="Post-exam")])
    report = dispatch(store, notifier, SOURCES, ACCESS, now=later)
    assert len(notifier.sent) == 1 and report.late_regions == 0 and report.merged == 2


def test_title_known_only_from_baseline_never_alerts(store):
    store.add_new([Notice("Old notice", url_for("Mumbai"), "RRB Mumbai", seen_at=T0)], is_baseline=True)
    later = utc_now() + timedelta(hours=5)
    store.add_new([Notice("Old notice", url_for("Patna"), "RRB Patna", seen_at=later)])
    notifier = FakeNotifier()
    report = dispatch(store, notifier, SOURCES, ACCESS, now=later)
    assert notifier.attempts == 0 and report.silent == 1


def test_late_region_alert_is_sent_once_even_across_a_failure_and_restart(tmp_path):
    db = tmp_path / "n.db"
    now = utc_now()
    later = now + timedelta(hours=4)
    with NoticeStore(db, owner_chat_id=OWNER) as s:
        for src in SOURCES:
            s.mark_baselined(src.name)
        s.add_new(national("CEN 10/2026 Result", regions=["Mumbai"], seen_at=now))
        dispatch(s, FakeNotifier(), SOURCES, ACCESS, now=now)
        s.add_new(national("CEN 10/2026 Result", regions=["Patna"], seen_at=later))
        broken = FakeNotifier(outcomes=[fail()])
        dispatch(s, broken, SOURCES, ACCESS, now=later)
        assert broken.sent == [] and pending(s) == 1

    with NoticeStore(db, owner_chat_id=OWNER) as s:                       # restart; Telegram works again
        n = FakeNotifier(first_id=500)
        assert s.add_new(national("CEN 10/2026 Result", regions=["Mumbai", "Patna"], seen_at=later)) == []
        dispatch(s, n, SOURCES, ACCESS, now=later + timedelta(minutes=1))
        assert len(n.sent) == 1 and "Region: Patna" in n.sent[0]

    with NoticeStore(db, owner_chat_id=OWNER) as s:                       # another restart: nothing to send
        n = FakeNotifier(first_id=600)
        dispatch(s, n, SOURCES, ACCESS, now=later + timedelta(minutes=2))
        assert n.attempts == 0 and n.edit_attempts == 0


# --- "Update: previous entry" ---------------------------------------------

LINK = "https://rrb.indianrailways.gov.in/getdata?loc=siliguri&cenum=06/2024&category=Document%20Verification"


def test_redated_link_says_update_with_the_most_recent_older_date(store):
    store.add_new([Notice(f"(06/2024) Document Verification ({d})", LINK, "RRB Siliguri", seen_at=T0)
                   for d in ("31-08-2026", "15-11-2026", "04-09-2026")], is_baseline=True)
    store.add_new([Notice("(06/2024) Document Verification (21-11-2026)", LINK, "RRB Siliguri")])
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES, ACCESS)
    assert "\nUpdate: previous entry 15 Nov" in notifier.sent[0]
    assert notifier.sent[0].count("Update:") == 1


def test_dates_leave_out_the_year_only_when_it_is_this_year():
    from datetime import date
    from exam_alert.alerts import fmt_day
    assert fmt_day(date(2026, 11, 15), today=date(2026, 12, 19)) == "15 Nov"
    assert fmt_day(date(2025, 12, 30), today=date(2026, 1, 2)) == "30 Dec 2025"


def test_no_update_line_for_a_new_link_or_other_region_or_newer_date(store):
    store.add_new([
        Notice("(06/2024) Document Verification (15-11-2026)", LINK, "RRB Siliguri", seen_at=T0),
        Notice("(06/2024) Document Verification (15-11-2026)", LINK.replace("siliguri", "ajmer"),
               "RRB Ajmer", seen_at=T0),
        Notice("(02/2025) Selection List (30-11-2026)", LINK + "&x", "RRB Siliguri", seen_at=T0),
    ], is_baseline=True)
    store.add_new([
        Notice("(08/2025) Document Verification (23-11-2026)", LINK + "&new", "RRB Siliguri"),  # new link
        Notice("(06/2024) Document Verification (21-11-2026)", LINK.replace("siliguri", "patna"),
               "RRB Patna"),                                               # same title, other region's link
        Notice("(02/2025) Selection List (25-11-2026)", LINK + "&x", "RRB Siliguri"),  # older than existing
    ])
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES, ACCESS)
    assert notifier.sent and all("Update:" not in m for m in notifier.sent)


def test_update_line_survives_edits(store):
    now = utc_now()
    store.add_new([Notice("(06/2026) Special Notice (06-11-2026)", url_for(r, "06/2026"), f"RRB {r}",
                          seen_at=T0) for r in ("Malda", "Mumbai")], is_baseline=True)
    store.add_new([Notice("(06/2026) Special Notice (26-11-2026)", url_for("Malda", "06/2026"), "RRB Malda",
                          seen_at=now)])
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES, ACCESS, now=now)
    assert "\nUpdate: previous entry 6 Nov" in notifier.sent[0]
    store.add_new([Notice("(06/2026) Special Notice (26-11-2026)", url_for("Mumbai", "06/2026"), "RRB Mumbai",
                          seen_at=now)])
    dispatch(store, notifier, SOURCES, ACCESS, now=now + timedelta(minutes=1))
    assert "Malda, Mumbai" in notifier.edits[0][1] and "\nUpdate: previous entry 6 Nov" in notifier.edits[0][1]


def test_failed_edits_are_logged_and_never_resend(store, caplog):
    now = utc_now()
    store.add_new(national("CEN 08/2026 Result", regions=["Jammu"], seen_at=now))
    notifier = FakeNotifier(edit_outcomes=[
        SendResult(ok=False, error="429 Too Many Requests", retry_after=300),        # rate limited
        SendResult(ok=False, error="ConnectionError: reset"),                         # network
        SendResult(ok=False, error="400 Bad Request: message to edit not found", permanent=True),
    ])
    dispatch(store, notifier, SOURCES, ACCESS, now=now)
    store.add_new(national("CEN 08/2026 Result", regions=["Kolkata"], seen_at=now))

    with caplog.at_level("WARNING"):
        r1 = dispatch(store, notifier, SOURCES, ACCESS, now=now + timedelta(seconds=10))
    assert r1.edits_failed == 1 and "Could not edit message 101" in caplog.text
    # Rate limit asked for 300 s, so 3 minutes later it still waits.
    r2 = dispatch(store, notifier, SOURCES, ACCESS, now=now + timedelta(minutes=3))
    assert notifier.edit_attempts == 1 and r2.edits_waiting == 1
    r3 = dispatch(store, notifier, SOURCES, ACCESS, now=now + timedelta(minutes=6))       # network error
    assert r3.edits_failed == 1 and notifier.edit_attempts == 2
    r4 = dispatch(store, notifier, SOURCES, ACCESS, now=now + timedelta(minutes=9))       # message deleted
    assert r4.edits_failed == 1 and notifier.edit_attempts == 3
    # Permanent failure: never tried again, and never a second alert.
    store.add_new(national("CEN 08/2026 Result", regions=["Malda"], seen_at=now))
    dispatch(store, notifier, SOURCES, ACCESS, now=now + timedelta(minutes=20))
    assert notifier.edit_attempts == 3 and len(notifier.sent) == 1
    assert sent(store) == 1 and merged(store) == 2
    row = store.conn.execute("SELECT closed, last_error FROM alert_messages").fetchone()
    assert row["closed"] == 1 and "not found" in row["last_error"]


def test_no_duplicate_after_restart_and_edits_continue(tmp_path):
    db = tmp_path / "n.db"
    now = utc_now()
    with NoticeStore(db, owner_chat_id=OWNER) as s:
        for src in SOURCES:
            s.mark_baselined(src.name)
        s.add_new(national("CEN 09/2026 Result", regions=["Mumbai"], seen_at=now))
        first = FakeNotifier()
        dispatch(s, first, SOURCES, ACCESS, now=now)
        assert len(first.sent) == 1

    # Restart: a fresh process, same database. The notice is seen again on Mumbai
    # (already stored) and for the first time on Patna.
    with NoticeStore(db, owner_chat_id=OWNER) as s:
        again = national("CEN 09/2026 Result", regions=["Mumbai", "Patna"], seen_at=now + timedelta(minutes=1))
        assert [n.source for n in s.add_new(again)] == ["RRB Patna"]
        second = FakeNotifier(first_id=500)
        report = dispatch(s, second, SOURCES, ACCESS, now=now + timedelta(minutes=1))
        assert second.sent == [] and second.attempts == 0
        assert report.edits_made == 1 and second.edits[0][0] == 101
        assert "Mumbai, Patna" in second.edits[0][1]


def test_late_region_after_an_old_style_alert_is_tracked_without_edit(store):
    # Alerts sent before message editing existed have no saved message to edit.
    store.add_new(national("Old alert", regions=["Mumbai"], seen_at=T0))
    store.hand_out(lambda rows, users: ([], {r.id: [OWNER] for r in rows}))
    with store.conn:
        store.conn.execute("UPDATE deliveries SET state = 'sent', message_id = 7, delivered_at = ?",
                           (T0.isoformat(),))
    store.add_new(national("Old alert", regions=["Patna"], seen_at=utc_now()))
    notifier = FakeNotifier()
    report = dispatch(store, notifier, SOURCES, ACCESS)
    assert report.merged == 1 and notifier.attempts == 0 and notifier.edit_attempts == 0


def test_region_posting_later_does_not_alert_again(store):
    store.add_new(national("CEN 02/2026 Result", regions=REGIONS[:20]))
    check_all(store)
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES, ACCESS)
    assert len(notifier.sent) == 1

    # The 21st region posts the same notice an hour later: same message, edited.
    store.add_new(national("CEN 02/2026 Result", regions=[REGIONS[20]], seen_at=utc_now()))
    check_all(store)
    report = dispatch(store, notifier, SOURCES, ACCESS)
    assert len(notifier.sent) == 1 and report.merged == 1
    assert merged(store) == 1
    assert "All 21 regions" in notifier.edits[0][1]


def test_title_already_in_baseline_is_not_alerted(store):
    store.add_new([Notice("Existing notice", url_for("Mumbai"), "RRB Mumbai", seen_at=T0)], is_baseline=True)
    store.add_new([Notice("Existing notice", url_for("Patna"), "RRB Patna", seen_at=T0)])
    check_all(store)
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES, ACCESS)
    assert notifier.sent == []
    assert store.count(status="silent") == 1


# --- dispatch: alerted only after a confirmed send ------------------------

def test_failed_send_stays_pending_and_is_sent_exactly_once_later(store):
    store.add_new(national("CEN 09/2025 Result"))
    check_all(store)

    broken = FakeNotifier(outcomes=[fail()])
    report = dispatch(store, broken, SOURCES, ACCESS)
    assert report.failed_messages == 1 and broken.sent == []
    assert pending(store) == 21 and sent(store) == 0

    working = FakeNotifier()
    dispatch(store, working, SOURCES, ACCESS)
    assert len(working.sent) == 1
    assert sent(store) == 21

    again = FakeNotifier()
    dispatch(store, again, SOURCES, ACCESS)       # nothing left: never sent twice
    assert again.attempts == 0


def test_partial_failure_marks_only_the_confirmed_message(store):
    titles = [f"Notice {i:02d} " + "y" * 600 for i in range(12)]   # needs ~3 messages
    for t in titles:
        store.add_new([Notice(t, url_for("Mumbai") + f"&n={t[:9]}", "RRB Mumbai", seen_at=T0)])
    check_all(store)

    first = FakeNotifier(outcomes=[SendResult(ok=True, message_id=1), fail()])
    report = dispatch(store, first, SOURCES, ACCESS)
    assert report.messages_sent == 1 and report.failed_messages == 1
    assert first.attempts == 2                  # stopped after the transient failure
    sent_in_first = sum(t[:9] in first.sent[0] for t in titles)
    assert sent(store) == sent_in_first

    second = FakeNotifier()
    dispatch(store, second, SOURCES, ACCESS)
    resent = sum(t[:9] in m for m in second.sent for t in titles)
    assert resent == len(titles) - sent_in_first      # only the unsent ones
    assert pending(store) == 0


def test_permanently_rejected_message_does_not_block_the_others(store):
    for t in [f"Notice {i:02d} " + "z" * 600 for i in range(12)]:
        store.add_new([Notice(t, url_for("Mumbai") + f"&n={t[:9]}", "RRB Mumbai", seen_at=T0)])
    check_all(store)
    notifier = FakeNotifier(outcomes=[fail(permanent=True)])
    report = dispatch(store, notifier, SOURCES, ACCESS)
    assert report.failed_messages == 1 and report.messages_sent >= 1
    assert pending(store) > 0          # the rejected batch is kept for retry


# --- health messages ------------------------------------------------------

def test_notice_and_health_messages_are_sent_separately(store):
    store.enqueue("heartbeat", detail="Daily check-in", wait_for_cycle=False)
    store.add_new(national("CEN 03/2026 Result", regions=["Mumbai"]))
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES, ACCESS)
    assert len(notifier.sent) == 2
    assert "CEN 03/2026" in notifier.sent[0] and "check-in" not in notifier.sent[0]
    assert "check-in" in notifier.sent[1]


def test_cycle_complete_rule():
    now = utc_now()
    since = now - timedelta(minutes=1)
    assert cycle_complete(since, {"a": now, "b": now}, now, timedelta(minutes=30))
    assert not cycle_complete(since, {"a": now, "b": None}, now, timedelta(minutes=30))
    assert cycle_complete(now - timedelta(hours=1), {"a": None}, now, timedelta(minutes=30))
