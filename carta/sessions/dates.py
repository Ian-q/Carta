"""Rule-based time phrases in a recall query (#137): "in early March", "two weeks ago".

``parse_when`` returns the local-time window a phrase it knows names. One phrase per
query: with several, the one whose rule comes first in ``_RULES`` wins, not the one that
comes first in the query. Deterministic, stdlib only, no model. It stays silent (``None``) on anything it
does not recognise — "the week before the release" names an event, not a date — and on
words that merely look like dates ("may", "march" without a preposition or qualifier).

A person's memory of *when* is approximate, so windows are generous (a slack on each
side) and ``carta.sessions.recall`` only prefers sessions inside them; it never drops
the rest. ``since`` or ``after`` a date runs from it to now; ``before`` or ``until`` one
is not a window this module expresses, so it is left alone. A caller who wants a hard
lower bound passes ``--since``.

Known gap: "today" meaning "nowadays" ("how it works today") is read as the date.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

_MONTHS = {name: i for i, names in enumerate((
    ("january", "jan"), ("february", "feb"), ("march", "mar"), ("april", "apr"),
    ("may",), ("june", "jun"), ("july", "jul"), ("august", "aug"),
    ("september", "sept", "sep"), ("october", "oct"), ("november", "nov"),
    ("december", "dec")), start=1) for name in names}
_DAYS = {d: i for i, d in enumerate(
    ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"))}
_NUMBERS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
            "seven": 7, "eight": 8, "nine": 9, "ten": 10, "couple": 2, "a couple": 2,
            "a couple of": 2, "couple of": 2, "few": 3, "a few": 3}
_ORDINALS = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2,
             "fourth": 3, "4th": 3}

# "may" followed by one of these is the verb ("may be why", "may not"), never the month.
_VERB_MAY = r"(?!may\s+(?:(?:also|still|well|just)\s+)?(?:be|have|not|cause)\b)"
_MONTH = (_VERB_MAY + "(?P<month>" + "|".join(sorted(_MONTHS, key=len, reverse=True))
          + r")\b\.?")
_YEAR = r"(?:,?\s+(?P<year>20\d\d))?"
_NUM = (r"(?P<n>\d{1,3}|a couple of|couple of|a couple|couple|a few|few|"
        r"one|two|three|four|five|six|seven|eight|nine|ten|an|a)")
_HOLIDAY = (r"(?P<holiday>halloween|thanksgiving|christmas eve|christmas|xmas|"
            r"new year(?:'?s)?(?: eve| day)?|independence day|labor day|valentine'?s(?: day)?)")


@dataclass(frozen=True)
class When:
    """A half-open local window ``[since_ts, until_ts)`` and the words that named it."""

    since_ts: int
    until_ts: int
    phrase: str


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _holiday(name: str, year: int) -> date:
    name = name.replace("'", "")
    if name == "halloween":
        return date(year, 10, 31)
    if name == "thanksgiving":
        return _nth_weekday(year, 11, 3, 4)
    if name == "christmas eve":
        return date(year, 12, 24)
    if name in ("christmas", "xmas"):
        return date(year, 12, 25)
    if name.endswith("eve"):
        return date(year, 12, 31)
    if name.startswith("new year"):
        return date(year, 1, 1)
    if name == "independence day":
        return date(year, 7, 4)
    if name == "labor day":
        return _nth_weekday(year, 9, 0, 1)
    return date(year, 2, 14)


def _latest(span, today: date, year: str | None):
    """``span(year)`` for the named year, else for the latest year it has started in.

    ``span`` maps a year to (first day, day after the last). Judging by the window rather
    than the date it is built on is what makes "the week before Christmas", asked on
    December 23, this year's, and "late January", asked on January 5, last year's. Next
    year is tried first because the days around New Year start in the old one.
    """
    if year:
        return span(int(year))
    for y in (today.year + 1, today.year, today.year - 1):
        try:
            days = span(y)
        except ValueError:                    # February 29 or 31
            continue
        if days[0] <= today:
            return days
    return None


def _month_end(first: date) -> date:
    return (first.replace(day=28) + timedelta(days=4)).replace(day=1)


def _month_back(today: date, n: int) -> date:
    i = today.year * 12 + today.month - 1 - n
    return date(i // 12, i % 12 + 1, 1)


# Each handler: (match, today) -> (first day, day after the last) or None.

def _iso(m, today):
    try:
        d = date.fromisoformat(m["iso"])
    except ValueError:
        return None
    return d, d + timedelta(days=1)


def _around_holiday(m, today):
    rel = re.sub(r"\s+", " ", (m["rel"] or "").lower())
    after = rel.endswith("after")

    def span(year):
        d = _holiday(re.sub(r"\s+", " ", m["holiday"].lower()), year)
        if rel.startswith("weekend"):
            sat = d - timedelta(days=(d.weekday() - 5) % 7 or 7)
            if after:
                sat += timedelta(days=7)
            return sat, sat + timedelta(days=2)
        if rel.startswith("week"):
            return ((d + timedelta(days=1), d + timedelta(days=8)) if after
                    else (d - timedelta(days=7), d))
        if rel.startswith("day"):
            d += timedelta(days=1 if after else -1)
            return d, d + timedelta(days=1)
        if rel == "since":
            return d, d + timedelta(days=1)
        return d - timedelta(days=3), d + timedelta(days=4)
    return _latest(span, today, m["year"])


def _week_of_month(m, today):
    def span(year):
        first = date(year, _MONTHS[m["month"].lower()], 1)
        if m["ord"].lower() == "last":
            end = _month_end(first)
            return end - timedelta(days=7), end
        start = first + timedelta(days=7 * _ORDINALS[m["ord"].lower()])
        return start, start + timedelta(days=7)
    return _latest(span, today, m["year"])


def _month_day(m, today):
    def span(year):
        d = date(year, _MONTHS[m["month"].lower()], int(m["day"]))
        return d, d + timedelta(days=1)
    return _latest(span, today, m["year"])


def _day_month(m, today):
    if m["month"] == "may" and not m["of"]:   # "step 2 may ...": the verb
        return None
    return _month_day(m, today)


def _month_part(m, today):
    if m["month"] == "may" and m.group(0).lower().startswith("this"):
        return None                           # "this may ...": the verb
    part = re.sub(r"^the\s+", "", (m["part"] or "").lower())

    def span(year):
        first = date(year, _MONTHS[m["month"].lower()], 1)
        if part.startswith(("early", "start", "beginning")):
            return first, first + timedelta(days=10)
        if part.startswith("mid"):
            return first + timedelta(days=9), first + timedelta(days=20)
        if part.startswith(("late", "end")):
            return first + timedelta(days=19), _month_end(first)
        return first, _month_end(first)
    return _latest(span, today, m["year"])


def _ago(m, today):
    word = re.sub(r"\s+", " ", m["n"].lower())
    n = int(word) if word.isdigit() else _NUMBERS[word]
    unit = m["unit"].lower()
    if unit.startswith("day"):
        d = today - timedelta(days=n)
        slack = 0 if n <= 2 else 1
        return d - timedelta(days=slack), d + timedelta(days=1 + slack)
    if unit.startswith("week"):
        d = today - timedelta(weeks=n)
        return d - timedelta(days=4), d + timedelta(days=5)
    if n > 120:
        return None
    first = _month_back(today, n)
    return first, _month_end(first)


def _this_last(m, today):
    which, unit = m["which"].lower(), m["unit"].lower()
    if unit != "weekend" and (which == "past" or m["rolling"]):
        # "the past week", "in the last month": the days up to now, not the calendar one
        return today - timedelta(days=7 if unit == "week" else 30), today + timedelta(days=1)
    if unit == "month":
        first = _month_back(today, 0 if which == "this" else 1)
        return first, _month_end(first)
    monday = today - timedelta(days=today.weekday())
    if unit == "weekend":
        sat = monday + timedelta(days=5)
        if which != "this" or sat > today:
            sat -= timedelta(days=7)
        return sat, sat + timedelta(days=2)
    if which != "this":
        monday -= timedelta(days=7)
    return monday, monday + timedelta(days=7)


def _before_last(m, today):
    unit = m["unit"].lower()
    if unit == "month":
        first = _month_back(today, 2)
        return first, _month_end(first)
    monday = today - timedelta(days=today.weekday() + 14)
    if unit == "weekend":
        # one before "last weekend", which on a Sunday is still the one a week ago
        return monday + timedelta(days=5), monday + timedelta(days=7)
    return monday, monday + timedelta(days=7)


def _weekday(m, today):
    back = (today.weekday() - _DAYS[m["weekday"].lower()]) % 7 or 7
    d = today - timedelta(days=back)
    return d, d + timedelta(days=1)


def _yesterday(m, today):
    back = {"today": 0, "this morning": 0, "yesterday": 1, "last night": 1,
            "day before yesterday": 2}[re.sub(r"\s+", " ", m["d"].lower())]
    d = today - timedelta(days=back)
    return d, d + timedelta(days=1)


# (pattern, handler, slack days added on each side); first match in this order wins.
_RULES = [(re.compile(r"\b" + p, re.I), fn, slack) for p, fn, slack in (
    (r"(?P<iso>20\d\d-\d\d-\d\d)\b", _iso, 0),
    (r"(?:(?:the\s+)?(?:(?P<rel>(?:weekend|week|day)\s+(?:before|after)|since)|around|over|on|"
     r"at|by|near|just before|right before)\s+|(?=new\s+year'?s\s+eve))"
     + _HOLIDAY + r"\b" + _YEAR, _around_holiday, 1),
    (r"(?:the\s+)?(?P<ord>first|1st|second|2nd|third|3rd|fourth|4th|last)\s+week\s+"
     r"(?:of|in)\s+" + _MONTH + _YEAR, _week_of_month, 1),
    (_MONTH + r"\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?\b(?!:)" + _YEAR, _month_day, 0),
    (r"(?<![\w.#:/-])(?P<day>\d{1,2})(?:st|nd|rd|th)?\s+(?P<of>of\s+)?" + _MONTH + _YEAR,
     _day_month, 0),
    (r"(?P<part>early|mid|middle of|late|(?:the\s+)?(?:start|beginning|end) of)[\s-]+"
     + _MONTH + _YEAR, _month_part, 1),
    (r"(?:back in|in|during|since|last|this)\s+(?P<part>)" + _MONTH + _YEAR, _month_part, 0),
    (_NUM + r"\s+(?P<unit>days?|weeks?|months?)\s+(?:ago|back)\b", _ago, 0),
    (r"(?:the\s+)?(?P<unit>weekend|week|month)\s+before\s+last"
     r"(?:\s+(?P=unit)\b|(?=\s*(?:[,.;:?!)]|$)))", _before_last, 1),
    (r"(?P<rolling>(?:in|over|within|during|for)\s+the\s+(?=last\s))?"
     r"(?P<which>this|last|past|previous)\s+(?P<unit>weekend|week|month)\b"
     # "the last week of the project" is an event
     r"(?!\s+(?:of|before)\s+(?:the|our|my|this|that)\b)", _this_last, 1),
    (r"(?:last|on|since|this past)\s+(?P<weekday>" + "|".join(_DAYS) + r")\b", _weekday, 0),
    (r"(?P<d>day\s+before\s+yesterday|yesterday|last\s+night|this\s+morning|today)\b", _yesterday, 0),
)]

# What stands right before a phrase (or opens it) and changes which side of it is meant.
_FROM = re.compile(r"\b(?:since|after)\s+(?:(?:the|about|around|roughly)\s+)*$", re.I)
_UP_TO = re.compile(r"\b(?:before|until|till|prior\s+to)\s+(?:the\s+)?$", re.I)


def parse_when(query: str, now: datetime | None = None) -> When | None:
    """The window the first recognised time phrase in ``query`` names, else ``None``.

    ``now`` (default: the current local time) is what "last week" is relative to; a
    month or holiday without a year means its latest occurrence.
    """
    now = now or datetime.now()
    today = now.date()
    query = query or ""
    for rx, handler, slack in _RULES:
        for m in rx.finditer(query):
            if _UP_TO.search(query, 0, m.start()):
                continue
            try:
                span = handler(m, today)
            except (ValueError, OverflowError):
                span = None
            if span is None:
                continue
            start = m.start()
            since, until = span[0] - timedelta(days=slack), span[1] + timedelta(days=slack)
            opened = _FROM.search(query, 0, start)
            if opened or m.group(0).lower().startswith("since"):
                start = opened.start() if opened else start
                until = today + timedelta(days=1)
            midnight = datetime.min.time()
            return When(int(datetime.combine(since, midnight).timestamp()),
                        int(datetime.combine(until, midnight).timestamp()),
                        re.sub(r"\s+", " ", query[start:m.end()]).strip())
    return None
