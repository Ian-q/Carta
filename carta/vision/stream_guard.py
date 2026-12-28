"""Read one streamed Ollama OCR/vision reply and say whether it really finished (#229).

Ollama reports a generation that ended by itself with ``done: true`` and
``done_reason: "stop"``. Everything else is an unfinished call, and older Carta
versions stored it as a good page:

* an ``error`` line in the middle of the stream ("token repeat limit reached",
  Ollama 0.34.1+), or a stream that just ends without ``done`` (0.30 to 0.34.0);
* ``done_reason: "length"``: the output cap or the context window was hit;
* a repetition, or a call that runs past the time limit: both stopped here.

glm-ocr builds pulled before the model was republished do this on nearly every
page under Ollama 0.30+: they lack the metadata naming their end-of-turn token,
so the server does not stop there. It drops the token's (empty) text and aborts
after a run of them. The visible text is then usually the whole page, but the
stream cannot prove it, so such a page is kept and still marked for a retry.
"""
from __future__ import annotations

import json
import time
from typing import Iterable, Optional

from carta.vision.repetition import collapse_runaway, find_loop, looks_runaway

NO_END = "no_end_token"      # aborted or cut off, no visible repetition
REPEATED = "repeated"        # visible repetition, trimmed
TOKEN_CAP = "token_cap"      # num_predict or the context window ran out
TIME_LIMIT = "time_limit"
BROKEN = "stream_error"      # any other error or a dropped connection

_CHECK_EVERY_CHARS = 1500    # how often the growing text is tested for a loop
# Only the end of the text is tested while streaming: room for a page-long unit.
_CHECK_WINDOW_CHARS = 12000
# A tail is trimmed on weaker evidence than a page is flagged: the call has
# already failed to end, so three copies in a row are not a table.
_TRIM_MIN_REPEATS = 3
_TRIM_MIN_CHARS = 30
# Stricter when the page probably ended by itself (NO_END): the last rows of a
# real table ("Reserved | -") must survive.
_NO_END_MIN_REPEATS = 8
_NO_END_MIN_CHARS = 200


class VisionText(str):
    """The text of one call. ``problem`` is None when the call finished by itself."""

    problem: Optional[str] = None
    detail: str = ""
    model: str = ""

    @classmethod
    def make(cls, text: str, problem: Optional[str] = None, detail: str = "",
             model: str = "") -> "VisionText":
        out = cls(text)
        out.problem, out.detail, out.model = problem, detail, model
        return out


def trim_repeated_tail(text: str, min_repeats: int = _TRIM_MIN_REPEATS,
                       min_chars: int = _TRIM_MIN_CHARS) -> str:
    """Drop the repeated end of an unfinished reply, keeping the first copy."""
    text = text.rstrip()
    for _ in range(3):  # a trimmed loop can uncover another one in front of it
        loop = find_loop(text)
        at_end = loop is not None and len(text) - loop.end <= max(
            40, loop.unit_end - loop.start)
        if not (at_end and loop.repeats >= min_repeats
                and loop.chars >= min_chars):
            break
        text = text[:loop.unit_end].rstrip()
    return _drop_repeated_lines(text)


def _drop_repeated_lines(text: str) -> str:
    """Drop trailing lines that all appeared earlier: a page being read twice.

    Needs a block with at least three different such lines and some length to it,
    so the identical last rows of a table survive.
    """
    lines = text.split("\n")
    first_seen: dict = {}
    for i, line in enumerate(lines):
        first_seen.setdefault(line.strip(), i)
    cut = len(lines)
    kept_chars = 0
    seen: set = set()
    while cut > 0:
        line = lines[cut - 1].strip()
        repeated = not line or first_seen[line] < cut - 1
        if not repeated and cut == len(lines):  # the last line may be cut short
            repeated = any(prev.strip().startswith(line) for prev in lines[:cut - 1])
        if not repeated:
            break
        kept_chars += len(line)
        if line:
            seen.add(line)
        cut -= 1
    if len(seen) < 3 or kept_chars < 80:
        return text
    return "\n".join(lines[:cut]).rstrip()


def read_stream(lines: Iterable, *, model: str = "", cancel_event=None,
                max_seconds: float = 0) -> VisionText:
    """Collect a streamed ``/api/generate`` reply into a :class:`VisionText`.

    Raises RuntimeError when the call was cancelled, or failed with no text.
    """
    parts: list[str] = []
    size = 0
    next_check = _CHECK_EVERY_CHARS
    problem: Optional[str] = NO_END
    detail = "the stream ended without a final message"
    started = time.monotonic()
    try:
        for line in lines:
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("vision call cancelled (page timed out)")
            if line:
                msg = json.loads(line)
                if msg.get("error"):
                    detail = str(msg["error"])[:200]
                    problem = NO_END if "repeat limit" in detail else BROKEN
                    break
                piece = msg.get("response") or ""
                parts.append(piece)
                size += len(piece)
                if msg.get("done"):
                    capped = msg.get("done_reason") == "length"
                    problem = TOKEN_CAP if capped else None
                    detail = "stopped at the output cap or context window" if capped else ""
                    break
                if size >= next_check:
                    next_check = size + _CHECK_EVERY_CHARS
                    if _ends_in_loop("".join(parts)[-_CHECK_WINDOW_CHARS:]):
                        problem, detail = REPEATED, "stopped: the output was repeating itself"
                        break
            if max_seconds and time.monotonic() - started > max_seconds:
                problem = TIME_LIMIT
                detail = f"stopped after {max_seconds:g}s (embed.vision_call_max_s)"
                break
    except OSError as exc:  # requests' exceptions: the connection dropped mid-reply
        if not parts:
            raise
        problem, detail = BROKEN, f"{type(exc).__name__}: {exc}"[:200]
    text = "".join(parts).strip()
    if problem is None:
        if looks_runaway(text):  # it looped and then recovered
            return VisionText.make(collapse_runaway(text), REPEATED,
                                   "the output repeated itself", model)
        return VisionText.make(text, model=model)
    trimmed = (trim_repeated_tail(text, _NO_END_MIN_REPEATS, _NO_END_MIN_CHARS)
               if problem == NO_END else trim_repeated_tail(text))
    trimmed = collapse_runaway(trimmed).strip()
    if problem == NO_END and len(trimmed) < len(text):
        problem = REPEATED
    if not trimmed:
        raise RuntimeError(f"no usable text ({problem}: {detail})")
    return VisionText.make(trimmed, problem, detail, model)


def _ends_in_loop(tail: str) -> bool:
    if not looks_runaway(tail):
        return False
    loop = find_loop(tail)
    return len(tail) - loop.end <= loop.unit_end - loop.start + 40
