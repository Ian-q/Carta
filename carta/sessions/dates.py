"""Rule-based time phrases in a recall query (#137): "in early March", "two weeks ago".

``parse_when`` finds the first phrase it knows and returns the local-time window it
names. Deterministic, stdlib only, no model. It stays silent (``None``) on anything it
does not recognise — "the week before the release" names an event, not a date — and on
words that merely look like dates ("may", "march" without a preposition or qualifier).

A person's memory of *when* is approximate, so windows are generous (a slack on each
side) and ``carta.sessions.recall`` only prefers sessions inside them; it never drops
the rest. A caller who wants a hard bound passes ``--since`` / ``--until``.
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

_MONTH = "(?P<month>" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\b\.?"
_YEAR = r"(?:,?\s+(?P<year>20\d\d))?"
_NUM = (r"(?P<n>\d{1,3}|a couple of|couple of|a couple|couple|a few|few|"
        r"one|two|three|four|five|six|seven|eight|nine|ten|an|a)")
_HOLIDAY = (r"(?P<holiday>halloween|thanksgiving|christmas eve|christmas|xmas|"
            r"new year'?s(?: eve| day)?|independence day|labor day|valentine'?s(?: day)?)")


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


def _latest(make, today: date, year: str | None) -> date | None:
    """``make(year)`` for the named year, else its latest occurrence not after today."""
    for y in ((int(year),) if year else (today.year, today.year - 1)):
        try:
            d = make(y)
        except ValueError:
            return None
        if year or d <= today:
            return d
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
    d = _latest(lambda y: _holiday(m["holiday"].lower(), y), today, m["year"])
    rel = (m["rel"] or "").lower()
    if d is None:
        # the next one may be close enough that "the week before" it is already past
        try:
            d = _holiday(m["holiday"].lower(), today.year)
        except ValueError:
            return None
    if rel.startswith("weekend"):
        sat = d - timedelta(days=(d.weekday() - 5) % 7 or 7)
        if rel.endswith("after"):
            sat += timedelta(days=7)
        return sat, sat + timedelta(days=2)
    if rel.startswith("week"):
        return ((d + timedelta(days=1), d + timedelta(days=8)) if rel.endswith("after")
                else (d - timedelta(days=7), d))
    if rel.startswith("day"):
        d += timedelta(days=1 if rel.endswith("after") else -1)
        return d, d + timedelta(days=1)
    return d - timedelta(days=3), d + timedelta(days=4)


def _week_of_month(m, today):
    first = _latest(lambda y: date(y, _MONTHS[m["month"].lower()], 1), today, m["year"])
    if first is None:
        return None
    if m["ord"].lower() == "last":
        end = _month_end(first)
        return end - timedelta(days=7), end
    start = first + timedelta(days=7 * _ORDINALS[m["ord"].lower()])
    return start, start + timedelta(days=7)


def _month_day(m, today):
    d = _latest(lambda y: date(y, _MONTHS[m["month"].lower()], int(m["day"])), today, m["year"])
    return (d, d + timedelta(days=1)) if d else None


def _month_part(m, today):
    first = _latest(lambda y: date(y, _MONTHS[m["month"].lower()], 1), today, m["year"])
    if first is None:
        return None
    part = re.sub(r"^the\s+", "", (m["part"] or "").lower())
    if part.startswith(("early", "start", "beginning")):
        return first, first + timedelta(days=10)
    if part.startswith("mid"):
        return first + timedelta(days=9), first + timedelta(days=20)
    if part.startswith(("late", "end")):
        return first + timedelta(days=19), _month_end(first)
    return first, _month_end(first)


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


def _weekday(m, today):
    back = (today.weekday() - _DAYS[m["weekday"].lower()]) % 7 or 7
    d = today - timedelta(days=back)
    return d, d + timedelta(days=1)


def _yesterday(m, today):
    d = today - timedelta(days={"today": 0, "this morning": 0, "yesterday": 1,
                                "last night": 1}[re.sub(r"\s+", " ", m["d"].lower())])
    return d, d + timedelta(days=1)


# (pattern, handler, slack days added on each side); first match in this order wins.
_RULES = [(re.compile(r"\b" + p, re.I), fn, slack) for p, fn, slack in (
    (r"(?P<iso>20\d\d-\d\d-\d\d)\b", _iso, 0),
    (r"(?:the\s+)?(?:(?P<rel>(?:weekend|week|day)\s+(?:before|after))|around|over|on|at|by|"
     r"near|just before|right before)\s+" + _HOLIDAY + r"\b" + _YEAR, _around_holiday, 1),
    (r"(?:the\s+)?(?P<ord>first|1st|second|2nd|third|3rd|fourth|4th|last)\s+week\s+"
     r"(?:of|in)\s+" + _MONTH + _YEAR, _week_of_month, 1),
    (_MONTH + r"\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?\b(?!:)" + _YEAR, _month_day, 0),
    (r"(?P<part>early|mid|middle of|late|(?:the\s+)?(?:start|beginning|end) of)[\s-]+"
     + _MONTH + _YEAR, _month_part, 1),
    (r"(?:back in|in|during|since|last|this)\s+(?P<part>)" + _MONTH + _YEAR, _month_part, 0),
    (_NUM + r"\s+(?P<unit>days?|weeks?|months?)\s+(?:ago|back)\b", _ago, 0),
    (r"(?P<which>this|last|past|previous)\s+(?P<unit>weekend|week|month)\b", _this_last, 1),
    (r"(?:last|on|this past)\s+(?P<weekday>" + "|".join(_DAYS) + r")\b", _weekday, 0),
    (r"(?P<d>yesterday|last\s+night|this\s+morning|today)\b", _yesterday, 0),
)]


def parse_when(query: str, now: datetime | None = None) -> When | None:
    """The window the first recognised time phrase in ``query`` names, else ``None``.

    ``now`` (default: the current local time) is what "last week" is relative to; a
    month or holiday without a year means its latest occurrence.
    """
    now = now or datetime.now()
    today = now.date()
    for rx, handler, slack in _RULES:
        m = rx.search(query or "")
        if not m:
            continue
        try:
            span = handler(m, today)
        except (ValueError, OverflowError):
            span = None
        if span is None:
            continue
        since, until = span[0] - timedelta(days=slack), span[1] + timedelta(days=slack)
        midnight = datetime.min.time()
        return When(int(datetime.combine(since, midnight).timestamp()),
                    int(datetime.combine(until, midnight).timestamp()),
                    re.sub(r"\s+", " ", m.group(0)).strip())
    return None
