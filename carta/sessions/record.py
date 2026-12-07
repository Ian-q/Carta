"""Build one deterministic session record from a transcript. No model call.

The record keeps what a later search needs to find the session and what a reader
needs once the transcript itself has been pruned: where and when it ran, what the
user typed (verbatim — the highest-signal text in a transcript), which files were
edited, which issues, PRs and commits it touched, and the final assistant message.

Hook output, injected context, task notifications, tool results and subagent
sidechains are all excluded from the prompts.

``SessionRecord.summary`` is the seam for an optional local-model summary: the
builder always leaves it ``None``, ``render_record`` includes it when set, and the
indexer accepts a ``summarize`` callable that fills it before rendering.

Provenance (``carta.sessions.provenance``): every copied item carries the turn it
came from (``prompt_turns``, ``file_turns``, ``commit_turns``, ``final_turn``), and
``outcomes`` holds the checked statements about the session, each with a verbatim
quote and its turn range.
"""
from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from carta.sessions import provenance as prov
from carta.sessions.project import Location, locate
from carta.sessions.transcript import TranscriptFile, block_text, content_blocks

# Bump when the record's content or rendering changes, so `carta sessions index`
# rebuilds records written by an older builder.
RECORD_VERSION = 2   # 2: turn citations and checked outcomes (#137)

EDIT_TOOLS = {"Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path",
              "NotebookEdit": "notebook_path"}

_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
_CMD_NAME_RE = re.compile(r"<command-name>(.*?)</command-name>", re.S)
_CMD_ARGS_RE = re.compile(r"<command-args>(.*?)</command-args>", re.S)
# Text a user line carries that the user did not type.
_NOISE_PREFIXES = (
    "<task-notification>", "<local-command-", "<bash-input>", "<bash-stdout>",
    "<bash-stderr>", "<system-reminder>", "<user-prompt-submit-hook>",
    "[Request interrupted", "Caveat: The messages below",
    "This session is being continued from a previous conversation",
)
# A slash command as typed_prompt renders it: "/model", "/review carefully".
_SLASH_RE = re.compile(r"^/[A-Za-z][\w:.-]*(?:\s|$)")
# Markers Claude Code puts in a prompt for an attachment; their numbers are not issues.
_ATTACHMENT_RE = re.compile(r"\[(?:Image|Pasted text|File)\s*#\d+[^\]]*\]", re.I)
_COMMIT_CMD_RE = re.compile(r"\bgit\b[^|;&\n]*?\bcommit\b")
_HEREDOC_RE = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?[^\n]*\n(.*?)\n\s*\1\b", re.S)
_MSG_RE = re.compile(r"""(?:\s-[a-zA-Z]*m|--message)(?:\s+|=)(["'])(.*?)(?<!\\)\1""", re.S)
_COMMIT_RE = re.compile(r"^\[([^\s\]]+)(?: \(root-commit\))? ([0-9a-f]{7,40})\] (.+)$", re.M)
_PR_RES = (
    re.compile(r"\bpull/(\d{1,6})\b"),
    re.compile(r"\bPR\s*#?(\d{1,6})\b"),
    re.compile(r"\bpull request\s*#?(\d{1,6})\b", re.I),
    re.compile(r"\bgh pr (?:view|checkout|merge|diff|checks|comment|edit|close|review|ready)"
               r" (\d{1,6})\b"),
)
# Issue references anywhere in a session: explicit forms only.
_ISSUE_RES = (
    re.compile(r"\bissues/(\d{1,6})\b"),
    re.compile(r"\bgh issue (?:view|comment|close|edit|reopen|develop) (\d{1,6})\b"),
    re.compile(r"\b(?:refs?|fix(?:es|ed)?|close[sd]?|resolve[sd]?|see|issue)\b:?\s*"
               r"#(\d{1,6})\b", re.I),
)
# A bare "#123" counts only in text a person wrote (a prompt) or a commit subject;
# in assistant prose and shell commands it is too often a list number or a marker.
_BARE_ISSUE_RE = re.compile(r"(?<![\w&/#])#(\d{1,6})\b")


