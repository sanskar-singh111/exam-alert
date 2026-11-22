"""Title grouping, message splitting, and alert-only-after-confirmed-send."""

from datetime import timedelta

import pytest

from exam_alert.alerts import (Block, cycle_complete, dispatch, format_regions, group_notices,
                               pack_messages)
from exam_alert.config import SourceConfig
from exam_alert.models import Notice, utc_now
from exam_alert.storage import NoticeStore
from exam_alert.telegram import MESSAGE_LIMIT, SendResult, utf16_len

REGIONS = ["Ahmedabad", "Ajmer", "Bengaluru", "Bhopal", "Bhubaneswar", "Bilaspur", "Chandigarh",
           "Chennai", "Gorakhpur", "Guwahati", "Jammu", "Kolkata", "Malda", "Mumbai", "Muzaffarpur",
           "Patna", "Prayagraj", "Ranchi", "Secunderabad", "Siliguri", "Thiruvananthapuram"]
SOURCES = [SourceConfig(name=f"RRB {r}", label=r, url=f"https://rrb.indianrailways.gov.in/{r.lower()}",
                        selector="a", check_interval_minutes=15) for r in REGIONS]
T0 = utc_now() - timedelta(minutes=5)


def url_for(region: str, cen: str = "07/2026") -> str:
    return f"https://rrb.indianrailways.gov.in/getdata?loc={region.lower()}&cenum={cen}&category=Exam%20Results"


def national(title: str, regions=REGIONS, seen_at=T0, category="Post-exam") -> list[Notice]:
    return [Notice(title=title, url=url_for(r), source=f"RRB {r}", seen_at=seen_at, category=category)
            for r in regions]


class FakeNotifier:
    """Records what would be sent. `outcomes` lets a test make sends fail."""

    def __init__(self, outcomes=None):
        self.outcomes = list(outcomes or [])
        self.sent: list[str] = []
        self.attempts = 0

    def send(self, text):
        self.attempts += 1
        assert utf16_len(text) <= MESSAGE_LIMIT
        result = self.outcomes.pop(0) if self.outcomes else SendResult(ok=True, message_id=100 + self.attempts)
        if result.ok:
            self.sent.append(text)
        return result


def fail(permanent=False):
    return SendResult(ok=False, error="503 Service Unavailable" if not permanent else "400 bad", permanent=permanent)


@pytest.fixture
def store(tmp_path):
    s = NoticeStore(tmp_path / "n.db")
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


# --- message splitting ----------------------------------------------------

def test_blocks_are_packed_into_few_messages_under_the_limit():
    # Hindi + emoji: emoji count double in Telegram's UTF-16 length.
    blocks = [Block(f"📌 <b>परिणाम सूचना {i}</b> " + "x" * 300, notice_ids=[i], is_notice=True)
              for i in range(60)]
    messages = pack_messages(blocks)
    assert all(utf16_len(m.text) <= MESSAGE_LIMIT for m in messages)
    # Every block appears exactly once, in order.
    assert [b.notice_ids[0] for m in messages for b in m.blocks] == list(range(60))
    # As few messages as possible: each one (except the last) is nearly full.
    total = sum(utf16_len(b.text) + 2 for b in blocks)
    assert len(messages) <= total // (MESSAGE_LIMIT - 400) + 1
    assert messages[0].text.startswith("🔔 <b>") and f"(part 1/{len(messages)})" in messages[0].text


def test_single_small_batch_is_one_message_without_part_numbers():
    messages = pack_messages([Block("a", is_notice=True), Block("b", is_notice=True)])
    assert len(messages) == 1
    assert messages[0].text.startswith("🔔 <b>2 new notices</b>\n\n")
    assert "part" not in messages[0].text


def test_long_title_is_truncated_so_a_block_always_fits(store):
    store.add_new([Notice("A" * 5000, url_for("Mumbai"), "RRB Mumbai", seen_at=T0)])
    check_all(store)
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES)
    assert len(notifier.sent) == 1 and "…" in notifier.sent[0]


# --- dispatch: one alert per notice ---------------------------------------

def test_national_notice_becomes_one_alert_listing_all_regions(store):
    store.add_new(national("(07/2026) Exam Results (16-11-2026)"))
    check_all(store)
    notifier = FakeNotifier()
    report = dispatch(store, notifier, SOURCES)

    assert report.messages_sent == 1 and report.notices_alerted == 1
    text = notifier.sent[0]
    assert text.count("📌") == 1
    assert "(07/2026) Exam Results (16-11-2026)" in text
    assert "📍 Appeared on: All 21 regions" in text
    assert "🗂 Post-exam" in text
    assert 'href="https://rrb.indianrailways.gov.in/getdata?loc=ahmedabad&amp;cenum=07/2026' in text
    assert "IST" in text
    assert store.count(status="sent") == 21           # every region row is tracked as sent
    assert store.count(status="pending") == 0


