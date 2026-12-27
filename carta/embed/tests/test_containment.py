"""A sidecar or symlink cannot make `carta embed` read a file outside the repository.

The run tests check two things for the outside file: nothing opened it (a Python
audit hook sees every ``open``), and none of its text reached the upsert call.
"""
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from carta.embed import containment, orchestrator, visual_drain
from carta.embed.containment import SourceGuard

SECRET = "outside-text"
CFG = {"project_name": "acme", "qdrant_url": "http://localhost:6333", "docs_root": "docs/",
       "modules": {}, "embed": {"status_file": False}}

_opened: list | None = None


def _audit(event, args):
    if _opened is not None and event == "open" and isinstance(args[0], (str, bytes)):
        _opened.append(os.fsdecode(args[0]))


sys.addaudithook(_audit)


@pytest.fixture
def opened():
    global _opened
    _opened = []
    yield lambda: {os.path.realpath(p) for p in _opened}
    _opened = None


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "repo" / "docs").mkdir(parents=True)
    (tmp_path / "repo" / "docs" / "ok.md").write_text("# Ok\n\ninside-text\n")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "x.md").write_text(f"# X\n\n{SECRET}\n")
    return tmp_path / "repo"


@pytest.fixture
def uploads(monkeypatch):
    sent = []

    def upsert(chunks, cfg, **kw):
        sent.extend(c["text"] for c in chunks)
        return len(chunks)

    monkeypatch.setattr("carta.embed.file_embed.upsert_chunks", upsert)
    monkeypatch.setattr("carta.embed.orchestrator.make_client", lambda **k: MagicMock())
    monkeypatch.setattr("carta.embed.orchestrator.ensure_collection", lambda *a, **k: None)
    return sent


def _sidecar(repo, name, **data):
    p = repo / ".carta" / "sidecars" / (name + ".embed-meta.yaml")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump({"slug": "s", "status": "pending", **data}))
    return p


def _assert_only_inside(repo, uploads, opened):
    outside = os.path.realpath(repo.parent / "outside")
    assert not [p for p in opened() if p.startswith(outside)]
    assert not [t for t in uploads if SECRET in t]


# --- the check --------------------------------------------------------------

@pytest.mark.parametrize("bad", ["../outside/x.md", "docs/../../outside/x.md", "/etc/hosts",
                                 "docs/a\0b.md", 7, True, ["docs/ok.md"], {"a": 1}])
def test_bad_paths(repo, capsys, bad):
    guard = SourceGuard(repo, CFG)
    assert guard.source(bad) is None
    assert guard.source(bad) is None
    assert capsys.readouterr().err.count("Warning") == 1


@pytest.mark.parametrize("ok", ["docs/ok.md", "docs/gone.md", "docs/../docs/ok.md", "README.md"])
def test_good_paths(repo, capsys, ok):
    assert SourceGuard(repo, CFG).source(ok) == repo / ok
    assert SourceGuard(repo, CFG).source(str(repo / ok)) is not None
    assert capsys.readouterr().err == ""


def test_symlinks(repo):
    out = repo.parent / "outside"
    (repo / "docs" / "file.md").symlink_to(out / "x.md")
    (repo / "docs" / "sub").symlink_to(out)
    (repo / "docs" / "inner.md").symlink_to(repo / "docs" / "ok.md")
    (repo / "docs" / "loop.md").symlink_to(repo / "docs" / "loop.md")
    guard = SourceGuard(repo, CFG)
    assert guard.problem("docs/file.md")
    assert guard.problem("docs/sub/x.md")
    assert guard.problem("docs/inner.md") is None
    guard.problem("docs/loop.md")  # does not raise


def test_repo_reached_through_a_symlink(repo):
    link = repo.parent / "link"
    link.symlink_to(repo)
    assert SourceGuard(link, CFG).problem("docs/ok.md") is None


def test_symlinked_docs_root(repo):
    (repo / "manual").symlink_to(repo.parent / "outside")
    (repo.parent / "outside" / "y.md").symlink_to(repo.parent / "z.md")
    assert SourceGuard(repo, CFG).problem("manual/x.md")
    guard = SourceGuard(repo, {**CFG, "docs_root": "manual/"})
    assert guard.problem("manual/x.md") is None
    assert guard.problem("manual/y.md")


def test_docs_root_is_read_from_the_project_config_when_not_given(repo):
    (repo / "manual").symlink_to(repo.parent / "outside")
    (repo / ".carta").mkdir()
    (repo / ".carta" / "config.yaml").write_text("docs_root: manual\n")
    assert SourceGuard(repo).problem("manual/x.md") is None
    (repo / ".carta" / "config.yaml").write_text("docs_root: [")
    assert SourceGuard(repo).problem("manual/x.md")