@dataclass
class RecordLimits:
    """Size caps, so one runaway session cannot dominate the index."""

    max_prompts: int = 60
    max_prompt_chars: int = 2000
    max_final_chars: int = 3000
    max_files: int = 100
    max_refs: int = 50
    max_commits: int = 50

    @classmethod
    def from_config(cls, cfg: dict) -> "RecordLimits":
        raw = ((cfg.get("sessions") or {}).get("limits") or {})
        known = {k: int(v) for k, v in raw.items() if k in cls.__dataclass_fields__}
        return cls(**known)


@dataclass
class SessionRecord:
    session_id: str
    transcript_path: str
    repo: str
    repo_root: str
    worktree: str
    worktree_path: str
    cwd: str
    branch: str
    entrypoint: str          # how the session was driven: "cli", "sdk-py", ... ("" if unknown)
    started_at: str          # ISO-8601 UTC
    ended_at: str
    start_ts: int            # epoch seconds, for range filters
    end_ts: int
    date: str                # local calendar date of the start, YYYY-MM-DD
    title: str = ""
    prompts: list[str] = field(default_factory=list)
    prompts_total: int = 0
    files_edited: list[str] = field(default_factory=list)
    issues: list[int] = field(default_factory=list)
    prs: list[int] = field(default_factory=list)
    commits: list[str] = field(default_factory=list)
    final_text: str = ""
    summary: str | None = None
    # Provenance: turn indexes (see carta.sessions.provenance) of the copied items,
    # parallel to prompts / files_edited / commits, and the checked outcomes.
    turn_count: int = 0
    prompt_turns: list[int] = field(default_factory=list)
    file_turns: list[int] = field(default_factory=list)
    commit_turns: list[int] = field(default_factory=list)
    final_turn: int | None = None
    outcomes: list[dict] = field(default_factory=list)
    record_version: int = RECORD_VERSION

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# Line classification
# ---------------------------------------------------------------------------

def typed_prompt(entry: dict, *, allow_sdk: bool = False) -> str | None:
    """The text the user typed on this line, or ``None`` if it is anything else.

    Lines a program wrote through the Agent SDK (``promptSource: "sdk"``) count only
    with ``allow_sdk``: by default a scripted session is not a person's session.
    """
    if entry.get("type") != "user":
        return None
    if (entry.get("isSidechain") or entry.get("isMeta") or entry.get("isCompactSummary")
            or entry.get("isVisibleInTranscriptOnly")):
        return None
    origin = entry.get("origin")
    if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
        return None
    source = entry.get("promptSource")
    if source == "system" or (source == "sdk" and not allow_sdk):
        return None
    blocks = content_blocks(entry)
    if any(b.get("type") == "tool_result" for b in blocks):
        return None
    text = "\n".join(block_text(b) for b in blocks if b.get("type") == "text")
    if "<command-name>" in text:
        name = _CMD_NAME_RE.search(text)
        args = _CMD_ARGS_RE.search(text)
        text = f"{name.group(1).strip() if name else ''} {args.group(1).strip() if args else ''}"
    text = _REMINDER_RE.sub("", text).strip()
    if not text or text.startswith(_NOISE_PREFIXES):
        return None
    return text


def commit_subject(command: str) -> str | None:
    """Subject line of the commit a ``git commit`` shell command makes, when the
    message is on the command line (``-m "..."`` or a here-document). Needed because
    agents commit with ``-q``, whose output does not repeat the subject.
    """
    if not _COMMIT_CMD_RE.search(command):
        return None
    m = _HEREDOC_RE.search(command)
    body = m.group(2) if m else None
    if body is None:
        m = _MSG_RE.search(command)
        body = m.group(2) if m else None
    if not body:
        return None
    for line in body.splitlines():
        line = line.strip()
        if line:
            return line[:200]
    return None


def _parse_ts(s) -> datetime | None:
    if not isinstance(s, str) or not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _cap_text(s: str, n: int) -> str:
    s = s.strip()
    return s if len(s) <= n else s[:n].rstrip() + "…"


