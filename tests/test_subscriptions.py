"""CEN parsing, filter matching and the access mode."""

import pytest

from exam_alert.subscriptions import (Access, AccessError, Filters, category_key, cens_in_title, parse_category,
                                      parse_cen)

POST = "Post-exam (answer keys, results)"
EXAM = "Exam (admit cards, city intimation)"
PRE = "Pre-exam (notifications, applications)"


def test_cen_is_read_from_real_title_formats():
    assert cens_in_title("(06/2024) Document Verification (21-11-2026)") == {"06/2024"}
    assert cens_in_title("(RPF 01/2024) Application (Special Notice) (28-09-2026)") == {"RPF 01/2024"}
    assert cens_in_title("CEN 05/2026 Admit Card") == {"05/2026"}
    assert cens_in_title("CEN No. 3/2025 and 04/2025 results") == {"03/2025", "04/2025"}
    # The update date at the end is not a CEN, and neither is a plain date with slashes.
    assert cens_in_title("Exam Results (16-11-2026)") == set()
    assert cens_in_title("Notice dated 12/11/2026") == set()


def test_cen_typed_by_a_user():
    for text in ("06/2024", "6/2024", "CEN 06/2024", "cen06/2024", "06-2024", " 06 / 2024 ", "CEN No. 6/2024"):
        assert parse_cen(text) == "06/2024", text
    assert parse_cen("RPF 1/2024") == "RPF 01/2024"
    for bad in ("", "2024", "06/24", "00/2024", "06/1999", "hello", "06/2024x"):
        assert parse_cen(bad) is None, bad


def test_categories():
    assert category_key(POST) == "post" and category_key(EXAM) == "exam" and category_key(PRE) == "pre"
    assert category_key(None) is None and category_key("Something else") is None
    assert parse_category("Post-Exam") == "post" and parse_category("results") == "post"
    assert parse_category("pre") == "pre" and parse_category("admit") == "exam"
    assert parse_category("later") is None


def test_a_notice_must_match_every_filter_that_is_set():
    f = Filters(cens=["06/2024", "07/2024"], regions=["RRB Mumbai"], categories=["post"])
    assert f.matches("(06/2024) Exam Results (21-11-2026)", "RRB Mumbai", POST)
    assert not f.matches("(08/2024) Exam Results (21-11-2026)", "RRB Mumbai", POST)     # other CEN
    assert not f.matches("(06/2024) Exam Results (21-11-2026)", "RRB Patna", POST)      # other region
    assert not f.matches("(06/2024) Admit Card (21-11-2026)", "RRB Mumbai", EXAM)       # other stage
    assert not f.matches("(06/2024) Exam Results (21-11-2026)", "RRB Mumbai", None)     # stage unknown

    only_region = Filters(regions=["RRB Patna"])
    assert only_region.matches("anything", "RRB Patna", None)
    assert not only_region.matches("anything", "RRB Mumbai", POST)


def test_rpf_and_rrb_cens_with_the_same_number_are_different():
    assert not Filters(cens=["01/2024"]).matches("(RPF 01/2024) Application (28-09-2026)", "RRB Ajmer", PRE)
    assert Filters(cens=["RPF 01/2024"]).matches("(RPF 01/2024) Application (28-09-2026)", "RRB Ajmer", PRE)


def test_all_means_no_filter_and_nothing_set_means_nothing():
    assert Filters(all=True).matches("x", "RRB Malda", None)
    assert not Filters().matches("(06/2024) x", "RRB Malda", POST)
    assert not Filters().active and Filters(categories=["pre"]).active


def test_filters_round_trip_through_json():
    f = Filters(cens=["RPF 01/2024"], regions=["RRB Mumbai"], categories=["exam"])
    assert Filters.from_json(f.to_json()) == f
    assert Filters.from_json(None) == Filters()


def test_access_modes():
    private = Access(owner=1, allowed=frozenset({5}))
    assert private.can_use(1) and private.can_use(5) and not private.can_use(9)
    assert Access(owner=1, mode="public").can_use(9)


def test_access_from_env():
    a = Access.from_env(owner=1, environ={"ALLOWED_CHAT_IDS": "5, 6 7"})
    assert a.mode == "private" and a.allowed == {5, 6, 7}
    assert Access.from_env(owner=1, environ={"ACCESS_MODE": "Public"}).mode == "public"
    assert Access.from_env(owner=1, environ={}).allowed == frozenset()
    with pytest.raises(AccessError):
        Access.from_env(owner=1, environ={"ACCESS_MODE": "open"})
    with pytest.raises(AccessError):
        Access.from_env(owner=1, environ={"ALLOWED_CHAT_IDS": "5,@bob"})
