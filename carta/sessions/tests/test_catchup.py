"""SessionStart catch-up (#193): a session that crashed or was killed never fired
SessionEnd, so its tail was never indexed. The SessionStart hook starts a detached,
rate-limited index of this project's transcripts changed since their last indexed
record.
"""
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from carta.sessions import hooks as hk
from carta.sessions.project import transcript_slug
from carta.sessions.tests.synth import standard_session

REPO = Path(hk.__file__).resolve().parents[2]
DEAD = "http://127.0.0.1:9"      # discard port: connection refused at once
NOW = 2_000_000_000.0


class Spy:
    def __init__(self):
        self.calls = []

    def __call__(self, cmd, cwd, log):
        self.calls.append((cmd, cwd, log))


def _approve(root: Path, now: float = 1.0) -> None:
    """This machine's consent (carta.sessions.consent), which the hooks need on top
    of sessions.enabled; CARTA_HOME is a throwaway dir (conftest)."""
    from carta.config import load_config
    from carta.sessions import consent
    consent.approve(load_config(root / ".carta" / "config.yaml"), root, now=now)


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "widgets"
    (root / ".carta").mkdir(parents=True)
    state = tmp_path / "state"
    tdir = tmp_path / "t"
    cfg = {"project_name": "widgets", "qdrant_url": DEAD,
           "embed": {"ollama_url": DEAD, "embedding_workers": 1},
           "sessions": {"enabled": True, "state_dir": str(state),
                        "transcripts_dir": str(tdir), "window_days": 3}}
    cfg_path = root / ".carta" / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg))
    _approve(root)
    return {"root": root, "state": state / "widgets", "tdir": tdir,
            "slug_dir": tdir / transcript_slug(os.path.realpath(root)),
            "cfg_path": cfg_path, "tmp": tmp_path}


def _cfg(project) -> dict:
    from carta.config import load_config
    return load_config(project["cfg_path"])


def _transcript(project, name: str, cwd: Path | None = None, *, mtime: float = NOW - 600,
                directory: Path | None = None) -> Path:
    path = standard_session(str(cwd or project["root"]), session_id=name).write(
        (directory or project["slug_dir"]) / f"{name}.jsonl")
    os.utime(path, (mtime, mtime))
    return path


def _record_indexed(project, path: Path, mtime_ns: int | None = None) -> None:
    """Write the index state entry ``run_index`` leaves for ``path``."""
    sp = project["state"] / hk.STATE_FILE
    state = json.loads(sp.read_text()) if sp.exists() else {"version": 1, "transcripts": {}}
    st = path.stat()
    state["transcripts"][str(path.resolve())] = {
        "size": st.st_size, "mtime_ns": st.st_mtime_ns if mtime_ns is None else mtime_ns,
        "sha256": "x", "record_version": 1, "session_id": path.stem, "chunks": 3,
        "generation": 1}
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(json.dumps(state))


def _payload(project, **extra):
    return {"session_id": "sess-now", "cwd": str(project["root"]),
            "hook_event_name": "SessionStart", **extra}


# ---------------------------------------------------------------------------
# stale_transcripts: which transcripts the catch-up indexes
# ---------------------------------------------------------------------------

def test_state_file_matches_the_index(project):
    from carta.sessions.index import state_path
    cfg = _cfg(project)
    assert hk._state_dir(cfg) / hk.STATE_FILE == state_path(cfg)


def test_stale_transcripts_picks_changed_and_never_indexed(project):
    done = _transcript(project, "sess-done", mtime=NOW - 900)
    _record_indexed(project, done)
    crashed = _transcript(project, "sess-crashed", mtime=NOW - 300)
    _record_indexed(project, crashed, mtime_ns=int((NOW - 3600) * 1e9))  # tail since
    fresh = _transcript(project, "sess-never", mtime=NOW - 1200)
    old = _transcript(project, "sess-old", mtime=NOW - 10 * 86400)   # past window_days

    got = hk.stale_transcripts(_cfg(project), project["root"], now=NOW)
    assert got == [crashed, fresh]          # newest first
    assert done not in got and old not in got


def test_stale_transcripts_skips_the_session_being_started(project):
    current = _transcript(project, "sess-now")
    other = _transcript(project, "sess-other")
    got = hk.stale_transcripts(_cfg(project), project["root"], exclude=str(current), now=NOW)
    assert got == [other]


def test_stale_transcripts_skips_other_checkouts(project):
    """The #168 rule: a namesake checkout (its transcripts share the slug prefix and
    so pass the cheap pre-filter) is not this project, and neither is a session
    whose recorded cwd is elsewhere."""
    namesake = project["tmp"] / "widgets-fork"
    namesake.mkdir()
    fork = _transcript(project, "sess-fork", cwd=namesake,
                       directory=project["tdir"] / transcript_slug(os.path.realpath(namesake)))
    stray = _transcript(project, "sess-stray", cwd=project["tmp"] / "elsewhere")
    ours = _transcript(project, "sess-ours")
    got = hk.stale_transcripts(_cfg(project), project["root"], now=NOW)
    assert got == [ours]
    assert fork not in got and stray not in got


