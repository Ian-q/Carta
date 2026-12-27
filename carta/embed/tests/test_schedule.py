"""`carta embed --if-due` and the index-age flag (#194)."""
import json
import os
import subprocess
import sys
import time
from unittest.mock import MagicMock, patch

import pytest
import yaml

from carta.embed import schedule
from carta.embed.lock import embed_lock

DAY = 86400


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "demo"
    (root / ".carta").mkdir(parents=True)
    (root / "docs").mkdir()
    (root / ".carta" / "config.yaml").write_text(
        "project_name: demo\nqdrant_url: http://localhost:6333\n")
    monkeypatch.chdir(root)
    return root


def _summary(**kw):
    return {"embedded": 0, "skipped": 0, "errors": [], "failed": [], "partial": [],
            "timed_out": [], **kw}


def _if_due(monkeypatch, *extra, **run):
    from carta.cli import main
    monkeypatch.setattr(sys, "argv", ["carta", "embed", "--if-due", *extra])
    with patch("carta.embed.orchestrator.run_embed", **run) as m:
        with pytest.raises(SystemExit) as e:
            main()
    return e.value.code, m


def test_not_due_exits_without_running(repo, monkeypatch, capsys):
    (repo / "docs" / "a.md").write_text("# A\n")
    schedule.record_run(repo, now=time.time() - 19 * 3600)
    code, m = _if_due(monkeypatch)
    assert code == 0 and not m.called
    assert capsys.readouterr() == ("", "")


def test_due_with_a_new_doc_runs_quietly(repo, monkeypatch, capsys):
    (repo / "docs" / "a.md").write_text("# A\n")
    schedule.record_run(repo, now=time.time() - 21 * 3600)

    def run(*a, **k):
        assert (repo / ".carta" / "embed.lock").exists()
        print("chatter")
        return _summary(embedded=1)
    code, m = _if_due(monkeypatch, side_effect=run)
    assert code == 0 and m.called
    assert capsys.readouterr() == ("", "")
    assert not (repo / ".carta" / "embed.lock").exists()


def test_nothing_changed_stamps_and_contacts_nothing(repo, monkeypatch):
    from carta.registry import load_registry
    code, m = _if_due(monkeypatch)
    assert code == 0 and not m.called
    assert not schedule.is_due(repo, {})
    assert "demo" in json.dumps(load_registry())             # so `carta status` lists it


def test_changed_doc_is_work(repo):
    from carta.embed.induct import generate_sidecar_stub, sidecar_path, write_sidecar
    from carta.embed.lifecycle import compute_file_hash
    doc = repo / "docs" / "a.md"
    doc.write_text("# A\n")
    cfg = {"project_name": "demo", "docs_root": "docs/"}
    stub = generate_sidecar_stub(doc, repo, cfg)
    write_sidecar(doc, stub, repo)
    assert schedule.has_work(repo, cfg)                      # pending
    sc = sidecar_path(doc, repo)
    sc.write_text(yaml.safe_dump({**yaml.safe_load(sc.read_text()), "status": "embedded",
                                  "file_hash": compute_file_hash(doc),
                                  "file_mtime": os.path.getmtime(doc)}))
    assert not schedule.has_work(repo, cfg)
    doc.write_text("# A changed\n")
    os.utime(doc, (1, 1))
    assert schedule.has_work(repo, cfg)


def test_running_embed_wins(repo, monkeypatch, capsys):
    (repo / "docs" / "a.md").write_text("# A\n")
    lock = repo / ".carta" / "embed.lock"
    with embed_lock(lock):
        code, m = _if_due(monkeypatch)
        assert code == 0 and not m.called and lock.exists()
    assert capsys.readouterr() == ("", "")


def test_failure_goes_to_stderr_and_stays_due(repo, monkeypatch, capsys):
    (repo / "docs" / "a.md").write_text("# A\n")
    code, _ = _if_due(monkeypatch, return_value=_summary(errors=["down"]))
    out = capsys.readouterr()
    assert code == 1 and out.out == "" and "1 errors" in out.err
    assert schedule.is_due(repo, {})