@pytest.mark.parametrize("docs_root", ["../outside", "..", "/", 7, None])
def test_docs_root_outside_the_repo_allows_nothing_more(repo, docs_root):
    assert SourceGuard(repo, {**CFG, "docs_root": docs_root}).problem("../outside/x.md")


def test_warning_has_no_control_characters(repo, capsys):
    SourceGuard(repo, CFG).source("../\x1b[2J.md")
    assert "\x1b" not in capsys.readouterr().err


# --- carta embed ------------------------------------------------------------

@pytest.mark.parametrize("status", ["pending", "embedded", "partial"])
@pytest.mark.parametrize("target", ["relative", "absolute", "number", "list"])
def test_run_embed_skips_sidecars_naming_outside_files(repo, uploads, opened, capsys,
                                                       status, target):
    current = {"relative": "../outside/x.md", "absolute": str(repo.parent / "outside/x.md"),
               "number": 7, "list": ["docs/ok.md"]}[target]
    # Both where a pending scan looks and where the canonical one would.
    sc = _sidecar(repo, "docs/x.md", current_path=current, status=status, file_hash="0" * 64)
    before = sc.read_bytes()
    summary = orchestrator.run_embed(repo, dict(CFG))
    assert summary["embedded"] == 1 and summary["errors"] == []
    assert any("inside-text" in t for t in uploads)
    _assert_only_inside(repo, uploads, opened)
    assert sc.read_bytes() == before
    assert capsys.readouterr().err.count("outside this repository") + (
        target in ("number", "list")) == 1


@pytest.mark.parametrize("status", [None, "pending", "embedded"])
def test_run_embed_skips_a_file_symlink_to_outside(repo, uploads, opened, capsys, status):
    (repo / "docs" / "x.md").symlink_to(repo.parent / "outside" / "x.md")
    if status:
        _sidecar(repo, "docs/x.md", current_path="docs/x.md", status=status,
                 file_hash="0" * 64)
    summary = orchestrator.run_embed(repo, dict(CFG))
    assert summary["embedded"] == 1
    _assert_only_inside(repo, uploads, opened)
    assert capsys.readouterr().err.count("docs/x.md") == 1
    assert (repo / ".carta/sidecars/docs/x.md.embed-meta.yaml").exists() is bool(status)


def test_run_embed_still_follows_a_symlinked_docs_folder(tmp_path, uploads):
    (tmp_path / "repo").mkdir()
    (tmp_path / "vault").mkdir()
    (tmp_path / "vault" / "a.md").write_text("# A\n\nvault-text\n")
    (tmp_path / "repo" / "docs").symlink_to(tmp_path / "vault")
    repo = tmp_path / "repo"
    assert orchestrator.run_embed(repo, dict(CFG))["embedded"] == 1
    assert any("vault-text" in t for t in uploads)
    (tmp_path / "vault" / "a.md").write_text("# A\n\nedited-text\n")
    assert orchestrator.run_embed(repo, dict(CFG))["reembedded"] == 1
    assert any("edited-text" in t for t in uploads)


# --- one file ---------------------------------------------------------------

@pytest.fixture
def in_repo(repo, monkeypatch):
    (repo / ".carta").mkdir(exist_ok=True)
    (repo / ".carta" / "config.yaml").write_text(yaml.safe_dump(CFG))
    monkeypatch.setattr("carta.embed.orchestrator.find_config",
                        lambda: repo / ".carta" / "config.yaml")
    return repo


@pytest.mark.parametrize("path", ["docs/link.md", "../outside/x.md", "ABS-LINK", "ABS"])
def test_run_embed_file_refuses_outside_files(in_repo, uploads, opened, path):
    out = in_repo.parent / "outside" / "x.md"
    (in_repo / "docs" / "link.md").symlink_to(out)
    path = {"ABS-LINK": in_repo / "docs" / "link.md", "ABS": out}.get(path, path)
    with pytest.raises(containment.OutsideRepoError, match="outside"):
        orchestrator.run_embed_file(path, dict(CFG), force=True)
    assert uploads == []
    _assert_only_inside(in_repo, uploads, opened)


def test_run_embed_file_in_a_symlinked_docs_folder(in_repo, uploads):
    (in_repo / "manual").symlink_to(in_repo.parent / "outside")
    cfg = {**CFG, "docs_root": "manual/"}
    for path in ("manual/x.md", in_repo / "manual" / "x.md"):
        assert orchestrator.run_embed_file(path, cfg, force=True)["status"] == "ok"
    assert len(uploads) == 2


