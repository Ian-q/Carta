"""One check for runaway OCR output, used on fresh pages and on stored text (#229).

A vision model that never emits a recognised end token repeats itself: one table
cell, one phrase, or the whole page, over and over. :func:`find_loop` finds the
longest stretch of text that is one unit repeated back to back. It compares
tokens, not bytes, so spacing differences do not hide a loop, and it ignores
units a real page also repeats: empty table cells, blank form lines, zeroed
arrays. A long unbroken run of code fences, dashes or dots does count.

Pure functions, stdlib only: ``carta.embed.integrity`` imports this without the
vision stack.
"""
from __future__ import annotations

import re
from collections import Counter
from typing import NamedTuple, Optional

_TOKEN_RE = re.compile(r"[^\W_]+|[^\s]")
_SHINGLE = 4       # tokens that must match before a distance is a candidate period
_CANDIDATES = 6    # candidate periods verified per text

# A stretch this long, holding this many copies, is a runaway generation rather
# than a repetitive table. Tuned on ~22,000 stored OCR chunks: of ~120 flagged ones
# read by hand none was real content. Not caught: loops that count upwards
# ("Row 1", "Row 2") and irregular ones.
RUNAWAY_MIN_CHARS = 600
RUNAWAY_MIN_REPEATS = 5
_LONG_UNIT_CHARS = 300      # whole paragraphs or pages: three copies are enough
_LONG_UNIT_REPEATS = 3


class Loop(NamedTuple):
    start: int      # char offset of the first copy
    end: int        # char offset just past the last (possibly partial) copy
    unit_end: int   # char offset just past the first copy
    repeats: float  # copies, counting a partial last one as a fraction

    @property
    def chars(self) -> int:
        return self.end - self.start


def find_loop(text: str) -> Optional[Loop]:
    """The longest back-to-back repetition in ``text``, or None."""
    toks = [(m.group(), m.start(), m.end()) for m in _TOKEN_RE.finditer(text or "")]
    n = len(toks)
    if n < 2 * _SHINGLE:
        return None
    words = [t[0] for t in toks]
    last: dict = {}
    distances: Counter = Counter()
    for i in range(n - _SHINGLE + 1):
        key = tuple(words[i:i + _SHINGLE])
        if key in last:
            distances[i - last[key]] += 1
        last[key] = i
    best: Optional[Loop] = None
    for period, _count in distances.most_common(_CANDIDATES):
        run = 0
        for i in range(period, n + 1):
            if i < n and words[i] == words[i - period]:
                run += 1
                continue
            if run >= period:
                first = i - run - period
                unit = words[first:first + period]
                if _has_content(unit):
                    loop = Loop(toks[first][1], toks[i - 1][2],
                                toks[first + period - 1][2], (run + period) / period)
                    if best is None or loop.chars > best.chars:
                        best = loop
            run = 0
    return best


def _has_content(unit: list) -> bool:
    """False for units a real page repeats: empty cells, blank lines, zeros."""
    if any(w.strip("0") and w[0].isalnum() and w.lower() not in _MARKUP for w in unit):
        return True
    # A long run of one fence, dash, dot or closing tag; not table or form lines.
    return len(unit) <= 4 and not any(w in "|_" or w[0].isdigit() for w in unit)


_MARKUP = {"td", "tr", "th", "br", "nbsp", "0x00", "0x0", "0xff", "ff", "rowspan", "colspan"}


def collapse_runaway(text: str) -> str:
    """``text`` with each runaway repetition cut down to its first copy."""
    for _ in range(10):
        if not looks_runaway(text):
            break
        loop = find_loop(text)
        text = text[:loop.unit_end] + "\n" + text[loop.end:].lstrip()
    return text


def looks_runaway(text: str) -> bool:
    """True when ``text`` contains a runaway repetition."""
    loop = find_loop(text)
    if loop is None or loop.chars < RUNAWAY_MIN_CHARS:
        return False
    long_unit = loop.unit_end - loop.start >= _LONG_UNIT_CHARS
    return loop.repeats >= (_LONG_UNIT_REPEATS if long_unit else RUNAWAY_MIN_REPEATS)
