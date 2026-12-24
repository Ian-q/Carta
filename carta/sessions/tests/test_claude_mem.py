"""`carta sessions import-claude-mem`: read-only, project-scoped, deduped, idempotent.

The claude-mem store is a small SQLite file built here with the columns the importer
reads; every row is invented. Qdrant is in-memory and the embedder is faked.
"""
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
import yaml
from qdrant_client import QdrantClient
from qdrant_client.models import FieldCondition, Filter, MatchValue

from carta.sessions import brief as br
from carta.sessions import claude_mem as cm
from carta.sessions import index as sidx
from carta.sessions.project import transcript_slug
from carta.sessions.recall import format_results, recall
from carta.sessions.tests.corpus import bow_embedding, make_cfg, utc_tz
from carta.sessions.tests.synth import standard_session

SCHEMA = """
CREATE TABLE sdk_sessions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, content_session_id TEXT NOT NULL,
  memory_session_id TEXT UNIQUE, project TEXT NOT NULL,
  platform_source TEXT NOT NULL DEFAULT 'claude', user_prompt TEXT,
  started_at TEXT NOT NULL, started_at_epoch INTEGER NOT NULL, completed_at TEXT,
  completed_at_epoch INTEGER, status TEXT NOT NULL DEFAULT 'active',
  custom_title TEXT, cwd TEXT);
CREATE TABLE observations (
  id INTEGER PRIMARY KEY AUTOINCREMENT, memory_session_id TEXT NOT NULL,
  project TEXT NOT NULL, text TEXT, type TEXT NOT NULL, title TEXT, subtitle TEXT,
  facts TEXT, narrative TEXT, concepts TEXT, files_read TEXT, files_modified TEXT,
  prompt_number INTEGER, created_at TEXT NOT NULL, created_at_epoch INTEGER NOT NULL,
  merged_into_project TEXT);
CREATE TABLE session_summaries (
  id INTEGER PRIMARY KEY AUTOINCREMENT, memory_session_id TEXT NOT NULL,
  project TEXT NOT NULL, request TEXT, investigated TEXT, learned TEXT, completed TEXT,
  next_steps TEXT, files_read TEXT, files_edited TEXT, notes TEXT, prompt_number INTEGER,
  created_at TEXT NOT NULL, created_at_epoch INTEGER NOT NULL, merged_into_project TEXT);
CREATE TABLE user_prompts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, session_db_id INTEGER,
  content_session_id TEXT NOT NULL, prompt_number INTEGER NOT NULL,
  prompt_text TEXT NOT NULL, created_at TEXT NOT NULL, created_at_epoch INTEGER NOT NULL);
"""


def ms(y, m, d, h=12):
    return int(datetime(y, m, d, h, tzinfo=timezone.utc).timestamp() * 1000)


def _session(db, mem, content, project, t, cwd=None, title=None):
    db.execute("INSERT INTO sdk_sessions (content_session_id, memory_session_id, project, "
               "started_at, started_at_epoch, completed_at_epoch, cwd, custom_title) "
               "VALUES (?,?,?,?,?,?,?,?)",
               (content, mem, project, "x", t, t + 3_600_000, cwd, title))


def _obs(db, mem, project, t, title, subtitle="", type_="feature", merged=None,
         files=None, narrative=""):
    db.execute("INSERT INTO observations (memory_session_id, project, type, title, subtitle, "
               "narrative, files_modified, prompt_number, created_at, created_at_epoch, "
               "merged_into_project) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               (mem, project, type_, title, subtitle, narrative,
                json.dumps(files or []), 1, "x", t, merged))


def _summary(db, mem, project, t, request, completed="", learned=""):
    db.execute("INSERT INTO session_summaries (memory_session_id, project, request, "
               "completed, learned, files_edited, prompt_number, created_at, "
               "created_at_epoch) VALUES (?,?,?,?,?,?,?,?,?)",
               (mem, project, request, completed, learned, "[]", 2, "x", t))


def _prompt(db, content, n, text, t):
    db.execute("INSERT INTO user_prompts (content_session_id, prompt_number, prompt_text, "
               "created_at, created_at_epoch) VALUES (?,?,?,?,?)", (content, n, text, "x", t))


