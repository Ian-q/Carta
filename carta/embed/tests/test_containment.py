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
    # Reads only, so a test's own setup writes do not count.
    if (_opened is not None and event == "open" and isinstance(args[0], (str, bytes))
            and args[2] & os.O_ACCMODE == os.O_RDONLY):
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
                                 "docs/a\0b.md",
                                 "docs/../docs/ok.md", ".", 7, True, ["docs/ok.md"], {"a": 1}])
def test_bad_paths(repo, capsys, bad):
    guard = SourceGuard(repo, CFG)
    assert guard.source(bad) is None
    assert guard.source(bad) is None
    assert capsys.readouterr().err.count("Warning") == 1


@pytest.mark.parametrize("ok", ["docs/ok.md", "docs/gone.md", "./docs//ok.md", "docs/a..b.md", "README.md"])
def test_good_paths(repo, capsys, ok):
    assert SourceGuard(repo, CFG).source(ok) == repo / ok
    assert SourceGuard(repo, CFG).source(str(repo / ok)) == repo / ok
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


# --- ".." next to symlinks ---------------------------------------------------

def test_dotdot_after_a_symlink_is_refused(repo, uploads, opened):
    # As text docs/sub/../x.md is docs/x.md; the filesystem goes to outside/x.md.
    (repo.parent / "outside" / "deep").mkdir()
    (repo / "docs" / "sub").symlink_to(repo.parent / "outside" / "deep")
    (repo / "docs" / "x.md").write_text("# In\n\nother-text\n")
    current = "docs/sub/../x.md"
    assert SECRET in (repo / current).read_text()
    opened()  # the read above was this test's
    _opened.clear()
    assert SourceGuard(repo, CFG).source(current) is None
    _sidecar(repo, "docs/q.md", current_path=current)
    orchestrator.run_embed(repo, dict(CFG))
    _assert_only_inside(repo, uploads, opened)


@pytest.mark.parametrize("path", ["docs/../docs/ok.md", "ABS"])
def test_run_embed_file_accepts_dotdot_typed_by_the_user(in_repo, uploads, path):
    path = in_repo / "docs" / ".." / "docs" / "ok.md" if path == "ABS" else path
    assert orchestrator.run_embed_file(path, dict(CFG), force=True)["status"] == "ok"
    sc = in_repo / ".carta/sidecars/docs/ok.md.embed-meta.yaml"
    assert yaml.safe_load(sc.read_text())["current_path"] == "docs/ok.md"


def test_docs_root_with_dotdot_still_embeds(repo, uploads):
    cfg = {**CFG, "docs_root": "docs/../docs/"}
    assert orchestrator.run_embed(repo, cfg)["embedded"] == 1


# --- sidecar fields that become file names, filters or collections -----------

BAD_SLUGS = ["../../../outside/victim", "/ABS", "a/b", "a\\b", "a\0b", ".", "..", "", 7,
             None, ["a"]]


@pytest.fixture
def pdf_repo(in_repo):
    fitz = pytest.importorskip("fitz")
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), "Some plain text on a page. " * 3)
    doc.save(str(in_repo / "docs" / "a.pdf"))
    doc.close()
    (in_repo / ".carta" / "checkpoints").mkdir()
    (in_repo.parent / "outside" / "victim.json").write_text("{}")
    return in_repo


def _slug(repo, slug):
    return str(repo.parent / "outside" / "victim") if slug == "/ABS" else slug