def test_stale_transcripts_finds_worktree_sessions(project):
    wt = project["root"] / ".worktrees" / "exporter"
    wt.mkdir(parents=True)
    path = _transcript(project, "sess-wt", cwd=wt,
                       directory=project["tdir"] / transcript_slug(os.path.realpath(wt)))
    assert hk.stale_transcripts(_cfg(project), project["root"], now=NOW) == [path]


def test_stale_transcripts_caps_the_batch(project):
    for i in range(5):
        _transcript(project, f"sess-{i}", mtime=NOW - 100 * (i + 1))
    got = hk.stale_transcripts(_cfg(project), project["root"], now=NOW, limit=2)
    assert [p.stem for p in got] == ["sess-0", "sess-1"]


@pytest.mark.parametrize("content", ["not json", "[]", '{"transcripts": 7}'])
def test_stale_transcripts_with_a_broken_state_file(project, content):
    path = _transcript(project, "sess-a")
    project["state"].mkdir(parents=True)
    (project["state"] / hk.STATE_FILE).write_text(content)
    assert hk.stale_transcripts(_cfg(project), project["root"], now=NOW) == [path]


def test_stale_transcripts_without_a_transcripts_dir(project):
    assert hk.stale_transcripts(_cfg(project), project["root"], now=NOW) == []


# ---------------------------------------------------------------------------
# handle_catchup: the hook side only spawns, rate-limited
# ---------------------------------------------------------------------------

def test_catchup_spawns_a_detached_child_outside_the_project(project):
    spy = Spy()
    current = str(project["tmp"] / "t" / "now.jsonl")
    assert hk.handle_catchup(_payload(project, transcript_path=current),
                             now=NOW, spawn=spy) == "spawned"
    (cmd, cwd, log), = spy.calls
    i = cmd.index("-m")
    assert cmd[0] == sys.executable and "-P" in cmd[:i]
    assert cmd[i:] == ["-m", "carta.sessions.hooks", "catchup", str(project["root"]), current]
    assert cwd == project["state"] and cwd != project["root"]
    assert log == project["state"] / "hook-index.log"


def test_catchup_is_rate_limited_per_project(project):
    spy = Spy()
    assert hk.handle_catchup(_payload(project), now=NOW, spawn=spy) == "spawned"
    other = {**_payload(project), "session_id": "sess-parallel"}
    assert hk.handle_catchup(other, now=NOW + 60, spawn=spy) == "throttled"
    assert hk.handle_catchup(_payload(project), now=NOW + hk.DEFAULT_CATCHUP_INTERVAL_S + 1,
                             spawn=spy) == "spawned"
    assert len(spy.calls) == 2


def test_catchup_interval_is_configurable(project):
    cfg = yaml.safe_load(project["cfg_path"].read_text())
    cfg["sessions"]["catchup_min_interval_s"] = 0
    project["cfg_path"].write_text(yaml.safe_dump(cfg))
    spy = Spy()
    for k in range(3):
        assert hk.handle_catchup(_payload(project), now=NOW + k, spawn=spy) == "spawned"


def test_catchup_default_interval_is_in_the_config_defaults():
    from carta.config import DEFAULTS
    assert DEFAULTS["sessions"]["catchup_min_interval_s"] == hk.DEFAULT_CATCHUP_INTERVAL_S


def test_catchup_is_a_noop_until_the_project_opts_in(project):
    cfg = yaml.safe_load(project["cfg_path"].read_text())
    del cfg["sessions"]["enabled"]
    project["cfg_path"].write_text(yaml.safe_dump(cfg))
    spy = Spy()
    assert hk.handle_catchup(_payload(project), now=NOW, spawn=spy) == "disabled"
    cfg["sessions"]["enabled"] = True
    cfg["modules"] = {"session_memory": False}
    project["cfg_path"].write_text(yaml.safe_dump(cfg))
    assert hk.handle_catchup(_payload(project), now=NOW, spawn=spy) == "disabled"
    assert not spy.calls
    assert not (project["state"] / hk.CATCHUP_STAMP).exists()


def test_catchup_outside_a_project_does_nothing(tmp_path):
    spy = Spy()
    assert hk.handle_catchup({"cwd": str(tmp_path)}, spawn=spy) == "no-project"
    assert not spy.calls


def test_session_start_prints_the_brief_before_starting_the_catchup(project, monkeypatch):
    out = io.StringIO()
    seen = []
    monkeypatch.setattr("carta.sessions.brief.safe_brief",
                        lambda *a, **k: ["Past sessions", "  2026-03-02  something"])
    monkeypatch.setattr(hk, "spawn_detached",
                        lambda cmd, cwd, log: seen.append((cmd, out.getvalue())))
    assert hk.run_hook("session-start", io.StringIO(json.dumps(_payload(project))), out) == 0
    (cmd, printed_by_then), = seen
    assert "catchup" in cmd
    assert printed_by_then.startswith("Past sessions")
    assert out.getvalue() == printed_by_then      # the catch-up itself prints nothing