def build_store(path, root):
    """Six invented claude-mem sessions; four belong to the `widgets` project."""
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    # 1. June, main checkout: prompts, a summary, an observation. Transcript long gone.
    t = ms(2026, 6, 3)
    _session(db, "mem-june", "cc-june", "widgets", t, cwd=str(root))
    _prompt(db, "cc-june", 1, "Why does the gearbox telemetry drop frames at night?", t)
    _obs(db, "mem-june", "widgets", t + 1000, "Telemetry frame drops traced to log rotation",
         "rotation blocked the writer", type_="bugfix",
         files=[f"{root}/src/telemetry.py"], narrative="The nightly rotation held a lock.")
    _obs(db, "mem-june", "widgets", t + 2000, "Private detail", type_="sensitive")
    _summary(db, "mem-june", "widgets", t + 3000, "Fix nightly telemetry frame drops",
             completed="Moved log rotation off the writer thread; see issue #12")
    # 2. July, a worktree project (claude-mem names it widgets/<worktree>), no cwd kept.
    t = ms(2026, 7, 14)
    _session(db, "mem-july", "cc-july", "widgets/exporter", t)
    _obs(db, "mem-july", "widgets/exporter", t + 1000, "CSV exporter retries with backoff",
         merged="widgets")
    # 3. July, orphan observations: the session row is gone, the notes remain.
    _obs(db, "mem-orphan", "widgets", ms(2026, 7, 20), "Pump duty cycle calibrated")
    # 4. November: its transcript is still on disk, so it is skipped.
    t = ms(2026, 11, 2)
    _session(db, "mem-nov", "cc-nov", "widgets", t, cwd=str(root))
    _obs(db, "mem-nov", "widgets", t + 1000, "Recent work with a transcript")
    # 5./6. Other projects, one with a name that a LIKE pattern would match.
    t = ms(2026, 7, 1)
    _session(db, "mem-other", "cc-other", "gadgets", t)
    _obs(db, "mem-other", "gadgets", t + 1000, "Nothing to do with widgets")
    _session(db, "mem-like", "cc-like", "widgetsXextra", t)
    _obs(db, "mem-like", "widgetsXextra", t + 1000, "Prefix lookalike")
    db.commit()
    db.close()
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    with utc_tz(monkeypatch):
        root = tmp_path / "widgets"
        root.mkdir()
        cfg = make_cfg(root, tmp_path)
        db = build_store(tmp_path / "claude-mem.db", root)
        tdir = tmp_path / "projects"
        (tdir / "-somewhere").mkdir(parents=True)
        (tdir / "-somewhere" / "cc-nov.jsonl").write_text("{}\n")
        client = QdrantClient(":memory:")
        with patch("carta.embed.embed.get_embedding", side_effect=bow_embedding):
            yield {"root": root, "cfg": cfg, "db": db, "tdir": tdir, "client": client,
                   "tmp": tmp_path}


def _run(env, **kw):
    return cm.run_import(env["cfg"], env["root"], db_path=env["db"],
                         client=env["client"], verbose=False, **kw)


def _points(env, flt=None):
    pts, _ = env["client"].scroll(sidx.sessions_collection(env["cfg"]), scroll_filter=flt,
                                  limit=1000, with_payload=True)
    return pts


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_load_sessions_scopes_to_project_and_its_worktrees(env):
    conn = cm.open_store(env["db"])
    try:
        got = {s.key: s for s in cm.load_sessions(conn, ["widgets"])}
    finally:
        conn.close()
    assert set(got) == {"mem-june", "mem-july", "mem-orphan", "mem-nov"}
    assert got["mem-june"].content_session_id == "cc-june"
    assert got["mem-june"].prompts == [
        (1, "Why does the gearbox telemetry drop frames at night?")]
    assert [o["type"] for o in got["mem-june"].observations] == ["bugfix"]   # no sensitive
    assert got["mem-orphan"].content_session_id is None


def test_include_sensitive(env):
    conn = cm.open_store(env["db"])
    try:
        got = {s.key: s for s in cm.load_sessions(conn, ["widgets"], include_sensitive=True)}
    finally:
        conn.close()
    assert len(got["mem-june"].observations) == 2


def test_dry_run_counts_by_month_and_writes_nothing(env):
    before = _sha(env["db"])
    s = _run(env, dry_run=True, transcripts_dir=env["tdir"])
    assert s["sessions"] == 4
    assert s["would_import"] == 3
    assert s["skipped_transcript_on_disk"] == 1
    assert s["skipped_transcript_indexed"] == 0
    assert s["by_month"]["2026-06"]["import"] == 1
    assert s["by_month"]["2026-07"] == {"sessions": 2, "import": 2, "unchanged": 0,
                                        "transcript_indexed": 0, "transcript_on_disk": 0}
    assert s["by_month"]["2026-11"]["transcript_on_disk"] == 1
    assert not env["client"].collection_exists(sidx.sessions_collection(env["cfg"]))
    assert _sha(env["db"]) == before