def _cap_list_ends(items: list, n: int) -> list:
    """Keep the first and last halves of ``items`` when it is longer than ``n``."""
    if len(items) <= n:
        return list(items)
    head = (n + 1) // 2
    tail = n - head
    return list(items[:head]) + (list(items[-tail:]) if tail else [])


def _rel(path: str, loc: Location) -> str:
    """``path`` relative to the session's worktree (or the repo root) when inside it."""
    for candidate in (path, os.path.realpath(path)):
        for base in (loc.worktree_path, loc.repo_root):
            if candidate == base or candidate.startswith(base.rstrip("/") + "/"):
                return candidate[len(base):].lstrip("/") or "."
    return path


def _refs(texts: list[str], personal: list[str] | None = None
          ) -> tuple[list[int], list[int]]:
    """``(prs, issues)`` named in ``texts`` (explicit forms only) and in ``personal``
    (prompts and commit subjects, where a bare ``#123`` also counts). Attachment
    markers such as ``[Image #1]`` are removed first."""
    prs: set[int] = set()
    issues: set[int] = set()
    texts = [_ATTACHMENT_RE.sub(" ", t) for t in texts]
    personal = [_ATTACHMENT_RE.sub(" ", t) for t in (personal or [])]
    for t in texts + personal:
        for rx in _PR_RES:
            prs.update(int(m) for m in rx.findall(t))
        for rx in _ISSUE_RES:
            issues.update(int(m) for m in rx.findall(t))
    for t in personal:
        issues.update(int(m) for m in _BARE_ISSUE_RE.findall(t))
    prs.discard(0)
    issues.discard(0)
    return sorted(prs), sorted(issues - prs)


# ---------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------

