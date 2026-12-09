"""Rule-based pre-gate for the recall hook: is this prompt an information need? (#166)

Some prompts ask nothing a document could answer — "yes", "go ahead", "commit
this", a `/command`, a pasted diff or log. Embedding and searching them costs
latency on every submission and only gives the gate a chance to inject noise.
`skip_reason()` spots those prompts with a few cheap string rules, before any
model or network call, and the hook then stays silent.

It is deliberately conservative: a skipped question is a recall miss nobody
sees, while a missed skip only costs what the hook costs today. So any sign of
a question — a "?" or a wh-word outside the pasted block — keeps the prompt.

Pure and stdlib-only: no config, no I/O, no carta imports. Switched on by
`proactive_recall.skip_non_questions` (default false).
"""
from __future__ import annotations

import re

# Any of these anywhere in the (non-pasted) text marks a question.
_WH_WORDS = re.compile(r"\b(what|why|how|where|when|which|who|whom|whose)\b", re.IGNORECASE)

# Every word of a confirmation must come from this set. Kept to acknowledgements
# and go-aheads; words that could start a request recall might serve ("run",
# "test", "fix", "explain") are deliberately absent.
_CONFIRM_WORDS = frozenset("""
    y yes yep yeah yup ya sure ok okay k kk alright fine right correct exactly
    agreed agree approve approved lgtm sgtm ack go ahead continue proceed carry
    on keep going next do it that this those these please pls plz thanks thank
    you ty thx sounds looks good great perfect nice cool awesome done and then
    now commit push merge ship let's lets let us no nope stop wait hold off
    retry again cancel
""".split())
_MAX_CONFIRM_WORDS = 8
_WORD = re.compile(r"[a-z']+")

# A Claude Code slash command: "/name" or "/plugin:name", then optional args.
# A file path ("/etc/hosts ...") has a second slash or a dot in its first token.
_SLASH_COMMAND = re.compile(r"^/[A-Za-z][\w:-]*(?:\s|$)")

# Pasted-block detection. Lines are classed one at a time; a prompt is a paste
# when it has enough non-blank lines and most of them are log/trace/diff lines.
_MIN_PASTE_LINES = 6
_PASTE_SHARE = 0.7
_DIFF_HEADER = re.compile(r"^(@@ -\d|diff --git |\+\+\+ |--- a/|--- /dev/null)", re.MULTILINE)
_DIFF_LINE = re.compile(r"^([+\- ]|@@ |diff --git |index [0-9a-f]+\.\.|new file mode|deleted file mode)")
_LOG_LINE = re.compile(
    r"^\s*("
    r"\[?\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}"                       # 2026-01-02 03:04 / ISO
    r"|\[?\d{2}:\d{2}:\d{2}"                                      # 03:04:05
    r"|\[?(TRACE|DEBUG|INFO|NOTICE|WARN|WARNING|ERROR|FATAL|CRITICAL)\b"  # level first
    r"|at [\w$.<>]+\(.*\)"                                        # JS / Java frame
    r"|File \".*\", line \d+"                                     # Python frame
    r"|Traceback \(most recent call last\)"
    r"|[\w.]*(Error|Exception)(:|$)"                              # ValueError: ...
    r"|\^+\s*$"                                                   # caret marker
    r")"
)
_FENCE = re.compile(r"^\s*(```|~~~)")
_PY_FRAME = re.compile(r'^\s*File ".*", line \d+')


def has_question(text: str) -> bool:
    """True when `text` shows any sign of asking something."""
    return "?" in text or bool(_WH_WORDS.search(text))


def skip_reason(prompt: str) -> str | None:
    """Why this prompt needs no recall, or None to run recall as usual.

    Returns "slash_command", "confirmation" or "pasted_log". Never raises on a
    string; the hook still wraps the call, since it must fail open.
    """
    text = (prompt or "").strip()
    if not text:
        return None

    if _SLASH_COMMAND.match(text):
        # Arguments that ask something are a question and keep recall.
        args = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
        return None if has_question(args) else "slash_command"

    if _is_confirmation(text):
        return "confirmation"

    if _is_paste(text):
        return "pasted_log"

    return None


def _is_confirmation(text: str) -> bool:
    if has_question(text) or len(text) > 80:
        return False
    words = _WORD.findall(text.lower())
    if not words or len(words) > _MAX_CONFIRM_WORDS:
        return False
    # Anything left once the words are removed (digits, paths, code) is content.
    if re.sub(r"[a-z'\s.,!:;()\-]+", "", text.lower()):
        return False
    return all(w in _CONFIRM_WORDS for w in words)


def _is_paste(text: str) -> bool:
    lines = [ln for ln in text.splitlines() if ln.strip() and not _FENCE.match(ln)]
    if len(lines) < _MIN_PASTE_LINES:
        return False
    # "+"/"-"/" " prefixes are diff lines only when the prompt carries a diff
    # header; otherwise a markdown bullet list would read as a removal hunk.
    diff = bool(_DIFF_HEADER.search(text))
    pasted, prose, after_frame = 0, [], False
    for ln in lines:
        # The indented source line Python prints under each frame is trace too.
        if (_LOG_LINE.match(ln) or (diff and _DIFF_LINE.match(ln))
                or (after_frame and ln[:1].isspace())):
            pasted += 1
        else:
            prose.append(ln)
        after_frame = bool(_PY_FRAME.match(ln))
    if pasted / len(lines) < _PASTE_SHARE:
        return False
    # A question written around the paste ("why does this fail?") keeps recall.
    return not has_question("\n".join(prose))