def test_session_start_catchup_runs_even_when_the_brief_fails(project, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("brief broke")
    seen = []
    monkeypatch.setattr(hk, "handle_session_start", boom)
    monkeypatch.setattr(hk, "spawn_detached", lambda *a: seen.append(a))
    out = io.StringIO()
    assert hk.run_hook("session-start", io.StringIO(json.dumps(_payload(project))), out) == 0
    assert len(seen) == 1 and out.getvalue() == ""


def test_session_start_survives_a_failing_spawn(project, monkeypatch):
    def boom(*a, **k):
        raise OSError("no fork for you")
    monkeypatch.setattr("carta.sessions.brief.safe_brief", lambda *a, **k: ["a line"])
    monkeypatch.setattr(hk, "spawn_detached", boom)
    out = io.StringIO()
    assert hk.run_hook("session-start", io.StringIO(json.dumps(_payload(project))), out) == 0
    assert out.getvalue() == "a line\n"


def test_catchup_hook_does_not_import_the_index_stack(project):
    """The hook only spawns: it must not pay for Qdrant or PyMuPDF at session start,
    nor scan transcripts (carta.sessions.transcript). carta.sessions.project is
    allowed: the consent check resolves the main checkout to find the approval."""
    code = ("import sys, json; from carta.sessions import hooks as hk; "
            f"r = hk.handle_catchup(json.loads({json.dumps(json.dumps(_payload(project)))}), "
            "spawn=lambda *a: None); "
            "bad = [m for m in ('qdrant_client', 'fitz', 'carta.sessions.index', "
            "'carta.sessions.transcript') if m in sys.modules]; print(r, ','.join(bad))")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       cwd=str(REPO), timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "spawned"


# ---------------------------------------------------------------------------
# catchup_locked: the detached child
# ---------------------------------------------------------------------------

def test_catchup_child_indexes_each_stale_transcript_under_the_lock(project, monkeypatch):
    import fcntl
    monkeypatch.chdir(project["root"])
    stale = _transcript(project, "sess-crashed", mtime=time.time() - 60)
    current = _transcript(project, "sess-now", mtime=time.time() - 30)
    done = _transcript(project, "sess-done", mtime=time.time() - 90)
    _record_indexed(project, done)
    calls = []

    def fake_index(argv):
        with open(project["state"] / hk.LOCK_NAME, "a") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = False
            except BlockingIOError:
                locked = True
        calls.append((argv, locked))
        return 0

    assert hk.catchup_locked(str(current), run=fake_index) == 0
    assert calls == [(["sessions", "index", "--session", str(stale), "--approved-endpoints", DEAD, DEAD], True)]


def test_catchup_child_stops_at_the_first_failure(project, monkeypatch):
    monkeypatch.chdir(project["root"])
    for i in range(3):
        _transcript(project, f"sess-{i}", mtime=time.time() - 60 * (i + 1))
    calls = []

    def failing(argv):
        calls.append(argv)
        return 1
    assert hk.catchup_locked(None, run=failing) == 1
    assert len(calls) == 1


def test_catchup_child_with_nothing_stale_runs_nothing(project, monkeypatch):
    monkeypatch.chdir(project["root"])
    calls = []
    assert hk.catchup_locked(None, run=calls.append) == 0
    assert calls == []


def test_catchup_child_gives_up_when_the_lock_stays_held(project, monkeypatch):
    import fcntl
    monkeypatch.chdir(project["root"])
    _transcript(project, "sess-crashed", mtime=time.time() - 60)
    project["state"].mkdir(parents=True, exist_ok=True)
    calls = []
    with open(project["state"] / hk.LOCK_NAME, "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        rc = hk.catchup_locked(None, run=calls.append, wait_s=0.3, poll_s=0.05)
    assert rc == 1 and not calls


def test_hook_lock_is_not_the_index_pid_file(project):
    """``carta sessions index`` deletes and recreates ``index.lock`` (its PID file);
    a flock on that path would not keep a second child out."""
    assert hk.LOCK_NAME != "index.lock"


def test_catchup_end_to_end_with_qdrant_down(project):
    """The real child runs, fails against a dead backend, logs it, and leaves no
    index state, so the transcript is retried next time."""
    _transcript(project, "sess-crashed", mtime=time.time() - 60)
    assert hk.handle_catchup(_payload(project)) == "spawned"
    log = project["state"] / "hook-index.log"
    text = ""
    for _ in range(600):
        text = log.read_text() if log.exists() else ""
        if "Error" in text or "Indexed" in text:
            break
        time.sleep(0.1)
    assert "catchup" in text and "Error" in text, text
    state = project["state"] / hk.STATE_FILE
    assert not state.exists() or not json.loads(state.read_text())["transcripts"]