def build_record(tf: TranscriptFile, *, repo_root: Path, worktrees: list[Path] | None = None,
                 limits: RecordLimits | None = None,
                 include_sdk: bool = False) -> SessionRecord | None:
    """Build the session record for one transcript.

    Returns ``None`` when the transcript has no typed prompt (nothing a person asked
    for) or when its working directory is outside the project. ``include_sdk`` also
    counts prompts a program sent through the Agent SDK (see ``typed_prompt``).
    """
    limits = limits or RecordLimits()
    main = [e for e in tf.entries if not e.get("isSidechain")]

    cwd = next((e["cwd"] for e in main if isinstance(e.get("cwd"), str) and e["cwd"]), "")
    loc = locate(cwd, repo_root, worktrees)
    if loc is None:
        return None

    prompts: list[str] = []
    prompt_turns: list[int] = []
    final_text = ""
    final_turn: int | None = None
    files: list[str] = []
    file_turns: list[int] = []
    commits: list[str] = []
    commit_turns: list[int] = []
    personal_texts: list[str] = []          # where a bare "#123" counts as a ref
    turn = -1                              # index of the current turn (provenance)
    ref_texts: list[str] = []
    pr_links: set[int] = set()
    branch = ""
    ai_title = custom_title = ""
    times: list[datetime] = []
    pending_commits: dict[str, tuple[str, int]] = {}   # tool_use id -> (subject, turn)
    entrypoints: dict[str, int] = {}

    for e in main:
        t = e.get("type")
        if prov.is_turn(e):
            turn += 1
        dt = _parse_ts(e.get("timestamp"))
        if dt is not None and t in ("user", "assistant", "system", "attachment"):
            times.append(dt)
        if isinstance(e.get("gitBranch"), str) and e["gitBranch"]:
            branch = e["gitBranch"]
        if t == "ai-title" and isinstance(e.get("aiTitle"), str):
            ai_title = e["aiTitle"].strip()
        elif t == "custom-title" and isinstance(e.get("customTitle"), str):
            custom_title = e["customTitle"].strip()
        elif t == "pr-link" and isinstance(e.get("prNumber"), int):
            pr_links.add(e["prNumber"])
        elif t == "user":
            if isinstance(e.get("entrypoint"), str):
                entrypoints[e["entrypoint"]] = entrypoints.get(e["entrypoint"], 0) + 1
            p = typed_prompt(e, allow_sdk=include_sdk)
            if p is not None:
                if not prompts or prompts[-1] != p:
                    prompts.append(p)
                    prompt_turns.append(turn)
                personal_texts.append(p)
                continue
            for b in content_blocks(e):
                if b.get("type") != "tool_result":
                    continue
                found = [(m.group(3).strip(), turn)
                         for m in _COMMIT_RE.finditer(block_text(b))]
                pending = pending_commits.pop(b.get("tool_use_id"), None)
                if pending and not b.get("is_error") and not found:
                    found = [pending]
                for subject, at in found:
                    if subject not in commits:
                        commits.append(subject)
                        commit_turns.append(at)
        elif t == "assistant" and not e.get("isApiErrorMessage"):
            texts = []
            for b in content_blocks(e):
                bt = b.get("type")
                if bt == "text" and block_text(b).strip():
                    texts.append(block_text(b))
                elif bt == "tool_use":
                    name = b.get("name")
                    inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                    key = EDIT_TOOLS.get(name)
                    if key and isinstance(inp.get(key), str):
                        rel = _rel(inp[key], loc)
                        if rel not in files:
                            files.append(rel)
                            file_turns.append(turn)
                    elif name == "Bash" and isinstance(inp.get("command"), str):
                        ref_texts.append(inp["command"])
                        subject = commit_subject(inp["command"])
                        if subject and isinstance(b.get("id"), str):
                            pending_commits[b["id"]] = (subject, turn)
            if texts:
                final_text = "\n\n".join(texts)
                final_turn = turn
                ref_texts.extend(texts)

    if not prompts:
        return None

    prs, issues = _refs(ref_texts, personal_texts + commits)
    prs = sorted(set(prs) | pr_links)
    issues = [i for i in issues if i not in prs]

    if times:
        start, end = min(times), max(times)
    else:
        start = end = datetime.fromtimestamp(tf.path.stat().st_mtime, tz=timezone.utc)

    rec = SessionRecord(
        session_id=tf.session_id,
        transcript_path=str(tf.path),
        repo=loc.repo,
        repo_root=loc.repo_root,
        worktree=loc.worktree,
        worktree_path=loc.worktree_path,
        cwd=cwd,
        branch=branch,
        entrypoint=max(entrypoints, key=entrypoints.get) if entrypoints else "",
        started_at=start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        ended_at=end.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        start_ts=int(start.timestamp()),
        end_ts=int(end.timestamp()),
        date=local_date(int(start.timestamp())),
        title=custom_title or ai_title,
        prompts=[_cap_text(p, limits.max_prompt_chars)
                 for p in _cap_list_ends(prompts, limits.max_prompts)],
        prompts_total=len(prompts),
        files_edited=files[:limits.max_files],
        issues=issues[:limits.max_refs],
        prs=prs[:limits.max_refs],
        commits=commits[:limits.max_commits],
        final_text=_cap_text(final_text, limits.max_final_chars),
        turn_count=turn + 1,
        prompt_turns=_cap_list_ends(prompt_turns, limits.max_prompts),
        file_turns=file_turns[:limits.max_files],
        commit_turns=commit_turns[:limits.max_commits],
        final_turn=final_turn,
    )
    try:
        rec.outcomes = rule_outcomes(rec, final_text, prov.turn_texts(tf))
    except Exception:   # a derived layer never costs the record
        rec.outcomes = []
    return rec


def rule_outcomes(rec: SessionRecord, final_text: str, texts: list[str]) -> list[dict]:
    """The builder's own copies as checked outcomes: the final message and each commit
    subject, each quoting the turn it was copied from (``source: "rule"``)."""
    out = []
    if final_text.strip() and rec.final_turn is not None:
        out.append(prov.make_outcome("final", prov.rule_quote(final_text, 200),
                                     prov.rule_quote(final_text), rec.final_turn,
                                     rec.final_turn, source="rule"))
    for subject, at in zip(rec.commits, rec.commit_turns):
        out.append(prov.make_outcome("commit", subject, subject, at, at, source="rule"))
    return [prov.verify(o, texts) for o in out]


