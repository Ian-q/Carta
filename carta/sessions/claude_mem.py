"""Import session history from claude-mem into ``{project}_sessions``.

claude-mem (a Claude Code plugin) keeps its own SQLite store, by default
``~/.claude-mem/claude-mem.db``. Its records outlive Claude Code's transcripts, so a
one-off import keeps "what did we do in the summer" searchable after the transcripts
are pruned (#137, "Importing history").

What is read (the store is opened read-only, ``mode=ro``; nothing is ever written):

- ``sdk_sessions``: one row per Claude Code session. ``content_session_id`` is the
  Claude Code session id (the transcript's file stem), ``memory_session_id`` is
  claude-mem's own id, plus ``project``, ``cwd``, ``custom_title`` and start/end
  times in epoch milliseconds.
- ``observations``: model-written notes keyed by ``memory_session_id`` (``type``,
  ``title``, ``subtitle``, ``narrative``, ``files_modified`` as a JSON list).
- ``session_summaries``: model-written summaries keyed by ``memory_session_id``
  (``request``, ``investigated``, ``learned``, ``completed``, ``next_steps``,
  ``notes``).
- ``user_prompts``: the user's prompts, keyed by ``content_session_id``.

A row belongs to the project when its ``project`` is the project's name or
``<name>/<worktree>`` (claude-mem names worktree sessions that way), or when its
``merged_into_project`` is the name. Observations and summaries whose session row is
gone are still imported, grouped by ``memory_session_id``.

Each claude-mem session becomes one session record, rendered to Markdown and chunked
exactly like a transcript record, with the same payload fields plus:

- ``source: "claude-mem"`` and ``verified: false``. The text is derived (a model
  wrote it) and there is no transcript to check a quote against, so per #137 the
  record never appears in the session-start brief and recall marks it unverified.
- the citation that exists: ``claude_session_id`` (the transcript's would-be stem),
  ``claude_mem_session_id``, ``claude_mem_project``, start and end times, and
  ``source_citation`` naming the store row. It is kept apart from the ``citation``
  dict recall builds for every hit (#151), which points at a transcript and turn
  range an import does not have.

Its ``session_id`` is ``claude-mem:<memory_session_id>``, never the bare Claude Code
id, so a transcript record and an import can never share (or delete) each other's
points.

**Dedupe.** A claude-mem session whose Claude Code session id is already indexed from
its transcript, or whose transcript is still on disk (``carta sessions index
--backfill`` will index it verbatim), is skipped: the transcript is the source of
truth and its record is built from it, not from a model's notes about it.

**Idempotent.** Point IDs depend only on the session and chunk index; chunk 0 stores
an ``import_sha`` of the rendered text, and a session whose stored hash matches is
skipped without embedding. ``--purge`` removes every imported point.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from qdrant_client import QdrantClient
from qdrant_client.models import (
    FieldCondition,
    Filter,
    FilterSelector,
    HasIdCondition,
    MatchValue,
)

from carta.embed.embed import (
    UPSERT_CLIENT_TIMEOUT_S, _point_id_versioned, dense_only_allowed, upsert_chunks,
)
from carta.embed.parse import apply_contextual_headers, chunk_text
from carta.sessions.index import (
    DOC_TYPE,
    SessionIndexError,
    ensure_sessions_collection,
    sessions_collection,
)
from carta.sessions.project import git_worktrees, locate, main_checkout
from carta.sessions.record import (
    RecordLimits,
    SessionRecord,
    _cap_list_ends,
    _cap_text,
    _refs,
    _rel,
    local_date,
    record_heading,
)
from carta.qdrant import make_client

SOURCE = "claude-mem"
DEFAULT_DB = "~/.claude-mem/claude-mem.db"
IMPORT_VERSION = 2   # 2: store citation renamed to source_citation
# Point IDs are generation 1 forever: a changed import overwrites the same IDs and
# deletes the chunks it no longer has.
GENERATION = 1
# "Information that ... shouldn't leak into further content" (claude-mem's own
# definition); kept out unless asked for.
SENSITIVE_TYPES = frozenset({"sensitive"})
REQUIRED_TABLES = ("sdk_sessions", "observations", "session_summaries", "user_prompts")
SUMMARY_FIELDS = (("request", "Request"), ("investigated", "Investigated"),
                  ("learned", "Learned"), ("completed", "Completed"),
                  ("next_steps", "Next steps"), ("notes", "Notes"))
_IN_BATCH = 500


class ClaudeMemError(RuntimeError):
    """The store is missing, unreadable, or not a claude-mem database."""


@dataclass
class ImportLimits:
    """Caps on the derived text, on top of ``RecordLimits`` for prompts and files."""

    max_observations: int = 120
    max_summaries: int = 12
    max_field_chars: int = 1500
    max_narrative_chars: int = 600


@dataclass
class CmSession:
    """Everything the store holds about one claude-mem session."""

    key: str                      # memory_session_id, or content_session_id without one
    memory_session_id: str | None = None
    content_session_id: str | None = None
    project: str = ""
    platform_source: str = ""
    cwd: str = ""
    custom_title: str = ""
    started_ms: int | None = None
    completed_ms: int | None = None
    observations: list[dict] = field(default_factory=list)
    summaries: list[dict] = field(default_factory=list)
    prompts: list[tuple[int, str]] = field(default_factory=list)

    def times_ms(self) -> list[int]:
        out = [t for t in (self.started_ms, self.completed_ms) if t]
        out += [o["created_at_epoch"] for o in self.observations if o.get("created_at_epoch")]
        out += [s["created_at_epoch"] for s in self.summaries if s.get("created_at_epoch")]
        return out


# ---------------------------------------------------------------------------
# Reading the store
# ---------------------------------------------------------------------------

def open_store(db_path: str | Path) -> sqlite3.Connection:
    """Open claude-mem's database read-only. Raises ``ClaudeMemError``."""
    path = Path(os.path.expanduser(str(db_path)))
    if not path.is_file():
        raise ClaudeMemError(f"claude-mem database not found: {path}")
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        have = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")}
    except sqlite3.Error as e:
        raise ClaudeMemError(f"cannot read {path}: {e}") from e
    missing = [t for t in REQUIRED_TABLES if t not in have]
    if missing:
        conn.close()
        raise ClaudeMemError(f"{path} is not a claude-mem database (missing tables: "
                             f"{', '.join(missing)})")
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _project_clause(cols: set[str], names: list[str]) -> tuple[str, list]:
    """SQL matching rows of any project in ``names``, its worktrees, or merged into it.

    Worktree names are matched with ``substr`` rather than ``LIKE`` so an ``_`` or ``%``
    in a project name is not a wildcard.
    """
    parts, args = [], []
    for n in names:
        parts.append("project = ?")
        args.append(n)
        parts.append("substr(project, 1, ?) = ?")
        args += [len(n) + 1, n + "/"]
        if "merged_into_project" in cols:
            parts.append("merged_into_project = ?")
            args.append(n)
    return "(" + " OR ".join(parts) + ")", args


