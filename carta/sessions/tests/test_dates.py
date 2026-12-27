"""Time phrases in a recall query become a date window (#137)."""
from datetime import datetime

import pytest

from carta.sessions.dates import parse_when

NOW = datetime(2026, 3, 18, 15, 0)      # a Wednesday


def _span(query, now=NOW):
    w = parse_when(query, now)
    if w is None:
        return None
    return tuple(datetime.fromtimestamp(t).strftime("%Y-%m-%d") for t in (w.since_ts, w.until_ts))


@pytest.mark.parametrize("query,since,until", [
    ("the exporter work on 2026-02-03", "2026-02-03", "2026-02-04"),
    ("exporter crash on March 5", "2026-03-05", "2026-03-06"),
    ("exporter crash on Dec 5th", "2025-12-05", "2025-12-06"),          # latest past one
    ("exporter crash on Dec 5, 2024", "2024-12-05", "2024-12-06"),
    ("theme fixes in February", "2026-02-01", "2026-03-01"),
    ("theme fixes in early February", "2026-01-31", "2026-02-12"),
    ("theme fixes at the start of February", "2026-01-31", "2026-02-12"),
    ("theme fixes in mid-February", "2026-02-09", "2026-02-22"),
    ("theme fixes in late February", "2026-02-19", "2026-03-02"),
    ("the first week of March", "2026-02-28", "2026-03-09"),
    ("last week of February", "2026-02-21", "2026-03-02"),
    ("what broke yesterday", "2026-03-17", "2026-03-18"),
    ("what we tried two days ago", "2026-03-16", "2026-03-17"),
    ("two weeks ago we changed the counter", "2026-02-28", "2026-03-09"),
    ("a couple of months ago", "2026-01-01", "2026-02-01"),
    ("earlier this week", "2026-03-15", "2026-03-24"),
    ("the retry fix last week", "2026-03-08", "2026-03-17"),
    ("last month's theme work", "2026-01-31", "2026-03-02"),
    ("the call last Friday", "2026-03-13", "2026-03-14"),
    ("around Christmas", "2025-12-21", "2025-12-30"),
    ("the week before Christmas", "2025-12-17", "2025-12-26"),
    ("the weekend before Thanksgiving", "2025-11-21", "2025-11-25"),
    ("the day after Halloween", "2025-10-31", "2025-11-03"),
])
def test_known_phrases(query, since, until):
    assert _span(query) == (since, until)


@pytest.mark.parametrize("query", [
    "", "the time we made the counter thread-safe",
    "the week before the release",            # an event, not a date
    "the exporter may drop rows",             # modal verb
    "march through every module",             # not the month
    "we decided on version 2 of the last API",
    "exporter crash on Feb 31",               # no such day
    "retry 3 times", "issue 2026",
])
def test_everything_else_is_left_alone(query):
    assert parse_when(query, NOW) is None


def test_phrase_is_reported():
    assert parse_when("theme fixes, two   weeks ago", NOW).phrase == "two weeks ago"


def test_month_boundaries_in_january():
    assert _span("last month", datetime(2026, 1, 10)) == ("2025-11-30", "2026-01-02")


DEC_23 = datetime(2026, 12, 23, 15, 0)    # a Wednesday, just before Christmas


@pytest.mark.parametrize("query,since,until", [
    ("what changed in the exporter since October", "2026-10-01", "2026-12-24"),
    ("since October 2025", "2025-10-01", "2026-12-24"),
    ("since last October", "2026-10-01", "2026-12-24"),
    ("since March 2", "2026-03-02", "2026-12-24"),
    ("since the start of November", "2026-10-31", "2026-12-24"),
    ("since 2026-12-01", "2026-12-01", "2026-12-24"),
    ("since last week", "2026-12-13", "2026-12-24"),
    ("since yesterday", "2026-12-22", "2026-12-24"),
    ("since two days ago", "2026-12-21", "2026-12-24"),
    ("since last Friday", "2026-12-18", "2026-12-24"),
    ("since Thanksgiving", "2026-11-25", "2026-12-24"),
    ("exporter changes after December 5", "2026-12-05", "2026-12-24"),
])
def test_since_a_date_runs_to_now(query, since, until):
    assert _span(query, DEC_23) == (since, until)