def is_command_prompt(text: str) -> bool:
    """Whether a stored prompt is a slash command, a command wrapper or continuation
    boilerplate rather than something a person wrote (records indexed before these
    were filtered may still hold them)."""
    t = (text or "").strip()
    return (not t or bool(_SLASH_RE.match(t)) or t.startswith(_NOISE_PREFIXES)
            or t.startswith(("<command-", "<local-command-")))


def headline_index(prompts: list[str]) -> int | None:
    """Index of the first prompt a person actually typed, or ``None``."""
    return next((i for i, p in enumerate(prompts or []) if not is_command_prompt(p)), None)


def headline_prompt(prompts: list[str]) -> str:
    """The first prompt a person actually typed; ``""`` when every one is a command."""
    i = headline_index(prompts)
    return prompts[i] if i is not None else ""


def local_date(epoch_s: int) -> str:
    """Calendar date of an epoch time in this machine's local timezone."""
    return datetime.fromtimestamp(epoch_s).strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def record_heading(rec: SessionRecord) -> str:
    """One-line identity of a session: the contextual header for its chunks."""
    where = rec.repo if rec.worktree == rec.repo else f"{rec.repo}/{rec.worktree}"
    branch = f" ({rec.branch})" if rec.branch else ""
    return f"Session {rec.date} {where}{branch}"


def render_record(rec: SessionRecord) -> str:
    """The record as Markdown: the text that is chunked and embedded."""
    return "\n".join(text for text, _ in render_record_lines(rec)) + "\n"


def _turn(seq: list, i: int):
    v = seq[i] if i < len(seq) else None
    return (v, v) if isinstance(v, int) else None


def render_record_lines(rec: SessionRecord) -> list[tuple[str, tuple[int, int] | None]]:
    """``render_record``'s lines, each with the turn range it was copied from, or
    ``None`` for lines that describe the whole session (title, metadata, headings)."""
    def _local(ts: int) -> str:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")

    first = headline_prompt(rec.prompts)
    title = rec.title or (first.splitlines()[0][:100] if first else record_heading(rec))
    lines = [f"# {title}", ""]
    meta = [f"{_local(rec.start_ts)} to {_local(rec.end_ts)}", f"repo {rec.repo}",
            f"worktree {rec.worktree}"]
    if rec.branch:
        meta.append(f"branch {rec.branch}")
    lines.append(" · ".join(meta))
    refs = []
    if rec.issues:
        refs.append("Issues: " + ", ".join(f"#{n}" for n in rec.issues))
    if rec.prs:
        refs.append("PRs: " + ", ".join(f"#{n}" for n in rec.prs))
    if refs:
        lines.append(" · ".join(refs))
    out: list[tuple[str, tuple[int, int] | None]] = [(ln, None) for ln in lines]
    if rec.summary:
        so = prov.summary_outcome({"outcomes": rec.outcomes}) or {}
        verified = so.get("status") == prov.VERIFIED
        span = (so["turn_start"], so["turn_end"]) if verified else None
        out += [("", None), ("## Summary" if verified else "## Summary (unverified)", None),
                ("", None), (rec.summary.strip(), span)]
    out += [("", None), ("## Prompts", None), ("", None)]
    out += [(f"{i}. {p}", _turn(rec.prompt_turns, i - 1))
            for i, p in enumerate(rec.prompts, 1)]
    if rec.prompts_total > len(rec.prompts):
        out.append((f"({rec.prompts_total - len(rec.prompts)} more prompts in the middle "
                    f"of the session are not shown)", None))
    if rec.files_edited:
        out += [("", None), ("## Files edited", None), ("", None)]
        out += [(f"- {f}", _turn(rec.file_turns, i)) for i, f in enumerate(rec.files_edited)]
    if rec.commits:
        out += [("", None), ("## Commits", None), ("", None)]
        out += [(f"- {c}", _turn(rec.commit_turns, i)) for i, c in enumerate(rec.commits)]
    if rec.final_text:
        span = (rec.final_turn, rec.final_turn) if rec.final_turn is not None else None
        out += [("", None), ("## Final message", None), ("", None), (rec.final_text, span)]
    return out
