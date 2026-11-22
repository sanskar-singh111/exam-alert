"""Dedup: hashing/normalisation rules and the SQLite store."""

from datetime import datetime, timedelta, timezone

from exam_alert.models import Notice, normalize_title, normalize_url, notice_hash
from exam_alert.storage import NoticeStore

URL = "https://rrb.indianrailways.gov.in/getdata?loc=chandigarh&cenum=07/2026&category=Exam Results"


# --- normalisation ------------------------------------------------------

def test_title_whitespace_case_and_nbsp_do_not_matter():
    a = "(07/2026) Exam Results (13-11-2026)"
    b = "  (07/2026)  EXAM   results\n(13-11-2026) "
    assert normalize_title(a) == normalize_title(b)
    assert notice_hash(a, URL) == notice_hash(b, URL)


def test_hindi_title_normalises_and_zero_width_chars_are_ignored():
    a = "परिणाम: सीईएन 01/2026"
    b = "परिणाम:​  सीईएन 01/2026 "
    assert notice_hash(a, URL) == notice_hash(b, URL)


def test_url_cosmetic_differences_do_not_matter():
    variants = [
        URL,
        "https://rrb.indianrailways.gov.in/getdata?loc=chandigarh&cenum=07/2026&category=Exam%20Results",
        "HTTPS://RRB.IndianRailways.gov.in:443/getdata?category=Exam+Results&cenum=07%2F2026&loc=chandigarh",
        URL + "#top",
    ]
    assert len({normalize_url(v) for v in variants}) == 1


def test_real_differences_change_the_hash():
    base = notice_hash("(07/2026) Exam Results (13-11-2026)", URL)
    assert notice_hash("(07/2026) Exam Results (14-11-2026)", URL) != base          # new date
    assert notice_hash("(07/2026) Exam Results (13-11-2026)", URL.replace("chandigarh", "mumbai")) != base
    assert notice_hash("(07/2026) Exam Results (13-11-2026)", URL.replace("https", "http")) != base


def test_hash_ignores_source_and_seen_at():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    a = Notice("Result", "https://x.gov.in/r.pdf", "Source A", seen_at=t0)
    b = Notice("Result", "https://x.gov.in/r.pdf", "Source B", seen_at=t0 + timedelta(days=3))
    assert a.hash == b.hash


# --- storage ------------------------------------------------------------

def test_store_reports_each_notice_only_once(tmp_path):
    n1 = Notice("Result CEN 01/2026", "https://x.gov.in/a.pdf", "S")
    n2 = Notice("Admit card CEN 02/2026", "https://x.gov.in/b.pdf", "S")
    with NoticeStore(tmp_path / "n.db") as store:
        assert store.add_new([n1, n2]) == [n1, n2]
        assert store.add_new([n1, n2]) == []
        # A cosmetic re-render of n1 is still the same notice.
        rerendered = Notice("  RESULT   cen 01/2026 ", "https://X.gov.in/a.pdf#view", "S")
        assert store.add_new([rerendered]) == []
        assert store.count() == 2


def test_duplicates_within_one_batch_are_stored_once(tmp_path):
    n = Notice("Result", "https://x.gov.in/a.pdf", "S")
    with NoticeStore(tmp_path / "n.db") as store:
        assert len(store.add_new([n, n])) == 1


def test_seen_notices_survive_a_restart(tmp_path):
    db = tmp_path / "data" / "notices.db"   # parent folder is created automatically
    n = Notice("परिणाम: सीईएन 01/2026", "https://x.gov.in/a.pdf", "S")
    with NoticeStore(db) as store:
        store.add_new([n])
        store.mark_baselined("S")
    with NoticeStore(db) as store:
        assert store.has(n)
        assert store.is_baselined("S")
        assert store.add_new([n]) == []
        row = store.conn.execute("SELECT title FROM notices").fetchone()
        assert row["title"] == "परिणाम: सीईएन 01/2026"   # UTF-8 round trip