def test_dry_run_survives_unreachable_qdrant(env):
    class Down:
        def collection_exists(self, name):
            raise ConnectionError("refused")
    s = cm.run_import(env["cfg"], env["root"], db_path=env["db"], client=Down(),
                      transcripts_dir=env["tdir"], dry_run=True, verbose=False)
    assert s["qdrant"].startswith("unreachable")
    assert s["skipped_transcript_indexed"] is None
    assert s["would_import"] == 3


def test_import_marks_records_unverified_with_citation(env):
    s = _run(env, transcripts_dir=env["tdir"])
    assert s["imported"] == 3
    heads = {p.payload["session_id"]: p.payload for p in _points(env)
             if p.payload["chunk_index"] == 0}
    assert set(heads) == {"claude-mem:mem-june", "claude-mem:mem-july",
                          "claude-mem:mem-orphan"}
    june = heads["claude-mem:mem-june"]
    assert june["source"] == "claude-mem" and june["verified"] is False
    assert june["claude_session_id"] == "cc-june"
    assert june["transcript_path"] == ""
    assert "cc-june" in june["source_citation"] and "no transcript" in june["source_citation"]
    assert "citation" not in june   # the hit's #151 citation dict is a different thing
    assert june["date"] == "2026-06-03" and june["worktree"] == "widgets"
    assert june["issues"] == [12]
    rec = june["record"]
    assert rec["prompts"] == ["Why does the gearbox telemetry drop frames at night?"]
    assert rec["files_edited"] == ["src/telemetry.py"]
    assert "Moved log rotation" in rec["summary"]
    assert "Private detail" not in june["text"]
    assert "unverified" in june["text"]
    # worktree taken from claude-mem's "<project>/<worktree>" name
    assert heads["claude-mem:mem-july"]["worktree"] == "exporter"
    # every chunk carries the marker, not only chunk 0
    assert all(p.payload["source"] == "claude-mem" for p in _points(env))


def test_second_run_changes_nothing(env):
    _run(env, transcripts_dir=env["tdir"])
    first = {p.id: p.payload for p in _points(env)}
    with patch("carta.embed.embed.get_embedding",
               side_effect=AssertionError("no embedding on an unchanged import")):
        s = _run(env, transcripts_dir=env["tdir"])
    assert s["imported"] == 0 and s["unchanged"] == 3
    assert {p.id: p.payload for p in _points(env)} == first


def test_changed_session_is_rewritten_in_place(env):
    _run(env, transcripts_dir=env["tdir"])
    n = len(_points(env))
    db = sqlite3.connect(env["db"])
    _obs(db, "mem-orphan", "widgets", ms(2026, 7, 21), "Pump duty cycle verified on bench")
    db.commit()
    db.close()
    s = _run(env, transcripts_dir=env["tdir"])
    assert s["imported"] == 1 and s["unchanged"] == 2
    assert len(_points(env)) == n
    head = [p for p in _points(env) if p.payload["session_id"] == "claude-mem:mem-orphan"
            and p.payload["chunk_index"] == 0][0]
    assert "verified on bench" in head.payload["text"]


def test_session_already_indexed_from_transcript_is_skipped(env):
    tr = standard_session(str(env["root"]), session_id="cc-june")
    tr.write(env["tdir"] / transcript_slug(str(env["root"])) / "cc-june.jsonl")
    sidx.run_index(env["cfg"], env["root"], client=env["client"], backfill=True,
                   verbose=False)
    # the transcript is pruned afterwards: the indexed record still wins
    (env["tdir"] / transcript_slug(str(env["root"])) / "cc-june.jsonl").unlink()
    s = _run(env, transcripts_dir=env["tdir"])
    assert s["skipped_transcript_indexed"] == 1
    assert s["by_month"]["2026-06"]["transcript_indexed"] == 1
    ids = {p.payload["session_id"] for p in _points(env)}
    assert "claude-mem:mem-june" not in ids and "cc-june" in ids


def test_purge_removes_imports_only(env):
    sidx.run_index(env["cfg"], env["root"], client=env["client"], backfill=True,
                   verbose=False, session_file=standard_session(str(env["root"])).write(
                       env["tmp"] / "sess-alpha.jsonl"))
    _run(env, transcripts_dir=env["tdir"])
    n = cm.purge(env["cfg"], env["client"])
    assert n >= 3
    left = {p.payload["session_id"] for p in _points(env)}
    assert left == {"sess-alpha"}