@pytest.mark.parametrize("two_pass", [True, False])
@pytest.mark.parametrize("status", ["pending", "embedded", "file"])
@pytest.mark.parametrize("slug", BAD_SLUGS)
def test_a_bad_slug_names_no_file(pdf_repo, uploads, opened, monkeypatch, slug, status, two_pass):
    from carta.embed import file_embed
    from carta.embed.induct import slug_for_path
    used = []
    real = file_embed._vision_checkpoint_path
    monkeypatch.setattr(file_embed, "_vision_checkpoint_path",
                        lambda root, s: used.append(s) or real(root, s))
    monkeypatch.setattr("carta.vision.router.extract_image_descriptions_intelligent",
                        lambda *a, **k: [])
    cfg = {**CFG, "embed": {"status_file": False, "two_pass_visual": two_pass}}
    _sidecar(pdf_repo, "docs/a.pdf", current_path="docs/a.pdf", slug=_slug(pdf_repo, slug),
             status="pending" if status == "file" else status, file_hash="0" * 64)
    if status == "file":
        orchestrator.run_embed_file("docs/a.pdf", cfg)
    else:
        assert orchestrator.run_embed(pdf_repo, cfg)["errors"] == []
    assert set(used) == {slug_for_path(Path("docs/a.pdf"))}
    _assert_only_inside(pdf_repo, uploads, opened)
    assert (pdf_repo.parent / "outside" / "victim.json").read_text() == "{}"


@pytest.mark.parametrize("slug", ["a", "Data Sheet v1.2 (rev B)", "..hidden", "a..b", "\u00fcber"])
def test_existing_slugs_keep_their_checkpoint(pdf_repo, uploads, slug):
    from carta.embed import file_embed
    cp = file_embed._vision_checkpoint_path(pdf_repo, slug)
    assert cp == pdf_repo / ".carta" / "checkpoints" / f"{slug}.json"
    cp.write_text("{}")
    _sidecar(pdf_repo, "docs/a.pdf", current_path="docs/a.pdf", slug=slug)
    orchestrator.run_embed(pdf_repo, dict(CFG))
    assert not cp.exists()  # found and cleared on completion


def test_checkpoint_path_must_resolve_inside_its_folder(pdf_repo):
    from carta.embed.file_embed import _vision_checkpoint_path
    out = pdf_repo.parent / "outside"
    folder = pdf_repo / ".carta" / "checkpoints"
    for slug in ("../x", "../../../outside/victim", str(out / "victim"), "a\0b"):
        assert _vision_checkpoint_path(pdf_repo, slug) is None
    (folder / "link.json").symlink_to(out / "victim.json")
    assert _vision_checkpoint_path(pdf_repo, "link") is None
    folder.rename(pdf_repo / "old")
    folder.symlink_to(out)
    assert _vision_checkpoint_path(pdf_repo, "victim") is None


def test_companion_is_written_only_in_its_folder(repo, capsys):
    from carta.embed.tabular import write_companion
    out = repo.parent / "outside"
    base = repo / ".carta" / "companions"
    assert write_companion(repo, Path("docs/a.csv"), "x") == base / "docs" / "a.csv.md"
    before = sorted(out.iterdir())
    assert write_companion(repo, Path("../../../outside/new/a.csv"), "x") is None
    assert write_companion(repo, Path("../a.csv"), "x") is None
    (base / "sub").symlink_to(out)
    assert write_companion(repo, Path("sub/a.csv"), "x") is None
    assert write_companion(repo, Path("sub/new/a.csv"), "x") is None
    (base / "docs" / "b.csv.md").symlink_to(out / "x.md")
    assert write_companion(repo, Path("docs/b.csv"), "x") is None
    (base / "docs" / "c.csv.md").symlink_to(out / "created.md")  # dangling
    assert write_companion(repo, Path("docs/c.csv"), "x") is None
    base.rename(repo / "old")
    base.symlink_to(out)
    assert write_companion(repo, Path("docs/a.csv"), "x") is None
    assert sorted(out.iterdir()) == before and SECRET in (out / "x.md").read_text()
    assert capsys.readouterr().err.count("Warning") == 7


def test_run_embed_file_filters_by_the_file_not_the_sidecar(in_repo, uploads, monkeypatch):
    seen = []
    monkeypatch.setattr("carta.embed.sidecar_updates.mark_sidecar_stale",
                        lambda client, coll, rel, now, **k: seen.append((coll, rel)))
    _sidecar(in_repo, "docs/ok.md", current_path="docs/other.md", doc_type=["x"],
             status="embedded", file_hash="0" * 64)
    orchestrator.run_embed_file("docs/ok.md", dict(CFG), force=True)
    assert seen == [("acme_doc", "docs/ok.md")]


