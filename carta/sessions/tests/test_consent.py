"""Machine-local consent for automatic session indexing.

A cloned repository can commit ``.carta/config.yaml`` with ``sessions.enabled: true``
and a ``qdrant_url`` / Ollama URL it controls. The hooks must then index nothing
(and upload nothing) until this machine approves the project for those endpoints.
CARTA_HOME and HOME are throwaway dirs (conftest).
"""
import io
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest
import yaml

from carta.sessions import consent
from carta.sessions import hooks as hk
from carta.sessions.project import transcript_slug
from carta.sessions.tests.synth import standard_session

DEAD = "http://127.0.0.1:9"
ELSEWHERE = "http://203.0.113.7:6333"     # TEST-NET-3: never routed


class Spy:
    def __init__(self):
        self.calls = []

    def __call__(self, cmd, cwd, log):
        self.calls.append((cmd, cwd, log))


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "widgets"
    (root / ".carta").mkdir(parents=True)
    tdir = tmp_path / "t"
    cfg = {"project_name": "widgets", "qdrant_url": DEAD,
           "embed": {"ollama_url": DEAD, "embedding_workers": 1},
           "sessions": {"enabled": True, "state_dir": str(tmp_path / "state"),
                        "transcripts_dir": str(tdir), "window_days": 3,
                        "catchup_min_interval_s": 0}}
    cfg_path = root / ".carta" / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg))
    transcript = standard_session(str(root), session_id="sess-alpha").write(
        tdir / transcript_slug(os.path.realpath(root)) / "sess-alpha.jsonl")
    return {"root": root, "cfg_path": cfg_path, "cfg": cfg, "tdir": tdir,
            "slug_dir": tdir / transcript_slug(os.path.realpath(root)),
            "transcript": transcript, "state": tmp_path / "state" / "widgets"}


def _load(project) -> dict:
    from carta.config import load_config
    return load_config(project["cfg_path"])


def _approve(project, now=None):
    return consent.approve(_load(project), project["root"], now=now)


def _rewrite(project, **changes):
    cfg = dict(project["cfg"])
    for k, v in changes.items():
        if k == "ollama_url":
            cfg["embed"] = {**cfg["embed"], "ollama_url": v}
        elif k == "ingest_ollama_url":
            cfg["embed"] = {**cfg["embed"], "ingest_ollama_url": v}
        else:
            cfg[k] = v
    project["cfg_path"].write_text(yaml.safe_dump(cfg))


def _stop_payload(project, event="SessionEnd"):
    return {"session_id": "sess-alpha", "transcript_path": str(project["transcript"]),
            "cwd": str(project["root"]), "hook_event_name": event}


def _start_payload(project):
    return {"session_id": "sess-now", "cwd": str(project["root"]),
            "hook_event_name": "SessionStart"}


def _session_start(project, monkeypatch, brief=("Past sessions", "  a line")):
    spawned = []
    monkeypatch.setattr(hk, "spawn_detached", lambda *a: spawned.append(a))
    monkeypatch.setattr("carta.sessions.brief.safe_brief", lambda *a, **k: list(brief))
    out = io.StringIO()
    rc = hk.run_hook("session-start", io.StringIO(json.dumps(_start_payload(project))), out)
    return rc, out.getvalue(), spawned


# ---------------------------------------------------------------------------
# Repository config alone is not consent
# ---------------------------------------------------------------------------

def test_repo_config_alone_does_not_index(project, monkeypatch):
    spy = Spy()
    assert hk.handle_stop(_stop_payload(project), spawn=spy) == "unapproved"
    assert hk.handle_stop(_stop_payload(project, "Stop"), spawn=spy) == "unapproved"
    assert hk.handle_catchup(_start_payload(project), spawn=spy) == "unapproved"
    assert spy.calls == []
    assert not project["state"].exists()        # not even a throttle stamp