def _json_list(raw) -> list:
    if not raw:
        return []
    try:
        val = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [v for v in val if isinstance(v, str)] if isinstance(val, list) else []


def load_sessions(conn: sqlite3.Connection, projects: list[str], *,
                  include_sensitive: bool = False) -> list[CmSession]:
    """Every claude-mem session of ``projects`` that has something to import,
    oldest first."""
    sessions: dict[str, CmSession] = {}

    def _get(key: str) -> CmSession:
        if key not in sessions:
            sessions[key] = CmSession(key=key, memory_session_id=key)
        return sessions[key]

    obs_cols = _columns(conn, "observations")
    where, args = _project_clause(obs_cols, projects)
    want = ["id", "memory_session_id", "project", "type", "title", "subtitle", "narrative",
            "files_modified", "prompt_number", "created_at_epoch"]
    sel = ", ".join(c if c in obs_cols else f"NULL AS {c}" for c in want)
    for r in conn.execute(f"SELECT {sel} FROM observations WHERE {where} "
                          f"ORDER BY created_at_epoch, id", args):
        if not include_sensitive and r["type"] in SENSITIVE_TYPES:
            continue
        s = _get(r["memory_session_id"])
        s.project = s.project or r["project"]
        s.observations.append(dict(r))

    sum_cols = _columns(conn, "session_summaries")
    where, args = _project_clause(sum_cols, projects)
    want = ["id", "memory_session_id", "project", "prompt_number", "created_at_epoch",
            "files_edited"] + [f for f, _ in SUMMARY_FIELDS]
    sel = ", ".join(c if c in sum_cols else f"NULL AS {c}" for c in want)
    for r in conn.execute(f"SELECT {sel} FROM session_summaries WHERE {where} "
                          f"ORDER BY created_at_epoch, id", args):
        s = _get(r["memory_session_id"])
        s.project = s.project or r["project"]
        s.summaries.append(dict(r))

    # Session rows: those named by the notes above, plus the project's own rows (a
    # session with prompts but no notes yet).
    ses_cols = _columns(conn, "sdk_sessions")
    want = ["memory_session_id", "content_session_id", "project", "platform_source", "cwd",
            "custom_title", "started_at_epoch", "completed_at_epoch"]
    sel = ", ".join(c if c in ses_cols else f"NULL AS {c}" for c in want)
    rows = []
    ids = list(sessions)
    for i in range(0, len(ids), _IN_BATCH):
        batch = ids[i:i + _IN_BATCH]
        rows += conn.execute(f"SELECT {sel} FROM sdk_sessions WHERE memory_session_id IN "
                             f"({','.join('?' * len(batch))})", batch).fetchall()
    where, args = _project_clause(ses_cols - {"merged_into_project"}, projects)
    rows += conn.execute(f"SELECT {sel} FROM sdk_sessions WHERE {where}", args).fetchall()
    for r in rows:
        key = r["memory_session_id"] or r["content_session_id"]
        if not key:
            continue
        s = _get(key)
        s.memory_session_id = r["memory_session_id"]
        s.content_session_id = r["content_session_id"]
        s.project = r["project"] or s.project
        s.platform_source = r["platform_source"] or ""
        s.cwd = r["cwd"] or ""
        s.custom_title = (r["custom_title"] or "").strip()
        s.started_ms = r["started_at_epoch"]
        s.completed_ms = r["completed_at_epoch"]

    by_content = {s.content_session_id: s for s in sessions.values() if s.content_session_id}
    cids = list(by_content)
    for i in range(0, len(cids), _IN_BATCH):
        batch = cids[i:i + _IN_BATCH]
        for r in conn.execute(
                f"SELECT content_session_id, prompt_number, prompt_text FROM user_prompts "
                f"WHERE content_session_id IN ({','.join('?' * len(batch))}) "
                f"ORDER BY prompt_number, id", batch):
            text = (r["prompt_text"] or "").strip()
            if text:
                by_content[r["content_session_id"]].prompts.append((r["prompt_number"], text))

    out = [s for s in sessions.values() if s.observations or s.summaries or s.prompts]
    return sorted(out, key=lambda s: (min(s.times_ms() or [0]), s.key))