def test_run_embed_uses_repo_relative_names(repo, uploads, monkeypatch):
    seen = []
    monkeypatch.setattr("carta.embed.sidecar_updates.mark_sidecar_stale",
                        lambda client, coll, rel, now, **k: seen.append((coll, rel)))
    _sidecar(repo, "docs/ok.md", current_path=str(repo / "docs" / "ok.md"), doc_type={"a": 1},
             status="embedded", file_hash="0" * 64)
    assert orchestrator.run_embed(repo, dict(CFG))["reembedded"] == 1
    assert seen == [("acme_doc", "docs/ok.md")]


def test_visual_drain_gets_checked_fields(repo, capsys):
    (repo / "docs" / "ok.pdf").write_bytes(b"%PDF-1.4\n")
    sc = {"current_path": str(repo / "docs/ok.pdf"), "slug": "../x", "visual_pending": [1]}
    kept = visual_drain._skip_missing_sources(repo, [(repo / "s", sc)], {"files_missing": []}, CFG)
    assert kept[0][1]["current_path"] == "docs/ok.pdf" and "/" not in kept[0][1]["slug"]


@pytest.mark.parametrize("text", ["7", "[]", "status: [a]\ncurrent_path: docs/ok.md",
                                  "status: {a: 1}\ncurrent_path: docs/ok.md"])
def test_odd_sidecars_do_not_stop_a_run(repo, uploads, text):
    p = _sidecar(repo, "docs/odd.md")
    p.write_text(text)
    assert orchestrator.run_embed(repo, dict(CFG))["embedded"] == 1


def test_related_docs_outside_the_repo_are_reported_without_a_look(repo, monkeypatch):
    from carta.scanner import scanner
    looked = []
    real = Path.exists
    monkeypatch.setattr(Path, "exists", lambda self, **k: looked.append(str(self)) or real(self, **k))
    sc = repo / ".carta" / "sidecars" / "docs" / "ok.md.embed-meta.yaml"
    data = {"related_docs": ["../outside/x.md", "/etc/hosts", 7, "docs/../docs/ok.md", "docs/no.md"]}
    issues = scanner.check_sidecar_broken_related(sc, data, repo)
    assert [i["related_file"] for i in issues] == ["../outside/x.md", "/etc/hosts", 7, "docs/no.md"]
    assert not [p for p in looked if "outside/x.md" in p or p.startswith("/etc")]


def test_enrichment_does_not_hash_an_outside_source(repo, opened):
    from carta.embed.enrichment import record_enrichment
    (repo / "docs" / "x.md").symlink_to(repo.parent / "outside" / "x.md")
    record_enrichment(repo, Path("docs/x.md"), Path(".carta/companions/docs/x.md.extraction.md"))
    _assert_only_inside(repo, [], opened)


# --- what a link inside the repository leads to -------------------------------

LINK_TARGETS = [".git/config", ".GIT/config", "sub/.git/config", ".carta/config.yaml",
                "private/x.md", "docs/settings.env", "docs/.env"]


@pytest.fixture
def links(repo):
    """docs/link<n>.md -> each target, all holding SECRET; the targets are inside the repo."""
    for n, target in enumerate(LINK_TARGETS):
        path = repo / target
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(SECRET)
        (repo / "docs" / f"link{n}.md").symlink_to(path)
    (repo / "docs" / "fine.md").symlink_to(repo / "docs" / "ok.md")
    return [f"docs/link{n}.md" for n in range(len(LINK_TARGETS))]


LINK_CFG = {**CFG, "excluded_paths": ["private/"]}