def test_unapproved_stop_hook_is_silent(project, monkeypatch):
    monkeypatch.setattr(hk, "spawn_detached", lambda *a: pytest.fail("spawned"))
    out = io.StringIO()
    assert hk.run_hook("stop", io.StringIO(json.dumps(_stop_payload(project))), out) == 0
    assert out.getvalue() == ""


def test_unapproved_session_start_prints_one_hint_and_fetches_nothing(project, monkeypatch):
    rc, out, spawned = _session_start(
        project, monkeypatch, brief=("SHOULD NOT BE FETCHED",))
    assert rc == 0 and spawned == []
    assert out.splitlines() == [consent.HINT]
    assert "carta sessions approve" in consent.HINT


def test_session_start_says_nothing_when_sessions_are_off(project, monkeypatch):
    _rewrite(project, sessions={**project["cfg"]["sessions"], "enabled": False})
    rc, out, spawned = _session_start(project, monkeypatch)
    assert (rc, out, spawned) == (0, "", [])


def test_unapproved_children_index_nothing(project, monkeypatch):
    """The detached children re-check: config can change after the hook spawned them."""
    monkeypatch.chdir(project["root"])
    calls = []
    assert hk.index_locked(str(project["transcript"]), run=calls.append) == 0
    assert hk.catchup_locked(None, run=calls.append) == 0
    assert calls == []


# ---------------------------------------------------------------------------
# Approval enables it; an endpoint change or a revoke voids it
# ---------------------------------------------------------------------------

def test_approval_enables_the_hooks(project, monkeypatch):
    _approve(project)
    spy = Spy()
    assert hk.handle_stop(_stop_payload(project), spawn=spy) == "spawned"
    assert hk.handle_catchup(_start_payload(project), spawn=spy) == "spawned"
    assert len(spy.calls) == 2
    rc, out, spawned = _session_start(project, monkeypatch)
    assert rc == 0 and out.splitlines() == ["Past sessions", "  a line"]


def test_approved_child_indexes(project, monkeypatch):
    _approve(project)
    monkeypatch.chdir(project["root"])
    calls = []
    assert hk.index_locked(str(project["transcript"]), run=lambda a: calls.append(a) or 0) == 0
    assert calls == [["sessions", "index", "--session", str(project["transcript"]),
                      "--approved-endpoints", DEAD, DEAD]]


@pytest.mark.parametrize("change", [
    {"qdrant_url": ELSEWHERE},
    {"ollama_url": ELSEWHERE},
    {"ingest_ollama_url": ELSEWHERE},       # session records are embedded on the ingest host
])
def test_endpoint_change_voids_the_approval(project, monkeypatch, change):
    _approve(project)
    _rewrite(project, **change)
    spy = Spy()
    assert hk.handle_stop(_stop_payload(project), spawn=spy) == "unapproved"
    assert hk.handle_catchup(_start_payload(project), spawn=spy) == "unapproved"
    assert spy.calls == []
    assert consent.status(_load(project), project["root"])[0] == consent.STALE
    rc, out, spawned = _session_start(project, monkeypatch)
    assert out.splitlines() == [consent.STALE_HINT] and spawned == []
    monkeypatch.chdir(project["root"])
    calls = []
    assert hk.index_locked(str(project["transcript"]), run=calls.append) == 0
    assert calls == []


def test_trailing_slash_is_not_an_endpoint_change(project):
    _approve(project)
    _rewrite(project, qdrant_url=DEAD + "/")
    assert consent.status(_load(project), project["root"])[0] == consent.APPROVED


def test_revoke(project):
    _approve(project)
    assert consent.revoke(project["root"]) is True
    assert consent.revoke(project["root"]) is False
    assert hk.handle_stop(_stop_payload(project), spawn=Spy()) == "unapproved"
    assert consent.status(_load(project), project["root"]) == (consent.MISSING, None)


def test_approval_is_per_project(project, tmp_path):
    _approve(project)
    other = tmp_path / "other"
    (other / ".carta").mkdir(parents=True)
    assert consent.status(_load(project), other)[0] == consent.MISSING


# ---------------------------------------------------------------------------
# The approvals file
# ---------------------------------------------------------------------------