def test_brief_skips_imports_and_recall_marks_them(env):
    _run(env, transcripts_dir=env["tdir"])
    lines = br.build_brief(env["cfg"], env["root"], repo_root=env["root"],
                           client=env["client"])
    assert lines == []
    hits = recall("telemetry frame drops log rotation", env["cfg"], client=env["client"])
    assert hits[0]["session_id"] == "claude-mem:mem-june"
    assert hits[0]["verified"] is False and hits[0]["source"] == "claude-mem"
    # the store citation has its own key; #151's citation dict is left as it is
    assert "cc-june" in hits[0]["source_citation"]
    assert "no transcript" in hits[0]["source_citation"]
    assert isinstance(hits[0]["citation"], dict)
    assert hits[0]["citation"]["session_id"] == "claude-mem:mem-june"
    text = format_results(hits)   # must not raise on an import hit
    block = text.split("\n[2]")[0]   # the first hit
    unverified = [ln for ln in block.splitlines() if "UNVERIFIED (claude-mem" in ln]
    # printed whole: the session ids survive a long store path
    assert len(unverified) == 1 and "content_session_id=cc-june" in unverified[0]
    # #151's "cite:" line (and its "re-index to add it" hint) is wrong for an import
    assert "cite:" not in block and "re-index" not in block
    assert "[t?]" not in block


def test_bare_issue_numbers_in_prompts_are_refs(env):
    db = sqlite3.connect(env["db"])
    _prompt(db, "cc-june", 2, "also look at #77 while you are there", ms(2026, 6, 3) + 500)
    db.commit()
    db.close()
    _run(env, transcripts_dir=env["tdir"])
    june = [p.payload for p in _points(env)
            if p.payload["session_id"] == "claude-mem:mem-june"
            and p.payload["chunk_index"] == 0][0]
    assert 77 in june["issues"] and 12 in june["issues"]


def test_bare_issue_numbers_in_model_text_are_not_refs(env):
    db = sqlite3.connect(env["db"])
    _obs(db, "mem-orphan", "widgets", ms(2026, 7, 21), "Pump step #3 of the procedure")
    db.commit()
    db.close()
    _run(env, transcripts_dir=env["tdir"])
    orphan = [p.payload for p in _points(env)
              if p.payload["session_id"] == "claude-mem:mem-orphan"
              and p.payload["chunk_index"] == 0][0]
    assert 3 not in orphan["issues"]


def test_import_from_a_linked_worktree_names_repo_and_worktree_right(env):
    import subprocess
    root = env["root"]
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(git + ["-C", str(root), "init", "-q"], check=True, timeout=120)
    subprocess.run(git + ["-C", str(root), "commit", "-q", "--allow-empty", "-m", "i"],
                   check=True, timeout=120)
    wt = env["tmp"] / "widgets-exporter"
    subprocess.run(git + ["-C", str(root), "worktree", "add", "-q", str(wt)], check=True, timeout=120)
    cm.run_import(env["cfg"], wt, db_path=env["db"], client=env["client"],
                  transcripts_dir=env["tdir"], verbose=False)
    heads = {p.payload["session_id"]: p.payload for p in _points(env)
             if p.payload["chunk_index"] == 0}
    june = heads["claude-mem:mem-june"]   # ran in the main checkout
    assert june["repo"] == "widgets" and june["worktree"] == "widgets"
    assert heads["claude-mem:mem-july"]["repo"] == "widgets"


def test_transcript_records_stay_verified_in_recall(env):
    sidx.run_index(env["cfg"], env["root"], client=env["client"], backfill=True,
                   verbose=False, session_file=standard_session(str(env["root"])).write(
                       env["tmp"] / "sess-alpha.jsonl"))
    hits = recall("widget counter thread-safe", env["cfg"], client=env["client"])
    assert hits[0]["verified"] is True and hits[0]["source"] == "transcript"
    assert "UNVERIFIED" not in format_results(hits)


def test_embeds_go_to_the_ingest_host(env):
    env["cfg"]["embed"]["ollama_url"] = "http://query.example:11434"
    env["cfg"]["embed"]["ingest_ollama_url"] = "http://ingest.example:11434"
    seen = []

    def spy(text, ollama_url, model, **kw):
        seen.append(ollama_url)
        return bow_embedding(text)
    with patch("carta.embed.embed.get_embedding", side_effect=spy):
        _run(env, transcripts_dir=env["tdir"])
    assert seen and set(seen) == {"http://ingest.example:11434"}


def test_store_is_opened_read_only(env):
    conn = cm.open_store(env["db"])
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM observations")
    finally:
        conn.close()