@pytest.mark.parametrize("status", [None, "pending", "embedded"])
def test_run_embed_checks_the_target_of_a_link(repo, links, uploads, opened, capsys, status):
    for link in links if status else []:
        _sidecar(repo, link, current_path=link, status=status, file_hash="0" * 64)
    summary = orchestrator.run_embed(repo, dict(LINK_CFG))
    assert summary["embedded"] == 2 and summary["errors"] == []  # ok.md and fine.md
    assert uploads and not [t for t in uploads if SECRET in t]
    read = opened()
    assert not [t for t in LINK_TARGETS if t != ".carta/config.yaml"
                and os.path.realpath(repo / t) in read]
    err = capsys.readouterr().err
    assert all(err.count(link) == 1 for link in links)


def test_run_embed_file_checks_the_target_of_a_link(in_repo, links, uploads):
    for link in links:
        for path in (link, in_repo / link):
            with pytest.raises(containment.OutsideRepoError):
                orchestrator.run_embed_file(path, dict(LINK_CFG), force=True)
    assert uploads == []


@pytest.mark.parametrize("current", [".git/config", ".git/x.md", "docs/.git/x.md", ".carta/x.md",
                                     ".carta/companions/.carta/x.md", ".env", "docs/keys.txt"])
def test_a_sidecar_cannot_name_these_directly(repo, uploads, opened, current):
    path = repo / current
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SECRET)
    _sidecar(repo, "docs/q.md", current_path=current)
    _sidecar(repo, current, current_path=current, status="embedded", file_hash="0" * 64)
    assert orchestrator.run_embed(repo, dict(CFG))["embedded"] == 1
    assert os.path.realpath(path) not in opened()
    assert not [t for t in uploads if SECRET in t]


def test_companions_are_sources(repo):
    assert SourceGuard(repo, CFG).problem(".carta/companions/docs/a.pdf.extraction.md") is None


def test_links_in_an_external_docs_folder_follow_the_same_rules(tmp_path, uploads):
    vault, repo = tmp_path / "vault", tmp_path / "repo"
    (vault / ".git").mkdir(parents=True)
    (vault / "private").mkdir()
    repo.mkdir()
    for name in ("a.md", ".git/config", "private/x.md"):
        (vault / name).write_text(f"# A\n\n{'vault-text' if name == 'a.md' else SECRET}\n")
    (vault / "one.md").symlink_to(vault / ".git" / "config")
    (vault / "two.md").symlink_to(vault / "private" / "x.md")
    (repo / "docs").symlink_to(vault)
    assert orchestrator.run_embed(repo, dict(LINK_CFG))["embedded"] == 1
    assert uploads and not [t for t in uploads if SECRET in t]


def test_docs_folder_linked_inside_the_repo_keeps_its_name(repo):
    # content/ is excluded under its own name, but it is the docs folder.
    (repo / "content").mkdir()
    (repo / "content" / "a.md").write_text("x")
    (repo / "manual").symlink_to(repo / "content")
    cfg = {**CFG, "docs_root": "manual", "excluded_paths": ["content/"]}
    assert SourceGuard(repo, cfg).problem("manual/a.md") is None


@pytest.mark.parametrize("where", ["root", "home", "above-home", "parent", "grandparent"])
def test_docs_root_link_to_a_whole_home_or_disk_is_refused(repo, uploads, opened, monkeypatch,
                                                           capsys, where):
    home = repo.parent / "users" / "me"
    home.mkdir(parents=True)
    (home / "x.md").write_text(SECRET)
    monkeypatch.setenv("HOME", str(home))
    target = {"root": Path("/"), "home": home, "above-home": home.parent, "parent": repo.parent,
              "grandparent": repo.parent.parent}[where]
    (repo / "all").symlink_to(target)
    cfg = {**CFG, "docs_root": "all/"}
    monkeypatch.setattr(orchestrator, "_iter_inductable_files",
                        lambda *a, **k: pytest.fail("walked the folder"))
    summary = orchestrator.run_embed(repo, cfg)
    assert summary["embedded"] == 0 and uploads == []
    assert os.path.realpath(target) in summary["errors"][0]
    why = SourceGuard(repo, cfg).problem(f"all/{(home / 'x.md').relative_to(target)}")
    assert os.path.realpath(target) in why
    assert SourceGuard(repo, cfg).problem("docs/ok.md") is None
    assert os.path.realpath(home / "x.md") not in opened()