@pytest.mark.parametrize("query", [
    "exporter changes before December 5", "the design until last week",
])
def test_before_a_date_is_not_that_date(query):
    assert parse_when(query, DEC_23) is None


@pytest.mark.parametrize("query,since", [
    ("what did we ship over the past month", "2026-11-22"),
    ("in the last month", "2026-11-22"),
    ("this past month", "2026-11-22"),
    ("past week", "2026-12-15"),
    ("over the last week", "2026-12-15"),
    ("within the last week", "2026-12-15"),
])
def test_past_week_and_month_are_rolling(query, since):
    # one day of slack on each side
    assert _span(query, DEC_23) == (since, "2026-12-25")


def test_past_week_on_a_sunday_reaches_today():
    assert _span("past week", datetime(2026, 12, 27, 9)) == ("2026-12-19", "2026-12-29")


def test_bare_last_week_and_past_weekend_stay_calendar_based():
    assert _span("last week", DEC_23) == ("2026-12-13", "2026-12-22")
    assert _span("last month", DEC_23) == ("2026-10-31", "2026-12-02")
    assert _span("this past weekend", DEC_23) == ("2026-12-18", "2026-12-22")


@pytest.mark.parametrize("query", [
    "this may be why the exporter crashed",
    "This may cause a retry",
    "THIS MAY BE THE BUG",
    "the last may have failed",
    "failing early may not be enough",
    "step 2 may fail",
    "in the last week of the project",
])
def test_words_that_only_look_like_dates(query):
    assert parse_when(query, DEC_23) is None


def test_may_the_month_still_works():
    may = ("2026-05-01", "2026-06-01")
    assert _span("the exporter work this May", DEC_23) == may
    assert _span("the exporter work in may", DEC_23) == may
    # a rejected match does not hide a later date in the same query
    assert _span("this may be the bug we saw in May", DEC_23) == may


@pytest.mark.parametrize("query,now,since,until", [
    ("the week before Christmas", DEC_23, "2026-12-17", "2026-12-26"),
    ("around Christmas", DEC_23, "2026-12-21", "2026-12-30"),
    ("the week before Christmas", datetime(2026, 12, 10), "2025-12-17", "2025-12-26"),
    ("the day after Christmas", DEC_23, "2025-12-25", "2025-12-28"),
    ("the week before New Year's", datetime(2026, 12, 28), "2026-12-24", "2027-01-02"),
    ("around New Year", datetime(2027, 1, 5), "2026-12-28", "2027-01-06"),
    ("what broke new years eve", datetime(2027, 1, 5), "2026-12-27", "2027-01-05"),
])
def test_holiday_whose_window_has_started_is_this_one(query, now, since, until):
    assert _span(query, now) == (since, until)


@pytest.mark.parametrize("query,since,until", [
    ("late January", "2026-01-19", "2026-02-02"),
    ("the last week of January", "2026-01-24", "2026-02-02"),
    ("early January", "2026-12-31", "2027-01-12"),
])
def test_part_of_a_month_is_never_in_the_future(query, since, until):
    assert _span(query, datetime(2027, 1, 5)) == (since, until)


@pytest.mark.parametrize("query,since,until", [
    ("the week before last week", "2026-12-06", "2026-12-15"),
    ("what we did the week before last", "2026-12-06", "2026-12-15"),
    ("the month before last", "2026-09-30", "2026-11-02"),
    ("the day before yesterday", "2026-12-21", "2026-12-22"),
    ("exporter crash on 5 March", "2026-03-05", "2026-03-06"),
    ("exporter crash on the 5th of March 2025", "2025-03-05", "2025-03-06"),
])
def test_more_common_forms(query, since, until):
    assert _span(query, DEC_23) == (since, until)
