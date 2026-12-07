"""Provenance for everything derived from a session transcript.

Two rules, applied to every layer built on session records (issue #137):

1. **Every derived statement cites its source.** The transcript is the source of
   truth; a record, a summary, a brief line or a recall hit is an index over it. A
   citation names ``transcript_path``, ``session_id`` and the turn range
   ``turn_start`` .. ``turn_end`` (inclusive) it came from.

2. **A claimed outcome needs a quote that is in the transcript.** When a model
   writes about a session ("what was decided", "what was fixed", a summary), each
   statement comes with a verbatim quote and the turns it is from. The quote is
   checked here by plain string matching, whitespace-normalized, against the text
   of exactly those turns. No model does the check. An outcome whose quote is not
   found is kept, but as ``unverified``: never shown in the session-start brief,
   marked in recall output, and counted by ``carta sessions index --json``.

**Turns.** A turn is one non-sidechain ``user`` or ``assistant`` line of the
transcript, numbered from 0 in file order (``conversation_turns``). Claude Code
writes one line per content block, so one assistant reply is often several turns.
The numbering depends only on the transcript file, so a citation can be opened at
the place it describes.

**Outcomes** are stored on the record as plain dicts::

    {"kind": "summary" | "final" | "commit" | ...,
     "text": "...",            # the statement
     "quote": "...",           # verbatim text from the cited turns
     "turn_start": int, "turn_end": int,
     "source": "model" | "rule",
     "status": "verified" | "unverified",
     "reason": "..."}          # why it is unverified; absent when verified

``source: "rule"`` outcomes are the copies the deterministic record builder makes
(the final message, commit subjects). They are checked the same way, as a
self-test of the citations, and counted separately so a model's drift is not
diluted by them.
"""
from __future__ import annotations

from pathlib import Path

from carta.sessions.transcript import TranscriptFile, block_text, content_blocks

VERIFIED = "verified"
UNVERIFIED = "unverified"

# A model's quote shorter than this proves nothing ("the", "done").
MIN_MODEL_QUOTE_CHARS = 12
# A model may cite at most this many turns for one quote: citing the whole session
# would make the check pass trivially.
MAX_MODEL_QUOTE_TURNS = 10
RULE_QUOTE_CHARS = 300

OUTCOME_KEYS = ("kind", "text", "quote", "turn_start", "turn_end", "source", "status")


# ---------------------------------------------------------------------------
# Turns
# ---------------------------------------------------------------------------

def is_turn(entry: dict) -> bool:
    """Whether a transcript line counts as a turn (see the module docstring)."""
    return entry.get("type") in ("user", "assistant") and not entry.get("isSidechain")


def conversation_turns(tf: TranscriptFile) -> list[dict]:
    """The transcript's turns, in order; a turn's index is its position here."""
    return [e for e in tf.entries if is_turn(e)]


def turn_text(entry: dict) -> str:
    """Searchable text of one turn: text blocks, tool results and the string inputs
    of tool calls (a shell command, a file path). Thinking blocks are left out."""
    parts: list[str] = []
    for b in content_blocks(entry):
        bt = b.get("type")
        if bt in ("text", "tool_result"):
            parts.append(block_text(b))
        elif bt == "tool_use" and isinstance(b.get("input"), dict):
            parts.extend(v for v in b["input"].values() if isinstance(v, str))
    return "\n".join(p for p in parts if p)


def turn_texts(tf: TranscriptFile) -> list[str]:
    return [turn_text(e) for e in conversation_turns(tf)]


# ---------------------------------------------------------------------------
# The quote check
# ---------------------------------------------------------------------------

def normalize_ws(s: str) -> str:
    """Collapse every run of whitespace to one space and strip the ends."""
    return " ".join((s or "").split())


def check_quote(quote: str, texts: list[str], turn_start, turn_end, *,
                model: bool = True) -> str | None:
    """``None`` when ``quote`` occurs in turns ``turn_start..turn_end`` of ``texts``;
    otherwise the reason it does not verify."""
    q = normalize_ws(quote)
    if not q:
        return "no_quote"
    if model and len(q) < MIN_MODEL_QUOTE_CHARS:
        return "quote_too_short"
    if not isinstance(turn_start, int) or not isinstance(turn_end, int) \
            or isinstance(turn_start, bool) or isinstance(turn_end, bool):
        return "no_turns"
    if turn_start < 0 or turn_end < turn_start or turn_end >= len(texts):
        return "bad_turn_range"
    if model and turn_end - turn_start + 1 > MAX_MODEL_QUOTE_TURNS:
        return "turn_range_too_wide"
    haystack = normalize_ws(" ".join(texts[turn_start:turn_end + 1]))
    return None if q in haystack else "quote_not_found"


