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