def test_mcp_reports_an_outside_file_as_invalid(in_repo, uploads, monkeypatch):
    from carta.mcp import server
    monkeypatch.setattr(server, "find_config", lambda: in_repo / ".carta" / "config.yaml")
    out = server.carta_embed(scope="file", path="../outside/x.md")
    assert out["error"] == "invalid_request" and "outside" in out["detail"]
    assert uploads == []


# --- visual drain, repair, readers ------------------------------------------

def test_visual_drain_skips_outside_sources(repo, monkeypatch, capsys):
    (repo.parent / "outside" / "x.pdf").write_bytes(b"%PDF-1.4\n")
    (repo / "docs" / "ok.pdf").write_bytes(b"%PDF-1.4\n")
    (repo / "docs" / "link.pdf").symlink_to(repo.parent / "outside" / "x.pdf")
    for name, cur in {"docs/a.pdf": "../outside/x.pdf", "docs/link.pdf": "docs/link.pdf",
                      "docs/n.pdf": 7, "docs/ok.pdf": "docs/ok.pdf"}.items():
        _sidecar(repo, name, current_path=cur, status="embedded", visual_pending=[1],
                 visual_done=[])
    monkeypatch.setattr("carta.embed.colpali.is_colpali_available", lambda: True)
    monkeypatch.setattr("carta.embed.colpali.ColPaliEmbedder", MagicMock())
    monkeypatch.setattr("carta.vision.router.SmartRouter", MagicMock())
    monkeypatch.setattr(visual_drain, "make_client", lambda **k: MagicMock())
    monkeypatch.setattr(visual_drain, "_delete_visual_orphans", lambda *a, **k: None)
    drained = []
    monkeypatch.setattr(visual_drain, "_visual_embed_one_page",
                        lambda sc, page, *a, **k: drained.append(sc["current_path"]) or {})
    summary = visual_drain.run_visual_embed(repo, dict(CFG))
    assert drained == ["docs/ok.pdf"]
    assert summary["files"] == 1 and summary["pages_failed"] == 0
    assert capsys.readouterr().err.count("Warning: skipped") == 3


def test_repair_skips_outside_files_named_by_the_index(repo, monkeypatch, capsys):
    from carta.embed import repair
    client = MagicMock()
    monkeypatch.setattr(repair, "make_client", lambda **k: client)
    monkeypatch.setattr(repair, "scan_corpus_integrity", lambda *a, **k: {
        "affected_files": ["../outside/x.md", 7], "stuck_stale": []})
    monkeypatch.setattr(repair, "run_embed_file",
                        lambda *a, **k: pytest.fail("embedded an outside file"))
    out = repair.run_repair(repo, dict(CFG), verbose=False)
    assert out["affected"] == 0
    client.delete.assert_not_called()
    assert capsys.readouterr().err.count("Warning: skipped") == 2


@pytest.mark.parametrize("current", ["../outside/x.md", 7, ["a"]])
def test_other_sidecar_readers_ignore_outside_sources(repo, opened, current):
    from carta import status
    from carta.audit import audit
    from carta.embed.flags import list_flagged
    from carta.scanner import scanner
    _sidecar(repo, "docs/x.md", current_path=current, status="embedded", file_hash="0" * 64,
             priority="high", sidecar_id="i")
    assert status._gather_corpus(repo)["changed"] == 0
    assert audit._build_sidecar_registry(repo, CFG) == {}
    assert audit.detect_missing_source_sidecars(repo, CFG, {}) == []
    assert list(scanner._iter_sidecar_files(repo, CFG)) == []
    assert list_flagged(repo) == []
    _assert_only_inside(repo, [], opened)


def test_scan_and_audit_do_not_ask_for_files_embed_refuses(repo):
    from carta.audit import audit
    from carta.scanner import scanner
    ref = repo / "docs" / "reference"
    ref.mkdir()
    (repo.parent / "outside" / "x.pdf").write_bytes(b"%PDF-1.4\n")
    (ref / "link.pdf").symlink_to(repo.parent / "outside" / "x.pdf")
    (ref / "ok.pdf").write_bytes(b"%PDF-1.4\n")
    assert [i["doc"] for i in scanner.check_embed_induction_needed(repo, CFG)] == [
        "docs/reference/ok.pdf"]
    listed = str(audit.detect_disconnected_files(repo, CFG, {}, {}))
    assert "ok.pdf" in listed and "link.pdf" not in listed