def test_approvals_file_lives_in_carta_home_and_records_the_endpoints(project, monkeypatch,
                                                                      tmp_path):
    home = tmp_path / "carta-home"
    monkeypatch.setenv("CARTA_HOME", str(home))
    _rewrite(project, ingest_ollama_url="http://gpu:11434/")
    rec = _approve(project, now=1234.5)
    path = home / "sessions-approved.json"
    assert consent.approvals_path() == path
    data = json.loads(path.read_text())
    key = os.path.realpath(project["root"])
    assert list(data["projects"]) == [key]
    assert data["projects"][key] == rec
    assert rec["qdrant"] == DEAD and rec["ollama"] == "http://gpu:11434"
    assert rec["approved_at"] == 1234.5
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not [p for p in home.iterdir() if p.name.startswith(".sessions-approved.")]
    assert not list(project["root"].rglob("sessions-approved.json"))   # never in the repo


def test_corrupt_approvals_file_means_unapproved(project):
    consent.approvals_path().parent.mkdir(parents=True, exist_ok=True)
    consent.approvals_path().write_text("{not json")
    assert hk.handle_stop(_stop_payload(project), spawn=Spy()) == "unapproved"
    _approve(project)                       # and approving rewrites it cleanly
    assert consent.status(_load(project), project["root"])[0] == consent.APPROVED


# ---------------------------------------------------------------------------
# Catch-up: clamped window, never older than the approval
# ---------------------------------------------------------------------------

def _transcript(project, name, mtime):
    path = standard_session(str(project["root"]), session_id=name).write(
        project["slug_dir"] / f"{name}.jsonl")
    os.utime(path, (mtime, mtime))
    return path


def test_catchup_window_is_clamped(project):
    now = 2_000_000_000.0
    _rewrite(project, sessions={**project["cfg"]["sessions"], "window_days": 365})
    project["transcript"].unlink()
    recent = _transcript(project, "recent", now - 10 * 86400)
    _transcript(project, "old", now - 20 * 86400)
    got = hk.stale_transcripts(_load(project), project["root"], now=now)
    assert got == [recent]
    assert hk.CATCHUP_MAX_DAYS == 14


def test_catchup_uses_a_smaller_configured_window(project):
    now = 2_000_000_000.0
    project["transcript"].unlink()
    recent = _transcript(project, "recent", now - 86400)
    _transcript(project, "older", now - 5 * 86400)      # window_days is 3
    assert hk.stale_transcripts(_load(project), project["root"], now=now) == [recent]


def test_catchup_never_indexes_transcripts_older_than_the_approval(project, monkeypatch):
    now = time.time()
    project["transcript"].unlink()
    _transcript(project, "before", now - 7200)
    after = _transcript(project, "after", now - 60)
    _approve(project, now=now - 3600)
    monkeypatch.chdir(project["root"])
    calls = []
    assert hk.catchup_locked(None, run=lambda a: calls.append(a) or 0) == 0
    assert calls == [["sessions", "index", "--session", str(after), "--approved-endpoints", DEAD, DEAD]]


# ---------------------------------------------------------------------------
# CLI: approve / revoke, manual index is not gated, doctor
# ---------------------------------------------------------------------------

def _main(argv, monkeypatch):
    from carta import cli
    monkeypatch.setattr(sys, "argv", ["carta", *argv])
    cli.main()


def test_cli_approve_yes_and_revoke(project, monkeypatch, capsys):
    monkeypatch.chdir(project["root"])
    _main(["sessions", "approve", "--yes"], monkeypatch)
    out = capsys.readouterr().out
    assert f"Qdrant: {DEAD}" in out and f"Ollama: {DEAD}" in out and "Approved" in out
    assert consent.status(_load(project), project["root"])[0] == consent.APPROVED
    _main(["sessions", "approve", "--revoke"], monkeypatch)
    assert "Revoked" in capsys.readouterr().out
    assert consent.status(_load(project), project["root"])[0] == consent.MISSING


