"""Find and remove Carta's own OCR instructions in a model's answer (#240).

Given an image with no readable text, an OCR model can answer with the
instructions it was sent, once or in a loop, often as one long line mixed with
empty table tags. That text says nothing about the page but matches searches.

The answer is compared with the prompt word by word: a run of at least
``_RUN`` consecutive prompt words is an echo. Stdlib only.
"""
from __future__ import annotations

import html
import re
from functools import lru_cache

_RUN = 8  # consecutive prompt words; shorter runs occur in real documents
_MARKUP_WORDS = frozenset({"table", "html"})
_WORD = re.compile(r"[^\W_]+")
_TAG = re.compile(r"</?[A-Za-z][^<>]*>?")


@lru_cache(maxsize=16)
def _prompt_runs(prompt: str) -> tuple[frozenset, frozenset]:
    words = [w.lower() for w in _WORD.findall(prompt)]
    runs = frozenset(tuple(words[i:i + _RUN]) for i in range(len(words) - _RUN + 1))
    return runs, frozenset(words) | _MARKUP_WORDS


def _blank_tags(text: str) -> str:
    """``text`` with HTML tags and entities blanked out, every offset unchanged."""
    text = _TAG.sub(lambda m: " " * len(m.group()), text)
    return re.sub(r"&#?\w+;", lambda m: html.unescape(m.group())[:1].ljust(len(m.group())), text)


def _echo_spans(text: str, prompt: str) -> tuple[list[tuple[int, int]], list[str]]:
    """``(character spans that repeat the prompt, words outside them)``."""
    runs, vocabulary = _prompt_runs(prompt)
    found = [(m.group().lower(), m.start(), m.end()) for m in _WORD.finditer(_blank_tags(text))]
    echoed = [False] * len(found)
    for i in range(len(found) - _RUN + 1):
        if tuple(w for w, _, _ in found[i:i + _RUN]) in runs:
            echoed[i:i + _RUN] = [True] * _RUN
    if any(echoed):  # broken pieces of the prompt before, between and after the echoes
        i = 0
        while i < len(found):
            j = i
            while j < len(found) and not echoed[j]:
                j += 1
            if j > i and all(w in vocabulary for w, _, _ in found[i:j]):
                echoed[i:j] = [True] * (j - i)
            i = max(j, i) + 1
    spans: list[tuple[int, int]] = []
    previous = False
    for (_, start, end), hit in zip(found, echoed):
        if hit and previous:
            spans[-1] = (spans[-1][0], end)
        elif hit:
            spans.append((start, end))
        previous = hit
    return spans, [w for (w, _, _), hit in zip(found, echoed) if not hit]


def has_prompt_echo(text: str, prompt: str) -> bool:
    """Whether ``text`` repeats part of ``prompt``."""
    return bool(text) and bool(_echo_spans(text, prompt)[0])


def strip_prompt_echo(text: str, prompt: str) -> str:
    """``text`` without the parts that repeat ``prompt``; "" when nothing else is left.

    Text without an echo is returned as it is (the same object). What remains
    next to an echo and holds only words of the prompt goes with it: a cut edge, a
    code fence, an empty table.
    """
    if not text:
        return text
    spans, rest = _echo_spans(text, prompt)
    if not spans:
        return text
    if not rest:
        return ""
    out, at = [], 0
    for start, end in spans:
        out.append(re.sub(r"[ \t]*(?:[-*#>][ \t]*)?$", "", text[at:start]))
        at = end
        while at < len(text) and text[at] in ".,:;)":
            at += 1
    out.append(text[at:])
    return re.sub(r"\n{3,}", "\n\n", "\n".join(p for p in out if p.strip())).strip()