def make_outcome(kind: str, text: str, quote: str = "", turn_start=None, turn_end=None,
                 source: str = "model") -> dict:
    """A new, not yet checked outcome (status ``unverified`` until ``verify``)."""
    return {"kind": kind, "text": text or "", "quote": quote or "",
            "turn_start": turn_start, "turn_end": turn_end, "source": source,
            "status": UNVERIFIED, "reason": "not_checked"}


def verify(outcome: dict, texts: list[str]) -> dict:
    """Run the quote check on ``outcome`` in place and return it."""
    reason = check_quote(outcome.get("quote", ""), texts, outcome.get("turn_start"),
                         outcome.get("turn_end"), model=outcome.get("source") != "rule")
    outcome.pop("reason", None)
    if reason is None:
        outcome["status"] = VERIFIED
    else:
        outcome["status"] = UNVERIFIED
        outcome["reason"] = reason
    return outcome


def outcomes_from_model(result, default_kind: str = "summary") -> list[dict]:
    """Normalize what a summarizer returned into outcomes (not yet checked).

    - ``None`` / ``""``: nothing.
    - a string: one outcome with no quote. It is stored, and stays unverified.
    - a dict ``{"text", "quote", "turn"}`` or ``{"text", "quote", "turn_start",
      "turn_end"}``, optionally with ``"kind"``: one outcome.
    - a list of such dicts or strings: one outcome each.
    """
    if result is None or result == "":
        return []
    items = result if isinstance(result, list) else [result]
    out = []
    for item in items:
        if isinstance(item, str):
            if item.strip():
                out.append(make_outcome(default_kind, item.strip()))
            continue
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        start = item.get("turn_start", item.get("turn"))
        end = item.get("turn_end", start)
        out.append(make_outcome(str(item.get("kind") or default_kind), text,
                                str(item.get("quote") or ""), start, end, source="model"))
    return out


def rule_quote(text: str, limit: int = RULE_QUOTE_CHARS) -> str:
    """A verbatim prefix of ``text`` for a rule outcome's quote, cut at a word."""
    t = normalize_ws(text)
    if len(t) <= limit:
        return t
    cut = t[:limit]
    return cut.rsplit(" ", 1)[0] if " " in cut else cut


def tally(outcomes: list[dict], into: dict | None = None) -> dict:
    """Add ``outcomes`` to a count ``{"total", "verified", "unverified", "by_source":
    {source: {"total", "verified", "unverified"}}}`` and refresh the shares."""
    t = into if into is not None else {"total": 0, "verified": 0, "unverified": 0,
                                       "by_source": {}}
    for o in outcomes or []:
        st = VERIFIED if o.get("status") == VERIFIED else UNVERIFIED
        src = t["by_source"].setdefault(str(o.get("source") or "model"),
                                        {"total": 0, "verified": 0, "unverified": 0})
        for bucket in (t, src):
            bucket["total"] += 1
            bucket[st] += 1
    for bucket in (t, *t["by_source"].values()):
        bucket["unverified_share"] = (round(bucket["unverified"] / bucket["total"], 4)
                                      if bucket["total"] else 0.0)
    return t


# ---------------------------------------------------------------------------
# Citations
# ---------------------------------------------------------------------------

def citation(transcript_path: str, session_id: str, turn_start, turn_end) -> dict:
    """A citation dict; ``source`` says whether the transcript is still on disk or the
    text can only be checked against the copy in the stored record."""
    exists = bool(transcript_path) and Path(transcript_path).exists()
    return {"transcript_path": transcript_path or "", "session_id": session_id or "",
            "turn_start": turn_start if isinstance(turn_start, int) else None,
            "turn_end": turn_end if isinstance(turn_end, int) else None,
            "transcript_exists": exists,
            "resolves_to": "transcript" if exists else "record"}


def turns_text(turn_start, turn_end) -> str:
    """``t3`` or ``t3-7``; ``t?`` when the range is unknown."""
    if not isinstance(turn_start, int):
        return "t?"
    if not isinstance(turn_end, int) or turn_end == turn_start:
        return f"t{turn_start}"
    return f"t{turn_start}-{turn_end}"


def format_citation(cite: dict) -> str:
    """One line for human output."""
    s = f"{cite.get('transcript_path') or '(no transcript path)'} " \
        f"{turns_text(cite.get('turn_start'), cite.get('turn_end'))}"
    if cite.get("turn_start") is None:
        s += " (turn range unknown: indexed before citations; re-index to add it)"
    if not cite.get("transcript_exists"):
        s += " (transcript pruned; cited text is the copy in the stored record)"
    return s


def summary_outcome(record: dict) -> dict | None:
    """The record's summary outcome, if any."""
    for o in record.get("outcomes") or []:
        if isinstance(o, dict) and o.get("kind") == "summary":
            return o
    return None


def verified_summary(record: dict) -> dict | None:
    """The summary outcome when it verified; ``None`` otherwise (the brief's gate)."""
    o = summary_outcome(record)
    return o if o and o.get("status") == VERIFIED else None