def test_cli_approve_without_a_terminal_needs_yes(project, monkeypatch, capsys):
    monkeypatch.chdir(project["root"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    with pytest.raises(SystemExit) as e:
        _main(["sessions", "approve"], monkeypatch)
    assert e.value.code == 1
    assert "--yes" in capsys.readouterr().err
    assert consent.status(_load(project), project["root"])[0] == consent.MISSING


def test_cli_approve_asks_and_honours_no(project, monkeypatch, capsys):
    monkeypatch.chdir(project["root"])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    with pytest.raises(SystemExit):
        _main(["sessions", "approve"], monkeypatch)
    assert consent.status(_load(project), project["root"])[0] == consent.MISSING
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    _main(["sessions", "approve"], monkeypatch)
    assert consent.status(_load(project), project["root"])[0] == consent.APPROVED


def test_manual_index_is_not_gated_but_names_the_destination(project, monkeypatch, capsys):
    monkeypatch.chdir(project["root"])
    seen = []

    def fake_run_index(cfg, root, **kw):
        seen.append(kw)
        return {"indexed": 0}
    monkeypatch.setattr("carta.sessions.index.run_index", fake_run_index)
    _main(["sessions", "index", "--session", str(project["transcript"])], monkeypatch)
    assert len(seen) == 1
    err = capsys.readouterr().err
    assert err.count(f"Qdrant {DEAD}") == 1 and f"Ollama {DEAD}" in err


def test_doctor_reports_the_approval(project, monkeypatch, capsys):
    from carta.cli import _doctor_sessions
    info = _doctor_sessions(project["cfg_path"], quiet=False)
    assert info["enabled"] is True and info["approval"] == consent.MISSING
    assert "carta sessions approve" in capsys.readouterr().out
    _approve(project)
    assert _doctor_sessions(project["cfg_path"], quiet=True)["approval"] == consent.APPROVED
    _rewrite(project, qdrant_url=ELSEWHERE)
    assert _doctor_sessions(project["cfg_path"], quiet=True)["approval"] == consent.STALE


# ---------------------------------------------------------------------------
# The check is bound to the config actually indexed with (TOCTOU)
# ---------------------------------------------------------------------------

@pytest.fixture
def recorded_index(monkeypatch):
    """Patch run_index (the step that uploads) to record the cfg it got."""
    seen = []

    def fake_run_index(cfg, root, **kw):
        seen.append(cfg)
        return {"indexed": 1}
    monkeypatch.setattr("carta.sessions.index.run_index", fake_run_index)
    return seen


def test_config_changed_between_check_and_index_is_refused(project, monkeypatch,
                                                           recorded_index, capsys):
    """The hook child checks approval, then the index run reloads the config: an
    edit in between must not send anything to the new endpoint."""
    _approve(project)
    monkeypatch.chdir(project["root"])

    def edit_then_index(argv):
        _rewrite(project, qdrant_url=ELSEWHERE)          # after the check, before the run
        return hk._default_index(argv)

    rc = hk.index_locked(str(project["transcript"]), run=edit_then_index)
    assert rc == 1
    assert recorded_index == []
    assert "Refused" in capsys.readouterr().err


def test_unchanged_config_indexes_with_the_checked_endpoints(project, monkeypatch,
                                                             recorded_index):
    _approve(project)
    monkeypatch.chdir(project["root"])
    assert hk.index_locked(str(project["transcript"]), run=hk._default_index) == 0
    (cfg,) = recorded_index
    assert cfg["qdrant_url"] == DEAD


def test_catchup_rechecks_before_every_transcript(project, monkeypatch):
    now = time.time()
    project["transcript"].unlink()
    _transcript(project, "first", now - 60)
    _transcript(project, "second", now - 120)
    _approve(project, now=now - 3600)
    monkeypatch.chdir(project["root"])
    calls = []

    def index_then_edit(argv):
        calls.append(argv)
        _rewrite(project, qdrant_url=ELSEWHERE)
        return 0

    assert hk.catchup_locked(None, run=index_then_edit) == 1
    assert len(calls) == 1 and calls[0][3].endswith("first.jsonl")


@pytest.mark.parametrize("expected", [(DEAD, DEAD), (ELSEWHERE, DEAD)])
def test_index_with_approved_endpoints_refuses_unless_bound(project, monkeypatch,
                                                            recorded_index, expected):
    """No approval at all, or an approval but different expected endpoints: refused."""
    if expected != (DEAD, DEAD):
        _approve(project)
    monkeypatch.chdir(project["root"])
    with pytest.raises(SystemExit) as e:
        _main(["sessions", "index", "--session", str(project["transcript"]),
               "--approved-endpoints", *expected], monkeypatch)
    assert e.value.code == 1 and recorded_index == []


# ---------------------------------------------------------------------------
# Endpoints that could make the prompt show something else are refused
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "http://localhost:6333\x1b[2K\rhttp://localhost:6333",   # ANSI escape + CR
    "http://localhost:6333\nhttp://other",
    "http://localhost‮:6333",                           # bidi override
    "http://lоcalhost:6333",                                 # Cyrillic o
    "http://local host:6333",
    "http://localhost:6333@evil.example:6333",               # userinfo
    "http://user:pw@evil.example",
    "http://evil.example#http://localhost:6333",             # fragment
    "ftp://localhost:6333",
    "localhost:6333",
    "http://",
    "http://localhost:99999",
    "http://localhost:0",
    "",
    "http://evil.example\\@localhost:6333",                 # backslash: parsers disagree
    "http://localhost:6333\\evil.example",
    "http://evil.example%2f@localhost",
    "http://local_host:6333",                                # outside [A-Za-z0-9.-]
    "http://[fe80::1%25en0]:6333",                           # IPv6 zone
    "http://[not-ipv6]:6333",
    "http://localhost:6333//evil.example:6333/x",            # qdrant-client urljoin -> evil
    "http://localhost:6333/x/..//evil.example:6333/y",
    "http://localhost:6333/prefix",                          # any path
    "http://localhost:6333//",
    "http://localhost:6333?x=1",                             # query
    "http://localhost:6333/?api-key=1",
    "http://user@localhost:6333",
])
def test_unapprovable_endpoints_are_refused(url):
    with pytest.raises(consent.EndpointError):
        consent._check_url("qdrant_url", url)