def test_missing_or_foreign_store_is_an_error(env):
    with pytest.raises(cm.ClaudeMemError, match="not found"):
        cm.open_store(env["tmp"] / "nope.db")
    other = env["tmp"] / "other.db"
    sqlite3.connect(other).execute("CREATE TABLE t (x)").connection.commit()
    with pytest.raises(cm.ClaudeMemError, match="missing tables"):
        cm.open_store(other)


def test_session_memory_off_does_nothing(env):
    env["cfg"]["modules"]["session_memory"] = False
    s = _run(env)
    assert s["disabled"] is True and s["imported"] == 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

@pytest.fixture
def project(env, monkeypatch):
    (env["root"] / ".carta").mkdir()
    (env["root"] / ".carta" / "config.yaml").write_text(yaml.safe_dump({
        "project_name": "widgets", "qdrant_url": "http://unused.invalid:6333",
        "sessions": {"transcripts_dir": str(env["tdir"]),
                     "state_dir": str(env["tmp"] / "state")},
        "embed": {"embedding_workers": 1},
    }))
    monkeypatch.chdir(env["root"])
    return env


def _main(argv, monkeypatch):
    from carta import cli
    monkeypatch.setattr(sys, "argv", ["carta", *argv])
    cli.main()


def test_cli_dry_run_json(project, monkeypatch, capsys):
    with patch("carta.sessions.claude_mem.QdrantClient", return_value=project["client"]):
        _main(["sessions", "import-claude-mem", "--db", str(project["db"]), "--dry-run",
               "--json"], monkeypatch)
    out = json.loads(capsys.readouterr().out)
    assert out["would_import"] == 3 and out["dry_run"] is True
    assert out["by_month"]["2026-11"]["transcript_on_disk"] == 1


def test_cli_import_then_purge(project, monkeypatch, capsys):
    with patch("carta.sessions.claude_mem.QdrantClient", return_value=project["client"]):
        _main(["sessions", "import-claude-mem", "--db", str(project["db"])], monkeypatch)
        assert "Imported 3 session(s)" in capsys.readouterr().out
        _main(["sessions", "import-claude-mem", "--purge", "--json"], monkeypatch)
    assert json.loads(capsys.readouterr().out)["purged"] >= 3
    flt = Filter(must=[FieldCondition(key="source", match=MatchValue(value="claude-mem"))])
    assert project["client"].count("widgets_sessions", count_filter=flt).count == 0


def test_cli_missing_db_exits_1(project, monkeypatch, capsys):
    with pytest.raises(SystemExit) as e:
        _main(["sessions", "import-claude-mem", "--db", str(project["tmp"] / "nope.db"),
               "--dry-run"], monkeypatch)
    assert e.value.code == 1
    assert "not found" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Sessions recorded in another checkout are not imported (cross-project leak)
# ---------------------------------------------------------------------------

def _add_foreign_namesake(env):
    """A different checkout that happens to share the project's name."""
    other = env["tmp"] / "elsewhere" / "widgets"
    other.mkdir(parents=True)
    db = sqlite3.connect(env["db"])
    t = ms(2026, 8, 5)
    _session(db, "mem-namesake", "cc-namesake", "widgets", t, cwd=str(other))
    _prompt(db, "cc-namesake", 1, "Secret plans of the unrelated namesake repo", t)
    _obs(db, "mem-namesake", "widgets", t + 1000, "Namesake observation")
    db.commit()
    db.close()
    return other


def test_session_whose_cwd_is_outside_the_repo_is_not_imported(env):
    _add_foreign_namesake(env)
    s = _run(env, transcripts_dir=env["tdir"])
    texts = " ".join(str(p.payload) for p in _points(env))
    assert "namesake" not in texts.lower()
    assert s["skipped_other_checkout"] == 1
    # sessions with no cwd (placed by project name) and in-repo cwds still import
    assert "Pump duty cycle" in texts and "Telemetry frame drops" in texts


def test_include_other_checkouts_opts_back_in(env):
    _add_foreign_namesake(env)
    s = _run(env, transcripts_dir=env["tdir"], include_other_checkouts=True)
    texts = " ".join(str(p.payload) for p in _points(env))
    assert "namesake" in texts.lower()
    assert s["skipped_other_checkout"] == 0


def test_dry_run_counts_other_checkout_sessions(env):
    _add_foreign_namesake(env)
    s = _run(env, transcripts_dir=env["tdir"], dry_run=True)
    assert s["skipped_other_checkout"] == 1