def test_waits_for_the_full_cycle_so_the_region_list_is_complete(store):
    check_all(store, when=T0 - timedelta(minutes=1))           # previous cycle
    store.add_new(national("CEN 05/2026 Admit Card", regions=["Chandigarh", "Mumbai"]))
    store.record_check("RRB Chandigarh", ok=True)
    store.record_check("RRB Mumbai", ok=True)
    notifier = FakeNotifier()

    report = dispatch(store, notifier, SOURCES)
    assert notifier.sent == [] and report.notices_waiting == 1

    check_all(store)                                             # rest of the cycle done
    dispatch(store, notifier, SOURCES)
    assert len(notifier.sent) == 1
    assert "Appeared on: Chandigarh, Mumbai" in notifier.sent[0]


def test_max_wait_sends_even_if_a_source_never_finishes_its_check(store):
    store.add_new(national("Old pending notice", regions=["Patna"], seen_at=T0 - timedelta(hours=2)))
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES)
    assert len(notifier.sent) == 1


def test_region_posting_later_does_not_alert_again(store):
    store.add_new(national("CEN 02/2026 Result", regions=REGIONS[:20]))
    check_all(store)
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES)
    assert len(notifier.sent) == 1

    # The 21st region posts the same notice an hour later.
    store.add_new(national("CEN 02/2026 Result", regions=[REGIONS[20]], seen_at=utc_now()))
    check_all(store)
    report = dispatch(store, notifier, SOURCES)
    assert len(notifier.sent) == 1 and report.merged == 1
    assert store.count(status="merged") == 1


def test_title_already_in_baseline_is_not_alerted(store):
    store.add_new([Notice("Existing notice", url_for("Mumbai"), "RRB Mumbai", seen_at=T0)], is_baseline=True)
    store.add_new([Notice("Existing notice", url_for("Patna"), "RRB Patna", seen_at=T0)])
    check_all(store)
    notifier = FakeNotifier()
    dispatch(store, notifier, SOURCES)
    assert notifier.sent == []
    assert store.count(status="merged") == 1


# --- dispatch: alerted only after a confirmed send ------------------------

def test_failed_send_stays_pending_and_is_sent_exactly_once_later(store):
    store.add_new(national("CEN 09/2025 Result"))
    check_all(store)

    broken = FakeNotifier(outcomes=[fail()])
    report = dispatch(store, broken, SOURCES)
    assert report.failed_messages == 1 and broken.sent == []
    assert store.count(status="pending") == 21 and store.count(status="sent") == 0

    working = FakeNotifier()
    dispatch(store, working, SOURCES)
    assert len(working.sent) == 1
    assert store.count(status="sent") == 21

    again = FakeNotifier()
    dispatch(store, again, SOURCES)       # nothing left: never sent twice
    assert again.attempts == 0


def test_partial_failure_marks_only_the_confirmed_message(store):
    titles = [f"Notice {i:02d} " + "y" * 600 for i in range(12)]   # needs ~3 messages
    for t in titles:
        store.add_new([Notice(t, url_for("Mumbai") + f"&n={t[:9]}", "RRB Mumbai", seen_at=T0)])
    check_all(store)

    first = FakeNotifier(outcomes=[SendResult(ok=True, message_id=1), fail()])
    report = dispatch(store, first, SOURCES)
    assert report.messages_sent == 1 and report.failed_messages == 1
    assert first.attempts == 2                  # stopped after the transient failure
    sent_in_first = sum(t[:9] in first.sent[0] for t in titles)
    assert store.count(status="sent") == sent_in_first

    second = FakeNotifier()
    dispatch(store, second, SOURCES)
    resent = sum(t[:9] in m for m in second.sent for t in titles)
    assert resent == len(titles) - sent_in_first      # only the unsent ones
    assert store.count(status="pending") == 0


def test_permanently_rejected_message_does_not_block_the_others(store):
    for t in [f"Notice {i:02d} " + "z" * 600 for i in range(12)]:
        store.add_new([Notice(t, url_for("Mumbai") + f"&n={t[:9]}", "RRB Mumbai", seen_at=T0)])
    check_all(store)
    notifier = FakeNotifier(outcomes=[fail(permanent=True)])
    report = dispatch(store, notifier, SOURCES)
    assert report.failed_messages == 1 and report.messages_sent >= 1
    assert store.count(status="pending") > 0          # the rejected batch is kept for retry


# --- health messages ------------------------------------------------------

def test_cycle_complete_rule():
    now = utc_now()
    since = now - timedelta(minutes=1)
    assert cycle_complete(since, {"a": now, "b": now}, now, timedelta(minutes=30))
    assert not cycle_complete(since, {"a": now, "b": None}, now, timedelta(minutes=30))
    assert cycle_complete(now - timedelta(hours=1), {"a": None}, now, timedelta(minutes=30))