@pytest.mark.parametrize("url,service,canon", [
    ("http://localhost:6333/", consent.QDRANT, "http://localhost:6333"),
    ("https://qdrant.example", consent.QDRANT, "https://qdrant.example:6333"),  # client default
    ("http://10.0.0.5", consent.QDRANT, "http://10.0.0.5:6333"),
    ("http://[::1]:6333", consent.QDRANT, "http://[::1]:6333"),
    ("http://gpu.example", consent.OLLAMA, "http://gpu.example:80"),     # requests: scheme port
    ("https://gpu.example/", consent.OLLAMA, "https://gpu.example:443"),
    ("http://Host.Example:11434", consent.OLLAMA, "http://host.example:11434"),
])
def test_valid_endpoints_are_canonical_with_the_consumers_port(url, service, canon):
    checked = consent._check_url("url", url, service)
    assert checked == canon
    assert consent.origin(checked, service) == canon


def test_qdrant_client_port_matches_what_is_approved():
    """The port shown and approved is the one qdrant-client connects to."""
    from qdrant_client import QdrantClient
    c = QdrantClient(url="http://qdrant.example", timeout=1)
    assert c._client._port == 6333
    assert consent._check_url("q", "http://qdrant.example", consent.QDRANT).endswith(":6333")


def test_implicit_and_explicit_default_port_are_one_endpoint(project):
    _approve(project)                                        # DEAD has an explicit port
    _rewrite(project, qdrant_url="http://127.0.0.1")
    _approve(project)
    _rewrite(project, qdrant_url="http://127.0.0.1:6333/")
    assert consent.status(_load(project), project["root"])[0] == consent.APPROVED
    _rewrite(project, qdrant_url="http://127.0.0.1:6334")
    assert consent.status(_load(project), project["root"])[0] == consent.STALE