def test_docs_root_may_be_the_repo_or_a_folder_in_home(repo, monkeypatch):
    monkeypatch.setenv("HOME", str(repo.parent))
    assert containment.docs_root_problem(repo, ".") is None
    (repo / "manual").symlink_to(repo.parent / "outside")
    assert containment.docs_root_problem(repo, "manual") is None
    monkeypatch.setenv("HOME", str(repo))  # a repository that is the home directory
    assert containment.docs_root_problem(repo, ".") is None


# --- exclusions apply to the path itself --------------------------------------

@pytest.mark.parametrize("status", ["pending", "embedded"])
def test_a_sidecar_cannot_name_an_excluded_file(repo, uploads, opened, capsys, status):
    (repo / "private").mkdir()
    (repo / "private" / "x.md").write_text(SECRET)
    _sidecar(repo, "private/x.md", current_path="private/x.md", status=status,
             file_hash="0" * 64)
    assert orchestrator.run_embed(repo, dict(LINK_CFG))["embedded"] == 1
    assert os.path.realpath(repo / "private" / "x.md") not in opened()
    assert not [t for t in uploads if SECRET in t]
    assert "excluded" in capsys.readouterr().err


def test_only_the_command_line_may_embed_an_excluded_file(in_repo, uploads, monkeypatch, capsys):
    from carta import cli
    from carta.mcp import server
    (in_repo / "private").mkdir()
    (in_repo / "private" / "x.md").write_text("# P\n\nprivate-text\n")
    config = in_repo / ".carta" / "config.yaml"
    config.write_text(yaml.safe_dump(LINK_CFG))
    with pytest.raises(containment.OutsideRepoError, match="excluded"):
        orchestrator.run_embed_file("private/x.md", dict(LINK_CFG))
    monkeypatch.setattr(server, "find_config", lambda: config)
    assert server.carta_embed(scope="file", path="private/x.md")["error"] == "invalid_request"
    assert uploads == []
    monkeypatch.chdir(in_repo)
    monkeypatch.setenv("CARTA_HOME", str(in_repo.parent / "home"))
    monkeypatch.setattr(sys, "argv", ["carta", "embed", "private/x.md"])
    try:
        cli.main()
    except SystemExit as e:
        assert not e.code
    assert any("private-text" in t for t in uploads), capsys.readouterr()


def test_typed_does_not_cover_links_or_internal_files(repo, links):
    guard = SourceGuard(repo, LINK_CFG)
    assert guard.problem("private/x.md") and guard.problem("private/x.md", typed=True) is None
    assert guard.problem("docs/settings.env", typed=True) is None
    for path in [*links, ".git/config", ".carta/config.yaml", "../outside/x.md"]:
        assert guard.problem(path, typed=True), path


def test_a_companion_follows_the_exclusion_of_its_source(repo):
    guard = SourceGuard(repo, {**CFG, "excluded_paths": [".carta/", "private/"]})
    assert guard.problem(".carta/companions/docs/a.pdf.extraction.md") is None
    assert guard.problem(".carta/companions/private/a.pdf.extraction.md")


# --- one folder, several paths --------------------------------------------------

def _case_variant(path):
    """``path`` with its last part in the other letter case, where that is the same file."""
    other = path.with_name(path.name.swapcase())
    if not (other.exists() and os.path.samefile(other, path)):
        pytest.skip("this filesystem tells letter case apart")
    return other