def test_a_real_run_prints_only_the_problem(repo):
    (repo / ".carta" / "config.yaml").write_text(
        "project_name: demo\nqdrant_url: http://127.0.0.1:1\n")
    (repo / "docs" / "a.md").write_text("# A\n")
    out = subprocess.run([sys.executable, "-m", "carta", "embed", "--if-due"],
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 1 and out.stdout == ""
    assert "not reachable" in out.stderr and "FutureWarning" not in out.stderr


@pytest.mark.parametrize("extra", [["docs/a.md"], ["--visual"], ["--repair"]])
def test_does_not_combine(repo, monkeypatch, extra):
    code, m = _if_due(monkeypatch, *extra)
    assert code == 2 and not m.called


def test_run_embed_stamps_a_real_run(repo, minimal_cfg):
    from carta.embed import orchestrator
    with patch.object(orchestrator, "make_client", return_value=MagicMock()), \
         patch.object(orchestrator, "ensure_collection"):
        orchestrator.run_embed(repo, minimal_cfg)
    assert schedule.stamp_path(repo).exists() and not schedule.is_due(repo, minimal_cfg)


def _pending_doc(repo, cfg):
    from carta.embed.induct import generate_sidecar_stub, write_sidecar
    doc = repo / "docs" / "a.md"
    doc.write_text("# A\n\nSome text.\n")
    write_sidecar(doc, generate_sidecar_stub(doc, repo, cfg), repo)


def _still_due(repo, cfg):
    """The run wrote a clean "done" status, yet the scheduled embed must still run."""
    st = json.loads((repo / ".carta" / "embed-status.json").read_text())
    assert st["phase"] == "done" and not st["errors"]
    assert schedule.last_run(repo) is None
    assert schedule.is_due(repo, cfg) and schedule.has_work(repo, cfg)


def test_stale_only_run_leaves_it_due(repo, minimal_cfg):
    from carta.embed import orchestrator
    _pending_doc(repo, minimal_cfg)
    with patch.object(orchestrator, "make_client", return_value=MagicMock()), \
         patch.object(orchestrator, "ensure_collection"):
        orchestrator.run_embed(repo, minimal_cfg, stale_only=True)
    _still_due(repo, minimal_cfg)


def test_all_timed_out_leaves_it_due(repo, minimal_cfg):
    from carta.embed import orchestrator
    _pending_doc(repo, minimal_cfg)
    minimal_cfg["embed"]["file_timeout_s"] = 0.01

    def slow(*a, **k):
        time.sleep(0.2)
    with patch.object(orchestrator, "make_client", return_value=MagicMock()), \
         patch.object(orchestrator, "ensure_collection"), \
         patch.object(orchestrator, "_embed_worker", slow):
        assert orchestrator.run_embed(repo, minimal_cfg)["timed_out"] == ["a.md"]
    _still_due(repo, minimal_cfg)


def test_visual_drain_leaves_it_due_and_flagged(repo, minimal_cfg):
    from carta.embed import visual_drain
    _pending_doc(repo, minimal_cfg)
    old = repo / ".carta" / "sidecars" / "docs" / "old.md.embed-meta.yaml"
    old.write_text("status: embedded\nindexed_at: '2020-01-01T00:00:00+00:00'\n")
    with patch.object(visual_drain, "make_client", return_value=MagicMock()), \
         patch("carta.embed.colpali.is_colpali_available", return_value=True), \
         patch("carta.vision.router.SmartRouter"), \
         patch("carta.embed.colpali.ColPaliEmbedder"):
        visual_drain.run_visual_embed(repo, minimal_cfg)
    _still_due(repo, minimal_cfg)
    age = schedule.index_age(repo)
    assert age["old"] and "on this machine" not in schedule.age_text(age)


def test_unreachable_qdrant_does_not_stamp(repo, minimal_cfg):
    from carta.embed import orchestrator
    assert orchestrator.run_embed(repo, minimal_cfg)["errors"]
    assert schedule.last_run(repo) is None


def test_completed():
    assert schedule.completed(_summary())
    assert schedule.completed(_summary(embedded=1, errors=["x"]))
    assert schedule.completed(_summary(skipped=2))
    assert not schedule.completed(_summary(failed=["a.md"]))


def test_future_stamp_is_due(repo):
    schedule.record_run(repo, now=time.time() + DAY)
    assert schedule.is_due(repo, {})


# --- the flag ---------------------------------------------------------------

def test_index_age_threshold_and_off_switch(repo):
    assert schedule.index_age(repo) is None                  # never embedded: no claim
    schedule.record_run(repo, now=time.time() - 15 * DAY)
    assert schedule.index_age(repo)["old"]
    assert not schedule.index_age(repo, {"embed": {"index_stale_days": 30}})["old"]
    assert not schedule.index_age(repo, {"embed": {"index_stale_days": 0}})["old"]
    assert schedule.index_age(repo, {"modules": {"doc_embed": False}}) is None


def test_linked_worktree_uses_the_main_checkouts_run(repo, tmp_path):
    def git(*a):
        subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "x")
    wt = tmp_path / "wt"
    git("worktree", "add", "-q", str(wt))
    schedule.record_run(repo)
    assert not schedule.index_age(wt)["old"]


def test_status_flags_an_old_index(repo):
    from carta.status import format_current, format_other, gather_project_status
    snap = gather_project_status(repo, name="demo", qdrant_url="http://localhost:6333")
    assert snap["index_age"] is None
    sc = repo / ".carta" / "sidecars" / "docs" / "a.md.embed-meta.yaml"
    sc.parent.mkdir(parents=True)
    sc.write_text("status: embedded\nindexed_at: '2020-01-01T00:00:00+00:00'\n")
    snap = gather_project_status(repo, name="demo", qdrant_url="http://localhost:6333")
    assert snap["index_age"]["old"]                          # from the sidecars alone
    assert "last embed" in format_current(snap, color=False)
    assert "last embed" in format_other(snap, color=False)
    schedule.record_run(repo)
    snap = gather_project_status(repo, name="demo", qdrant_url="http://localhost:6333")
    assert "threshold" not in format_current(snap, color=False)
