"""The generic HTML-list adapter, using real saved pages from two RRB sources."""

import pytest

from exam_alert.adapters import build_adapter
from exam_alert.adapters.html_list import HtmlListAdapter
from exam_alert.config import SourceConfig

from .conftest import FakeFetcher, load_fixture

SELECTOR = "#nav-tabContent li a"


def rrb_source(region: str) -> SourceConfig:
    return SourceConfig(name=f"RRB {region.title()}",
                        url=f"https://rrb.indianrailways.gov.in/{region}",
                        selector=SELECTOR)


@pytest.mark.parametrize("region, expected_count, first_title", [
    ("chandigarh", 170, "(07/2026) Application (Special Notice) (13-11-2026)"),
    ("mumbai", 173, "(07/2026) Application (Special Notice) (13-11-2026)"),
])
def test_parses_real_rrb_pages(region, expected_count, first_title):
    src = rrb_source(region)
    fetcher = FakeFetcher({src.url: load_fixture(f"rrb_{region}.html")}, encoding="UTF-8")
    notices = build_adapter(src, fetcher).fetch()

    # The page lists 200 <li> rows; exact repeats (same title + link) are dropped.
    assert len(notices) == expected_count
    assert len({n.hash for n in notices}) == expected_count
    assert notices[0].title == first_title
    assert notices[0].url == (
        f"https://rrb.indianrailways.gov.in/getdata?loc={region}&cenum=07/2026"
        "&category=Application%20(Special%20Notice)"
    )
    for n in notices:
        assert n.source == src.name
        assert n.title and "  " not in n.title
        # Relative "/getdata?..." links were made absolute.
        assert n.url.startswith("https://rrb.indianrailways.gov.in/getdata?")
        assert f"loc={region}" in n.url
        assert " " not in n.url


def test_rrb_page_covers_results_admit_cards_and_answer_keys():
    src = rrb_source("chandigarh")
    notices = HtmlListAdapter(src, None).parse(load_fixture("rrb_chandigarh.html"), base_url=src.url)
    titles = " ".join(n.title for n in notices)
    for category in ("Exam Results", "E-Call Letters", "Objection Tracker", "Notification"):
        assert category in titles


def test_two_regions_share_titles_but_not_urls():
    a = HtmlListAdapter(rrb_source("chandigarh"), None).parse(
        load_fixture("rrb_chandigarh.html"), base_url=rrb_source("chandigarh").url)
    b = HtmlListAdapter(rrb_source("mumbai"), None).parse(
        load_fixture("rrb_mumbai.html"), base_url=rrb_source("mumbai").url)
    assert {n.title for n in a} & {n.title for n in b}      # national CENs appear on both
    assert not ({n.hash for n in a} & {n.hash for n in b})  # but links are per-region


def test_hindi_text_relative_links_and_junk_anchors():
    src = SourceConfig(name="Synthetic", url="https://example.gov.in/notices/page.html",
                       selector="ul.notices li")
    # No charset from the server: the adapter must honour <meta charset="utf-8">.
    fetcher = FakeFetcher({src.url: load_fixture("hindi_relative_links.html")}, encoding=None)
    notices = build_adapter(src, fetcher).fetch()

    assert [(n.title, n.url) for n in notices] == [
        ("परिणाम: सीईएन 01/2026 (स्तर-1)", "https://example.gov.in/hi/results/cen-01-2026.pdf"),
        ("प्रवेश पत्र डाउनलोड करें", "https://example.gov.in/admit-card.html"),
        ("उत्तर कुंजी - CEN 02/2026", "https://example.gov.in/answer-key.pdf"),
    ]


def test_selector_matching_nothing_returns_empty_list(caplog):
    src = SourceConfig(name="Broken", url="https://example.gov.in/", selector="#does-not-exist a")
    notices = HtmlListAdapter(src, None).parse(load_fixture("rrb_chandigarh.html"), base_url=src.url)
    assert notices == []
    assert "matched no notices" in caplog.text


def test_unknown_adapter_name_is_a_clear_error():
    src = SourceConfig(name="X", url="https://example.gov.in/", selector="a", adapter="nope")
    with pytest.raises(ValueError, match="unknown adapter 'nope'"):
        build_adapter(src, None)