def _data_volume(path):
    """``path`` below the macOS data volume, where that is the same file."""
    other = Path("/System/Volumes/Data" + os.path.realpath(path))
    if not (other.exists() and os.path.samefile(other, path)):
        pytest.skip("no macOS data volume alias for this path")
    return other


ALIASES = pytest.mark.parametrize("alias", [_case_variant, _data_volume])


@ALIASES
@pytest.mark.parametrize("which", ["home", "above-home", "repo-parent"])
def test_docs_root_breadth_sees_through_aliases(repo, uploads, opened, monkeypatch, alias, which):
    home = repo.parent / "users" / "me"
    home.mkdir(parents=True)
    (home / "x.md").write_text(SECRET)
    monkeypatch.setenv("HOME", str(home))
    target = alias({"home": home, "above-home": home.parent, "repo-parent": repo.parent}[which])
    (repo / "all").symlink_to(target)
    cfg = {**CFG, "docs_root": "all"}
    summary = orchestrator.run_embed(repo, cfg)
    assert "too broad" in summary["errors"][0] and str(target) in summary["errors"][0]
    assert uploads == [] and os.path.realpath(home / "x.md") not in opened()
    # The other way round: the home directory is the one given by its alias.
    monkeypatch.setenv("HOME", str(alias(home)))
    (repo / "all").unlink()
    (repo / "all").symlink_to(home)
    assert containment.docs_root_problem(repo, "all")


@pytest.mark.parametrize("target", ["/System/Volumes/Data", "/System/Volumes",
                                    "/System/Volumes/Data/Users"])
def test_docs_root_may_not_be_the_data_volume(repo, monkeypatch, target):
    import pwd
    home = pwd.getpwuid(os.getuid()).pw_dir  # the real one: it is below /Users
    if not Path("/System/Volumes/Data" + home).exists() or not home.startswith("/Users/"):
        pytest.skip("not macOS, or the home directory is elsewhere")
    monkeypatch.setenv("HOME", home)
    (repo / "all").symlink_to(target)
    assert "too broad" in containment.docs_root_problem(repo, "all")


@ALIASES
def test_an_alias_of_a_repo_folder_is_that_folder(repo, links, alias):
    # Reached as an outside path, .git is still this repository's .git.
    (repo / "git").symlink_to(alias(repo / ".git"))
    (repo / ".git" / "x.md").write_text(SECRET)
    (repo / "docs" / "p.md").symlink_to(alias(repo / "private") / "x.md")
    assert "git's" in SourceGuard(repo, {**CFG, "docs_root": "git"}).problem("git/x.md")
    assert "excluded" in SourceGuard(repo, LINK_CFG).problem("docs/p.md")
    (repo / "docs" / "same.md").symlink_to(alias(repo) / "docs" / "ok.md")
    assert SourceGuard(repo, LINK_CFG).problem("docs/same.md") is None


def test_an_excluded_folder_in_another_letter_case_is_excluded(repo, links):
    _case_variant(repo / "private")
    assert "excluded" in SourceGuard(repo, LINK_CFG).problem("PRIVATE/x.md")
    # A folder that is really spelled that way is not the excluded one.
    (repo / "docs" / "Private").mkdir()
    (repo / "docs" / "Private" / "a.md").write_text("x")
    assert SourceGuard(repo, LINK_CFG).problem("docs/Private/a.md") is None


def test_what_cannot_be_checked_is_refused(repo, monkeypatch):
    (repo / "manual").symlink_to(repo.parent / "outside")
    (repo / "gone").symlink_to(repo.parent / "nowhere")
    assert "does not exist" in containment.docs_root_problem(repo, "gone")
    real = os.stat

    def stat(path, *a, **k):
        if "outside" in Path(os.fspath(path)).name:
            raise PermissionError(13, "no")
        return real(path, *a, **k)

    monkeypatch.setattr(containment.os, "stat", stat)
    assert "cannot be checked" in containment.docs_root_problem(repo, "manual")
    assert SourceGuard(repo, {**CFG, "docs_root": "manual"}).problem("manual/x.md")