# ---------------------------------------------------------------------------
# Building records
# ---------------------------------------------------------------------------

def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(
        timespec="seconds").replace("+00:00", "Z")


def _place(cms: CmSession, repo_root: Path, worktrees: list[Path]) -> tuple[str, str, str]:
    """``(repo, worktree, worktree_path)`` for the session, from its cwd when claude-mem
    kept one, else from its project name (``<name>/<worktree>``)."""
    loc = locate(cms.cwd, repo_root, worktrees) if cms.cwd else None
    if loc is not None:
        return loc.repo, loc.worktree, loc.worktree_path
    repo = Path(repo_root).name
    _, sep, wt = (cms.project or "").partition("/")
    return repo, (wt if sep and wt else repo), ""


def _title(cms: CmSession) -> str:
    if cms.custom_title:
        return cms.custom_title
    for s in cms.summaries:
        if (s.get("request") or "").strip():
            return (s["request"] or "").strip().splitlines()[0][:120]
    for o in cms.observations:
        if (o.get("title") or "").strip():
            return o["title"].strip()[:120]
    return ""


def render_import(rec: SessionRecord, cms: CmSession, ilimits: ImportLimits,
                  with_narratives: bool = False) -> str:
    """The imported record as Markdown: the text that is chunked and embedded."""
    def _local(ts: int) -> str:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")

    title = rec.title or (rec.prompts[0].splitlines()[0][:100] if rec.prompts
                          else f"claude-mem session {cms.key}")
    lines = [f"# {title}", ""]
    meta = [f"{_local(rec.start_ts)} to {_local(rec.end_ts)}", f"repo {rec.repo}",
            f"worktree {rec.worktree}"]
    lines.append(" · ".join(meta))
    refs = []
    if rec.issues:
        refs.append("Issues: " + ", ".join(f"#{n}" for n in rec.issues))
    if rec.prs:
        refs.append("PRs: " + ", ".join(f"#{n}" for n in rec.prs))
    if refs:
        lines.append(" · ".join(refs))
    lines += ["", "Imported from claude-mem: notes a model wrote about this session, "
                  "not checked against a transcript (unverified)."]

    summaries = _cap_list_ends(cms.summaries, ilimits.max_summaries)
    if summaries:
        lines += ["", "## Summaries"]
        for s in summaries:
            when = _local(s["created_at_epoch"] // 1000) if s.get("created_at_epoch") else ""
            lines += ["", f"### {when}".rstrip()]
            for key, label in SUMMARY_FIELDS:
                v = (s.get(key) or "").strip()
                if v:
                    lines.append(f"{label}: {_cap_text(v, ilimits.max_field_chars)}")
    obs = _cap_list_ends(cms.observations, ilimits.max_observations)
    if obs:
        lines += ["", "## Observations", ""]
        for o in obs:
            head = (o.get("title") or "").strip()
            sub = (o.get("subtitle") or "").strip()
            line = f"- [{o.get('type') or 'note'}] {head}" + (f" — {sub}" if sub else "")
            lines.append(line)
            if with_narratives and (o.get("narrative") or "").strip():
                lines.append("  " + _cap_text(" ".join(o["narrative"].split()),
                                              ilimits.max_narrative_chars))
        if len(cms.observations) > len(obs):
            lines.append(f"({len(cms.observations) - len(obs)} more observations in the "
                         f"middle of the session are not shown)")
    if rec.prompts:
        lines += ["", "## Prompts", ""]
        lines += [f"{i}. {p}" for i, p in enumerate(rec.prompts, 1)]
        if rec.prompts_total > len(rec.prompts):
            lines.append(f"({rec.prompts_total - len(rec.prompts)} more prompts in the "
                         f"middle of the session are not shown)")
    if rec.files_edited:
        lines += ["", "## Files edited", ""] + [f"- {f}" for f in rec.files_edited]
    return "\n".join(lines) + "\n"


def build_import(cms: CmSession, *, repo_root: Path, worktrees: list[Path] | None = None,
                 limits: RecordLimits | None = None, ilimits: ImportLimits | None = None,
                 with_narratives: bool = False,
                 db_path: str = "") -> tuple[SessionRecord, dict, str] | None:
    """``(record, extra payload, rendered text)`` for one claude-mem session, or
    ``None`` when it has no timestamp to place it by."""
    limits = limits or RecordLimits()
    ilimits = ilimits or ImportLimits()
    times = cms.times_ms()
    if not times:
        return None
    start_ms, end_ms = min(times), max(times)
    repo, worktree, wt_path = _place(cms, Path(repo_root), worktrees or [])

    prompts = [p for _, p in cms.prompts]
    files: list[str] = []
    loc = locate(cms.cwd, Path(repo_root), worktrees or []) if cms.cwd else None
    for src in ([o.get("files_modified") for o in cms.observations]
                + [s.get("files_edited") for s in cms.summaries]):
        for f in _json_list(src):
            rel = _rel(f, loc) if loc else f
            if rel not in files:
                files.append(rel)
    # a bare "#123" is a ref only in the user's own prompts (#151); model-written
    # text counts explicit forms ("issue #12", "PR #57") only
    ref_texts: list[str] = []
    for s in cms.summaries:
        ref_texts += [s.get(k) or "" for k, _ in SUMMARY_FIELDS]
    ref_texts += [f"{o.get('title') or ''} {o.get('subtitle') or ''}" for o in cms.observations]
    prs, issues = _refs(ref_texts, prompts)
    last = next((s for s in reversed(cms.summaries)
                 if (s.get("completed") or s.get("request") or "").strip()), None)
    summary = None
    if last is not None:
        summary = _cap_text((last.get("completed") or last.get("request") or "").strip(),
                            ilimits.max_field_chars)

    rec = SessionRecord(
        session_id=f"{SOURCE}:{cms.key}",
        transcript_path="",
        repo=repo,
        repo_root=str(repo_root),
        worktree=worktree,
        worktree_path=wt_path,
        cwd=cms.cwd,
        branch="",
        entrypoint=cms.platform_source,
        started_at=_iso(start_ms),
        ended_at=_iso(end_ms),
        start_ts=start_ms // 1000,
        end_ts=end_ms // 1000,
        date=local_date(start_ms // 1000),
        title=_title(cms),
        prompts=[_cap_text(p, limits.max_prompt_chars)
                 for p in _cap_list_ends(prompts, limits.max_prompts)],
        prompts_total=len(prompts),
        files_edited=files[:limits.max_files],
        issues=issues[:limits.max_refs],
        prs=prs[:limits.max_refs],
        summary=summary,
    )
    text = render_import(rec, cms, ilimits, with_narratives)
    numbers = [n for n in ([o.get("prompt_number") for o in cms.observations]
                           + [s.get("prompt_number") for s in cms.summaries]
                           + [n for n, _ in cms.prompts]) if isinstance(n, int)]
    extra = {
        "source": SOURCE,
        "verified": False,
        "claude_session_id": cms.content_session_id or "",
        "claude_mem_session_id": cms.memory_session_id or "",
        "claude_mem_project": cms.project,
        "prompt_range": [min(numbers), max(numbers)] if numbers else [],
        "counts": {"observations": len(cms.observations), "summaries": len(cms.summaries),
                   "prompts": len(cms.prompts)},
        "source_citation": (f"claude-mem {db_path or DEFAULT_DB} sdk_sessions."
                     f"memory_session_id={cms.memory_session_id or ''} "
                     f"content_session_id={cms.content_session_id or ''} "
                     f"{rec.started_at}..{rec.ended_at}; no transcript"),
        "import_version": IMPORT_VERSION,
        # the version is hashed in, so a format change rewrites earlier imports
        "import_sha": hashlib.sha256(f"{IMPORT_VERSION}\n{text}".encode()).hexdigest(),
    }
    return rec, extra, text


def import_chunks(rec: SessionRecord, extra: dict, text: str, cfg: dict) -> list[dict]:
    """Chunk dicts for ``upsert_chunks``, payload-compatible with ``record_chunks``."""
    chunking = (cfg.get("embed") or {}).get("chunking") or {}
    chunks = chunk_text([{"page": 1, "text": text, "headings": []}],
                        max_tokens=int(chunking.get("max_tokens", 800)),
                        overlap_fraction=float(chunking.get("overlap_fraction", 0.15)))
    if chunking.get("contextual_header", True):
        apply_contextual_headers(chunks, record_heading(rec) + " (claude-mem import)",
                                 include_section=False)
    base = {
        "slug": rec.session_id,
        "file_path": f"session:{rec.session_id}",
        "doc_type": DOC_TYPE,
        "doc_generation": GENERATION,
        "session_id": rec.session_id,
        "date": rec.date,
        "start_ts": rec.start_ts,
        "end_ts": rec.end_ts,
        "started_at": rec.started_at,
        "ended_at": rec.ended_at,
        "repo": rec.repo,
        "worktree": rec.worktree,
        "branch": rec.branch,
        "title": rec.title,
        "issues": rec.issues,
        "prs": rec.prs,
        "transcript_path": rec.transcript_path,
        "record_version": rec.record_version,
        "source": extra["source"],
        "verified": extra["verified"],
        "claude_session_id": extra["claude_session_id"],
        "claude_mem_session_id": extra["claude_mem_session_id"],
        "source_citation": extra["source_citation"],
    }
    out = []
    for c in chunks:
        c.pop("page", None)
        c.pop("section_heading", None)
        c.update(base)
        if c["chunk_index"] == 0:
            c["record"] = {**rec.to_dict(), **{k: v for k, v in extra.items()
                                               if k != "import_sha"}}
            c["import_sha"] = extra["import_sha"]
        out.append(c)
    return [c for c in out if (c.get("text") or "").strip()]


# ---------------------------------------------------------------------------
# What is already there
# ---------------------------------------------------------------------------

def transcript_ids(transcripts_dir: str | Path) -> set[str]:
    """Stems of every top-level transcript under ``transcripts_dir`` (any project)."""
    root = Path(os.path.expanduser(str(transcripts_dir)))
    out: set[str] = set()
    if not root.is_dir():
        return out
    for entry in os.scandir(root):
        if entry.is_file() and entry.name.endswith(".jsonl"):
            out.add(entry.name[:-6])
        elif entry.is_dir():
            try:
                out.update(e.name[:-6] for e in os.scandir(entry.path)
                           if e.name.endswith(".jsonl") and e.is_file())
            except OSError:
                continue
    return out


def existing_heads(client: QdrantClient, coll: str) -> tuple[set[str], dict[str, str]]:
    """``(session ids indexed from transcripts, {import session id: import_sha})``."""
    transcripts: set[str] = set()
    imports: dict[str, str] = {}
    if not client.collection_exists(coll):
        return transcripts, imports
    flt = Filter(must=[FieldCondition(key="chunk_index", match=MatchValue(value=0))])
    offset = None
    while True:
        points, offset = client.scroll(coll, scroll_filter=flt, limit=512, offset=offset,
                                       with_payload=["session_id", "source", "import_sha"],
                                       with_vectors=False)
        for p in points:
            pl = p.payload or {}
            sid = pl.get("session_id")
            if not sid:
                continue
            if pl.get("source") == SOURCE:
                imports[sid] = pl.get("import_sha") or ""
            else:
                transcripts.add(sid)
        if offset is None:
            break
    return transcripts, imports


def purge(cfg: dict, client: QdrantClient) -> int:
    """Delete every imported point. Returns how many there were."""
    coll = sessions_collection(cfg)
    if not client.collection_exists(coll):
        return 0
    flt = Filter(must=[FieldCondition(key="source", match=MatchValue(value=SOURCE))])
    n = client.count(coll, count_filter=flt, exact=True).count
    if n:
        client.delete(coll, points_selector=FilterSelector(filter=flt))
    return n


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

def run_import(cfg: dict, repo_root: Path, *, db_path: str | Path | None = None,
               transcripts_dir: str | Path | None = None,
               projects: list[str] | None = None, dry_run: bool = False,
               include_sensitive: bool = False, with_narratives: bool = False,
               include_other_checkouts: bool = False,
               client: QdrantClient | None = None, verbose: bool = True) -> dict:
    """Import this project's claude-mem history. Returns a summary of counts.

    In a dry run Qdrant is only read (to tell which sessions are already indexed
    from a transcript or already imported); when it is unreachable those counts are
    ``None`` and the run still reports what is in the store.

    Sessions are selected by project *name*, which another checkout can share. A
    session whose recorded cwd lies outside this repo and its worktrees is therefore
    skipped (``skipped_other_checkout``) unless ``include_other_checkouts`` is set,
    e.g. for a repo that has moved on disk. A session with no cwd is placed by name.
    """
    summary: dict = {
        "db": str(Path(os.path.expanduser(str(db_path or DEFAULT_DB)))),
        "projects": [], "dry_run": dry_run, "disabled": False,
        "sessions": 0, "imported": 0, "would_import": 0, "unchanged": 0,
        "skipped_transcript_indexed": 0, "skipped_transcript_on_disk": 0,
        "no_timestamp": 0, "skipped_other_checkout": 0,
        "with_claude_session_id": 0, "chunks": 0,
        "qdrant": "ok", "by_month": {},
    }
    if not (cfg.get("modules") or {}).get("session_memory", True):
        summary["disabled"] = True
        if verbose:
            print("Session memory is off (modules.session_memory: false).")
        return summary

    repo_root = main_checkout(Path(repo_root))
    projects = projects or [cfg.get("project_name") or repo_root.name]
    summary["projects"] = projects
    scfg = cfg.get("sessions") or {}
    tdir = transcripts_dir or scfg.get("transcripts_dir") or "~/.claude/projects"
    on_disk = transcript_ids(tdir)
    worktrees = git_worktrees(repo_root)
    limits = RecordLimits.from_config(cfg)

    conn = open_store(summary["db"])
    try:
        sessions = load_sessions(conn, projects, include_sensitive=include_sensitive)
    finally:
        conn.close()
    summary["sessions"] = len(sessions)

    coll = sessions_collection(cfg)
    indexed: set[str] | None
    imported: dict[str, str] | None
    try:
        if client is None:
            client = make_client(url=cfg["qdrant_url"], timeout=UPSERT_CLIENT_TIMEOUT_S)
        indexed, imported = existing_heads(client, coll)
    except Exception as e:
        if not dry_run:
            raise SessionIndexError(f"cannot read {coll}: {e}") from e
        summary["qdrant"] = f"unreachable: {e}"
        indexed = imported = None
        summary["skipped_transcript_indexed"] = None
        summary["unchanged"] = None

    if not dry_run:
        ensure_sessions_collection(client, coll, allow_dense_only=dense_only_allowed(cfg))

    for cms in sessions:
        if (cms.cwd and not include_other_checkouts
                and locate(cms.cwd, repo_root, worktrees) is None):
            summary["skipped_other_checkout"] += 1
            continue
        cid = cms.content_session_id
        if cid:
            summary["with_claude_session_id"] += 1
        times = cms.times_ms()
        month = datetime.fromtimestamp(min(times) / 1000).strftime("%Y-%m") if times else "?"
        m = summary["by_month"].setdefault(month, {
            "sessions": 0, "import": 0, "unchanged": 0, "transcript_indexed": 0,
            "transcript_on_disk": 0})
        m["sessions"] += 1

        if cid and indexed is not None and cid in indexed:
            summary["skipped_transcript_indexed"] += 1
            m["transcript_indexed"] += 1
            continue
        if cid and cid in on_disk:
            summary["skipped_transcript_on_disk"] += 1
            m["transcript_on_disk"] += 1
            continue

        built = build_import(cms, repo_root=repo_root, worktrees=worktrees, limits=limits,
                             with_narratives=with_narratives, db_path=summary["db"])
        if built is None:
            summary["no_timestamp"] += 1
            continue
        rec, extra, text = built
        if imported is not None and imported.get(rec.session_id) == extra["import_sha"]:
            summary["unchanged"] += 1
            m["unchanged"] += 1
            continue
        m["import"] += 1
        if dry_run:
            summary["would_import"] += 1
            continue

        chunks = import_chunks(rec, extra, text, cfg)
        written = upsert_chunks(chunks, cfg, client=client, collection=coll)
        if written < len(chunks):
            raise SessionIndexError(f"only {written} of {len(chunks)} chunk(s) of "
                                    f"{rec.session_id} were written to {coll}")
        keep = [_point_id_versioned(c["file_path"], c["chunk_index"], GENERATION)
                for c in chunks]
        client.delete(coll, points_selector=FilterSelector(filter=Filter(
            must=[FieldCondition(key="session_id", match=MatchValue(value=rec.session_id))],
            must_not=[HasIdCondition(has_id=keep)],
        )))
        summary["imported"] += 1
        summary["chunks"] += written
        if verbose:
            print(f"imported {rec.date} {rec.worktree:<20} {rec.session_id} "
                  f"({written} chunks)", flush=True)

    summary["by_month"] = dict(sorted(summary["by_month"].items()))
    if verbose:
        _print_summary(summary)
    return summary


def _print_summary(s: dict) -> None:
    verb = "Would import" if s["dry_run"] else "Imported"
    n = s["would_import"] if s["dry_run"] else s["imported"]
    print(f"claude-mem store {s['db']}, projects {', '.join(s['projects'])}: "
          f"{s['sessions']} session(s), {s['with_claude_session_id']} with a Claude Code "
          f"session id.")
    if s["qdrant"] != "ok":
        print(f"Qdrant {s['qdrant']}; already-indexed and unchanged counts unknown.",
              file=sys.stderr)
    print(f"{'month':<8} {'sessions':>8} {'import':>7} {'unchanged':>9} "
          f"{'transcript indexed':>18} {'transcript on disk':>18}")
    for month, m in s["by_month"].items():
        print(f"{month:<8} {m['sessions']:>8} {m['import']:>7} {m['unchanged']:>9} "
              f"{m['transcript_indexed']:>18} {m['transcript_on_disk']:>18}")
    chunks = "" if s["dry_run"] else f", {s['chunks']} chunk(s)"
    print(f"{verb} {n} session(s){chunks}; unchanged {s['unchanged']}; skipped: transcript already indexed "
          f"{s['skipped_transcript_indexed']}, transcript on disk (index it with "
          f"`carta sessions index --backfill`) {s['skipped_transcript_on_disk']}, "
          f"recorded in another checkout (--include-other-checkouts) "
          f"{s['skipped_other_checkout']}.")


def run_cli(args) -> None:
    """``carta sessions import-claude-mem``."""
    import json as _json

    from carta.config import find_config, load_config
    from carta.embed.lock import EmbedLockHeld, embed_lock
    from carta.sessions.index import state_path

    cfg_path = find_config()
    cfg = load_config(cfg_path)
    repo_root = cfg_path.parent.parent
    if args.purge:
        if args.dry_run:
            print("Error: --purge and --dry-run together; nothing to do.", file=sys.stderr)
            sys.exit(2)
        client = make_client(url=cfg["qdrant_url"], timeout=UPSERT_CLIENT_TIMEOUT_S)
        n = purge(cfg, client)
        if args.json:
            print(_json.dumps({"purged": n}))
        else:
            print(f"Deleted {n} imported point(s) from {sessions_collection(cfg)}.")
        return
    try:
        if args.dry_run:
            summary = _run_from_args(args, cfg, repo_root)
        else:
            with embed_lock(state_path(cfg).parent / "index.lock"):
                summary = _run_from_args(args, cfg, repo_root)
    except EmbedLockHeld as e:
        print(f"Error: a `carta sessions` write is running (PID {e.pid}).", file=sys.stderr)
        sys.exit(1)
    except (ClaudeMemError, SessionIndexError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    if args.json:
        print(_json.dumps(summary, indent=2))


def _run_from_args(args, cfg: dict, repo_root: Path) -> dict:
    return run_import(cfg, repo_root, db_path=args.db, transcripts_dir=args.transcripts_dir,
                      projects=args.project, dry_run=args.dry_run,
                      include_sensitive=args.include_sensitive,
                      with_narratives=args.with_narratives,
                      include_other_checkouts=getattr(args, "include_other_checkouts", False),
                      verbose=not args.json)
