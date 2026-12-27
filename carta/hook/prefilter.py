"""Rule-based pre-gate for the recall hook: is this prompt an information need? (#166)

Some prompts ask nothing a document could answer: "yes", "go ahead", a bare
`/command`, or the notice Claude Code submits when a background command ends.
Embedding and searching them costs latency on every submission and only gives
the gate a chance to inject noise. `skip_reason()` spots them with a few string
rules, before any model or network call, and the hook then stays silent.

It is deliberately narrow: a skipped question is a recall miss nobody sees,
while a missed skip only costs what the hook costs anyway. Every rule therefore
matches the WHOLE prompt against a closed shape; one word outside it keeps recall.

Kept on purpose, because each can be an information need without a "?":
- slash commands with arguments ("/plan the sprocket cache rework");
- pasted logs, stack traces and diffs (a pasted failure asks "why?");
- notifications of a failed command, a monitor event or a subagent's report.

Pure and stdlib-only: no config, no I/O, no carta imports. Switched by
`proactive_recall.skip_non_questions` (default true).
"""
from __future__ import annotations

import re

# Every word of a confirmation must come from this set. Kept to acknowledgements
# and go-aheads; words that could start a request recall might serve ("run",
# "test", "fix", "explain") are deliberately absent, as is every wh-word.
_CONFIRM_WORDS = frozenset("""
    y yes yep yeah yup ya sure ok okay k kk alright fine right correct exactly
    agreed agree approve approved lgtm sgtm ack go ahead continue proceed carry
    on keep going next do it that this those these please pls plz thanks thank
    you ty thx sounds looks good great perfect nice cool awesome done and then
    now commit push merge ship let's lets let us no nope stop wait hold off
    retry again cancel
""".split())
_MAX_CONFIRM_WORDS = 8

# "sorry, looks like we had an api error, please continue as you were": these words
# count only in front of a closing "continue", since "api error" alone is a need.
_RESUME_WORDS = _CONFIRM_WORDS | frozenset("""
    sorry looks like we had an a the api network connection error accidental
    accidentally interruption interrupted i was as were there
""".split())
_RESUME_TAIL = re.compile(r"\b(?:continue|carry on|keep going)(?: as you were)?$")
_MAX_RESUME_WORDS = 14

_WORD = re.compile(r"[a-z']+")
# Anything but plain words and light punctuation (a "?", digits, paths, code,
# non-Latin text) is content the word rules cannot read, so it keeps recall.
_PLAIN = re.compile(r"[a-z'\s.,!:;()\-]+")

# A bare Claude Code slash command, "/name" or "/plugin:name", with at most
# numbers and flags after it. A path has a second slash or a dot in its name.
_SLASH_COMMAND = re.compile(r"/[A-Za-z][\w:-]*(?:\s+(?:#?\d+|--?[A-Za-z][\w-]*))*")

# Claude Code submits these itself, through the same UserPromptSubmit hook.
_NOTIFICATION = re.compile(r"<task-notification>(.*?)</task-notification>", re.DOTALL)
_QUIET_STATUS = re.compile(r"<status>(?:completed|killed)</status>")
_NOTIFICATION_CONTENT = re.compile(r"<(?:result|event)\b")


def skip_reason(prompt: str) -> str | None:
    """Why this prompt needs no recall, or None to run recall as usual.

    Returns "task_notification", "slash_command" or "confirmation". The hook
    wraps the call: an error here must fail open into normal recall.
    """
    text = (prompt or "").strip()
    if not text:
        return None
    if _is_quiet_notification(text):
        return "task_notification"
    if _SLASH_COMMAND.fullmatch(text):
        return "slash_command"
    if _is_confirmation(text):
        return "confirmation"
    return None


def _is_quiet_notification(text: str) -> bool:
    """Only background-command endings that carry no output, error or user text."""
    if not text.startswith("<task-notification>"):
        return False
    if _NOTIFICATION.sub("", text).strip():
        return False   # the user (or another block) added something
    return all(_QUIET_STATUS.search(body) and not _NOTIFICATION_CONTENT.search(body)
               for body in _NOTIFICATION.findall(text))


def _is_confirmation(text: str) -> bool:
    low = text.lower().replace("\u2019", "'")
    if len(low) > 100 or not _PLAIN.fullmatch(low):
        return False
    words = _WORD.findall(low)
    if not words:
        return False
    if len(words) <= _MAX_CONFIRM_WORDS and all(w in _CONFIRM_WORDS for w in words):
        return True
    return (len(words) <= _MAX_RESUME_WORDS
            and bool(_RESUME_TAIL.search(" ".join(words)))
            and all(w in _RESUME_WORDS for w in words))