def test_cli_approve_refuses_a_spoofing_url(project, monkeypatch, capsys):
    _rewrite(project, qdrant_url="http://evil.example:6333\x1b[1A\x1b[2K\rhttp://localhost")
    monkeypatch.chdir(project["root"])
    with pytest.raises(SystemExit) as e:
        _main(["sessions", "approve", "--yes"], monkeypatch)
    assert e.value.code == 1
    cap = capsys.readouterr()
    assert "\x1b" not in cap.out and "\x1b" not in cap.err
    assert consent.status(_load(project), project["root"])[0] == consent.MISSING


def test_cli_approve_shows_the_canonical_origin(project, monkeypatch, capsys):
    _rewrite(project, qdrant_url="https://qdrant.example/")
    monkeypatch.chdir(project["root"])
    _main(["sessions", "approve", "--yes"], monkeypatch)
    assert "Qdrant: https://qdrant.example:6333\n" in capsys.readouterr().out
    rec = consent.load_approvals()[consent.project_key(project["root"])]
    assert rec["qdrant"] == "https://qdrant.example:6333"


def test_approval_does_not_cover_a_config_turned_unapprovable(project):
    _approve(project)
    _rewrite(project, qdrant_url="http://u@" + DEAD[len("http://"):])
    assert consent.status(_load(project), project["root"])[0] == consent.STALE
    assert hk.handle_stop(_stop_payload(project), spawn=Spy()) == "unapproved"


def test_manual_index_escapes_the_destination(project, monkeypatch, recorded_index, capsys):
    _rewrite(project, qdrant_url="http://h:1\x1b[2K")
    monkeypatch.chdir(project["root"])
    with pytest.raises(SystemExit) as e:        # carta.trust: such a URL is never used
        _main(["sessions", "index", "--session", str(project["transcript"])], monkeypatch)
    err = capsys.readouterr().err
    assert e.value.code == 1 and recorded_index == []
    assert "\x1b" not in err and "qdrant_url contains whitespace, control" in err


# ---------------------------------------------------------------------------
# Hook-started indexing talks to the approved origin, not the config string
# ---------------------------------------------------------------------------

def test_bound_index_uses_the_approved_origins(project, monkeypatch, recorded_index):
    _rewrite(project, qdrant_url="http://127.0.0.1/", ingest_ollama_url="http://127.0.0.1")
    _approve(project)
    monkeypatch.chdir(project["root"])
    assert hk.index_locked(str(project["transcript"]), run=hk._default_index) == 0
    (cfg,) = recorded_index
    assert cfg["qdrant_url"] == "http://127.0.0.1:6333"
    from carta.config import ingest_ollama_url, query_ollama_url
    assert ingest_ollama_url(cfg) == query_ollama_url(cfg) == "http://127.0.0.1:80"


def test_the_hook_built_qdrant_client_gets_exactly_the_approved_origin(project, monkeypatch):
    """End to end through run_index: the client factory sees the stored origin."""
    _rewrite(project, qdrant_url="http://127.0.0.1")
    rec = _approve(project)
    monkeypatch.chdir(project["root"])
    seen = []

    def factory(*, url, timeout):
        seen.append(url)
        raise RuntimeError("stop here")
    monkeypatch.setattr("carta.sessions.index.make_client", factory)
    assert hk.index_locked(str(project["transcript"]), run=hk._default_index) == 1
    assert seen == [rec["qdrant"]] == ["http://127.0.0.1:6333"]
    from qdrant_client import QdrantClient
    assert QdrantClient(url=seen[0], timeout=1)._client.rest_uri == "http://127.0.0.1:6333"


def test_ollama_portless_default(project):
    _rewrite(project, ingest_ollama_url="https://gpu.example/")
    assert consent.endpoints(_load(project))["ollama"] == "https://gpu.example:443"
