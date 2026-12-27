"""Settings, symlinks and index values cannot move Carta's reads and writes out of the repo.

``test_containment.py`` covers sources; this file covers what Carta writes, the page
images it reads back, CLAUDE.md, and the folders `carta scan` and the graph walk.
"""
import base64
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from carta.embed import containment
from carta.embed.containment import (
    UnsafeWriteError, page_image_dir, read_page_png, require_writable, write_problem,
)

SECRET = "outside-text"
PNG = b"\x89PNG\r\n\x1a\nDATA"
CFG = {"project_name": "acme", "qdrant_url": "http://localhost:6333", "docs_root": "docs/",
       "modules": {"doc_audit": True, "doc_embed": True, "doc_search": True},
       "embed": {"status_file": False}}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "ok.md").write_text("# Ok\n\ninside-text\n")
    (root / ".carta").mkdir()
    (root / ".carta" / "config.yaml").write_text(yaml.safe_dump(CFG))
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "x.md").write_text(f"---\nid: x\n---\n# X\n\n{SECRET}\n")
    monkeypatch.chdir(root)
    monkeypatch.setenv("CARTA_HOME", str(tmp_path / "carta-home"))
    return root


@pytest.fixture
def unchanged(repo):
    """The outside folder must look the same after the test."""
    out = repo.parent / "outside"

    def look():
        return {p.relative_to(out): p.read_bytes() if p.is_file() else None
                for p in sorted(out.rglob("*"))}

    before = []
    yield lambda: before.append(look())
    assert before and look() == before[0]


def _config(repo, **changes):
    (repo / ".carta" / "config.yaml").write_text(yaml.safe_dump({**CFG, **changes}))


# --- the check ----------------------------------------------------------------

def test_where_carta_may_write(repo):
    out = repo.parent / "outside"
    for ok in ("audit-report.json", ".carta/x.json", ".carta/new/x.json", "docs/notes/a.md",
               repo / "docs" / "b.md"):
        assert write_problem(repo, ok) is None, ok
    (repo / ".carta" / "a.json").symlink_to(out / "new.json")
    (repo / ".carta" / "b").symlink_to(out)
    (repo / ".carta" / "c.json").symlink_to(repo / "README.md")
    (repo / "d").symlink_to(out)
    (repo / "g").symlink_to(repo / ".git")
    for bad in ("../x", out / "x.md", ".carta/a.json", ".carta/b/x", ".carta/c.json", "d/x",
                ".git/hooks/pre-push", ".GIT/config", "g/config", "a\0b", 7):
        assert write_problem(repo, bad), bad
    with pytest.raises(UnsafeWriteError):
        require_writable(repo, "../x")


def test_a_linked_carta_folder_keeps_working(repo):
    state = repo.parent / "state"
    (repo / ".carta").rename(state)
    (repo / ".carta").symlink_to(state)
    assert write_problem(repo, ".carta/sidecars/docs/ok.md.embed-meta.yaml") is None
    (state / "sidecars").symlink_to(repo.parent / "outside")
    assert write_problem(repo, ".carta/sidecars/docs/ok.md.embed-meta.yaml")


def test_a_linked_docs_folder_may_hold_notes(repo):
    (repo / "manual").symlink_to(repo.parent / "outside")
    assert write_problem(repo, "manual/notes/a.md")
    assert write_problem(repo, "manual/notes/a.md", {"docs_root": "manual"}) is None
    assert write_problem(repo, "manual/.git/config", {"docs_root": "manual"})


# --- page images ----------------------------------------------------------------

def _image(repo, rel=".carta/visual_cache/a/page_0001.png", data=PNG):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return rel


def test_only_png_files_in_the_image_folder_are_read(repo):
    out = repo.parent / "outside"
    good = _image(repo)
    assert read_page_png(repo, {}, good) == PNG
    assert read_page_png(repo, {}, str(repo / good)) == PNG
    (out / "x.png").write_bytes(PNG)
    (repo / ".carta/visual_cache/link.png").symlink_to(out / "x.png")
    (repo / ".carta/visual_cache/dir").symlink_to(out)
    bad = [_image(repo, "docs/shot.png"), _image(repo, ".carta/visual_cache/t.png", b"text"),
           _image(repo, ".carta/visual_cache/e.png", b""), ".carta/config.yaml",
           "../outside/x.png", str(out / "x.png"), ".carta/visual_cache/link.png",
           ".carta/visual_cache/dir/x.png", ".carta/visual_cache/../../../outside/x.png",
           ".carta/visual_cache", ".carta/visual_cache/none.png", "a\0b", 7, ["a"], ""]
    for path in bad:
        assert read_page_png(repo, {}, path) is None, path


def test_mcp_search_attaches_only_carta_page_images(repo, monkeypatch):
    from carta.mcp import server
    config = repo / ".carta" / "config.yaml"
    monkeypatch.setattr(server, "find_config", lambda: config)
    paths = [_image(repo), "../outside/x.md", ".carta/config.yaml", 7]
    monkeypatch.setattr(server, "run_search", lambda *a, **k: [
        {"score": 1.0, "source": "docs/a.pdf", "excerpt": "", "type": "visual", "page": 1,
         "section_heading": "", "png_path": p} for p in paths])
    out = server.carta_search("q")
    assert [r.get("image_b64") for r in out] == [base64.b64encode(PNG).decode(), None, None, None]


def test_focus_does_not_read_a_linked_or_fake_cache_image(repo):
    from carta.search.focus import render_page_png
    pdf = repo / "docs" / "a.pdf"
    _image(repo)
    assert render_page_png(pdf, 1, repo, {}) == PNG
    _image(repo, data=SECRET.encode())
    assert render_page_png(pdf, 1, repo, {}) is None  # and there is no PDF to render
    (repo.parent / "outside" / "p.png").write_bytes(PNG)
    os.unlink(repo / ".carta/visual_cache/a/page_0001.png")
    (repo / ".carta/visual_cache/a/page_0001.png").symlink_to(repo.parent / "outside/p.png")
    assert render_page_png(pdf, 1, repo, {}) is None
    outside = {"colpali_sidecar_path": str(repo.parent / "outside")}
    (repo.parent / "outside" / "a").mkdir()
    (repo.parent / "outside" / "a" / "page_0001.png").write_bytes(PNG)
    assert render_page_png(pdf, 1, repo, outside) is None


def test_focus_still_renders_when_the_cache_cannot_be_used(repo):
    from carta.search.focus import render_page_png
    fitz = pytest.importorskip("fitz")
    doc = fitz.open()
    doc.new_page()
    doc.save(str(repo / "docs" / "a.pdf"))
    (repo / ".carta" / "visual_cache").symlink_to(repo.parent / "outside")
    assert render_page_png(repo / "docs" / "a.pdf", 1, repo, {}).startswith(b"\x89PNG")


@pytest.mark.parametrize("setting", ["../outside", "ABS", "linked"])
def test_image_folder_outside_falls_back_to_the_default(repo, capsys, setting):
    out = repo.parent / "outside"
    (repo / "linked").symlink_to(out)
    raw = str(out) if setting == "ABS" else setting
    for _ in range(2):
        assert page_image_dir(repo, {"colpali_sidecar_path": raw}) == repo / ".carta/visual_cache"
    assert capsys.readouterr().err.count("colpali_sidecar_path") == 1
    assert page_image_dir(repo, {"colpali_sidecar_path": "pics"}) == repo / "pics"
    (repo / ".carta" / "visual_cache").symlink_to(out)
    with pytest.raises(UnsafeWriteError):
        page_image_dir(repo, {})


def test_page_images_do_not_follow_links_in_the_cache(repo, unchanged):
    from carta.embed.colpali import ColPaliEmbedder
    out = repo.parent / "outside"
    (out / "page_0001.png").write_bytes(b"theirs")
    unchanged()
    embedder = SimpleNamespace(cache_dir=repo / ".carta" / "visual_cache")
    embedder.cache_dir.mkdir()
    (embedder.cache_dir / "a").symlink_to(out)
    (embedder.cache_dir / "b").mkdir()
    (embedder.cache_dir / "b" / "page_0001.png").symlink_to(out / "page_0001.png")
    for name in ("a.pdf", "b.pdf"):
        with pytest.raises(UnsafeWriteError):
            ColPaliEmbedder.save_page_cache(embedder, Path(name), 1, PNG)
    assert ColPaliEmbedder.save_page_cache(embedder, Path("c.pdf"), 1, PNG).read_bytes() == PNG


# --- files under .carta -----------------------------------------------------------

@pytest.fixture
def no_index(monkeypatch):
    from carta.embed import orchestrator
    sent = []
    monkeypatch.setattr("carta.embed.file_embed.upsert_chunks",
                        lambda chunks, cfg, **k: sent.extend(c["text"] for c in chunks)
                        or len(chunks))
    monkeypatch.setattr(orchestrator, "make_client", lambda **k: MagicMock())
    monkeypatch.setattr(orchestrator, "ensure_collection", lambda *a, **k: None)
    return sent


def test_embed_stops_when_the_sidecar_folder_leads_outside(repo, no_index, unchanged):
    from carta.embed.orchestrator import run_embed, run_embed_file
    unchanged()
    (repo / ".carta" / "sidecars").symlink_to(repo.parent / "outside")
    summary = run_embed(repo, dict(CFG))
    assert summary["embedded"] == 0 and "outside" in summary["errors"][0]
    with pytest.raises(UnsafeWriteError):
        run_embed_file("docs/ok.md", dict(CFG))
    assert no_index == []


def test_embed_goes_on_past_one_linked_sidecar_folder(repo, no_index, unchanged, capsys):
    from carta.embed.orchestrator import run_embed
    unchanged()
    (repo / "docs" / "sub").mkdir()
    (repo / "docs" / "sub" / "b.md").write_text("# B\n\nother-text\n")
    (repo / ".carta" / "sidecars" / "docs").mkdir(parents=True)
    (repo / ".carta" / "sidecars" / "docs" / "sub").symlink_to(repo.parent / "outside")
    assert run_embed(repo, dict(CFG))["embedded"] == 1
    assert "docs/sub/b.md" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["embed-status.json", "embed-status.json.tmp"])
def test_status_file_does_not_follow_links(repo, no_index, unchanged, name):
    from carta.embed.orchestrator import run_embed
    unchanged()
    (repo / ".carta" / name).symlink_to(repo.parent / "outside" / "x.md")
    assert run_embed(repo, {**CFG, "embed": {"status_file": True}})["embedded"] == 1


def test_quarantine_and_migration_stay_inside(repo, unchanged):
    from carta.embed.sidecar_updates import migrate_sidecars
    from carta.embed.sidecar_walk import quarantine_sidecars
    unchanged()
    out = repo.parent / "outside"
    old = repo / "docs" / "ok.embed-meta.yaml"
    old.write_text("slug: ok\nstatus: pending\n")
    (repo / ".carta" / "sidecars").mkdir()
    (repo / ".carta" / "sidecars" / "docs").symlink_to(out)
    assert migrate_sidecars(repo, cfg=dict(CFG)) == 0 and old.exists()
    sc = repo / ".carta" / "sidecars" / "~$a.xlsx.embed-meta.yaml"
    sc.write_text("slug: a\n")
    (repo / ".carta" / "quarantine").symlink_to(out)
    with pytest.raises(UnsafeWriteError):
        quarantine_sidecars(repo, [sc])
    assert sc.exists()


def _cli(monkeypatch, *argv):
    from carta import cli
    monkeypatch.setattr(sys, "argv", ["carta", *argv])
    try:
        cli.main()
    except SystemExit as e:
        return e.code or 0
    return 0


def test_reports_do_not_follow_links(repo, monkeypatch, unchanged, capsys):
    unchanged()
    target = repo.parent / "outside" / "x.md"
    (repo / ".carta" / "scan-results.json").symlink_to(target)
    (repo / "audit-report.json").symlink_to(target)
    monkeypatch.setattr("carta.audit.audit.run_audit",
                        lambda *a, **k: {"summary": {"total_issues": 0, "by_category": {}}})
    assert _cli(monkeypatch, "scan") == 1
    assert _cli(monkeypatch, "audit") != 0
    assert "outside this" in capsys.readouterr().err


def test_audit_output_typed_by_the_user_may_be_anywhere(repo, monkeypatch):
    monkeypatch.setattr("carta.audit.audit.run_audit",
                        lambda *a, **k: {"summary": {"total_issues": 0, "by_category": {}}})
    dest = repo.parent / "outside" / "report.json"
    assert _cli(monkeypatch, "audit", "--output", str(dest)) == 0
    assert json.loads(dest.read_text())["summary"]["total_issues"] == 0


def test_focus_page_images_are_saved_inside(repo, monkeypatch, unchanged, capsys):
    unchanged()
    (repo / ".carta" / "cache").symlink_to(repo.parent / "outside")
    monkeypatch.setattr("carta.search.focus.run_focus", lambda *a, **k: [
        {"score": 1.0, "source": "docs/a.pdf", "page": 1, "section_heading": "", "excerpt": "e",
         "image_b64": base64.b64encode(PNG).decode()}])
    assert _cli(monkeypatch, "focus", "words", "--source", "docs/a.pdf") == 0
    assert "not saved" in capsys.readouterr().err


def test_init_update_cache_and_doctor_stay_inside(repo, unchanged):
    from carta.hook.health import WRAPPER_NAME, check_wrapper
    from carta.install import bootstrap
    from carta.update.checker import CACHE_FILENAME, _write_cache
    unchanged()
    target = repo.parent / "outside" / "x.md"
    config = repo / ".carta" / "config.yaml"
    config.unlink()
    config.symlink_to(target)
    with pytest.raises(UnsafeWriteError):
        bootstrap._write_config(repo / ".carta", "acme", "http://localhost:6333", {})
    (repo / ".carta" / "hooks").mkdir()
    (repo / ".carta" / "hooks" / WRAPPER_NAME).symlink_to(target)
    with pytest.raises(UnsafeWriteError):
        bootstrap._register_hooks(repo)
    item = check_wrapper(repo)
    if getattr(item, "fix", None):
        with pytest.raises(UnsafeWriteError):
            item.fix()
    (repo / ".carta" / CACHE_FILENAME).symlink_to(target)
    _write_cache(repo / ".carta", "1.0", "1.0")


# --- carta remember ----------------------------------------------------------------

@pytest.mark.parametrize("folder", ["../outside", "ABS", "linked", ".git/hooks"])
@pytest.mark.parametrize("note_type,key", [("quirk", "quirks_dir"), ("bug-note", "notes_dir")])
def test_notes_are_written_inside(repo, no_index, unchanged, folder, note_type, key):
    from carta.memory.capture import capture_note
    unchanged()
    out = repo.parent / "outside"
    (repo / "linked").symlink_to(out)
    cfg = {**CFG, "memory": {key: str(out) if folder == "ABS" else folder}}
    with pytest.raises(ValueError, match="note not written"):
        capture_note(cfg, repo, "a note", note_type=note_type)
    assert no_index == [] and not (repo / ".git").exists()


def test_a_note_does_not_follow_a_dangling_link(repo, no_index, unchanged):
    from datetime import date
    from carta.memory.capture import capture_note
    unchanged()
    (repo / "docs" / "quirks").mkdir()
    (repo / "docs" / "quirks" / f"{date.today().isoformat()}-a-note.md").symlink_to(
        repo.parent / "outside" / "new.md")
    with pytest.raises(UnsafeWriteError):
        capture_note(dict(CFG), repo, "a note", note_type="quirk")


# --- CLAUDE.md ------------------------------------------------------------------------

@pytest.fixture
def judged(monkeypatch):
    from carta.hook import claude_md
    seen = []

    def scan(repo_root, cfg, docs, **k):
        seen.extend(d.text for d in docs)
        return SimpleNamespace(findings=[], judge_calls=0, judge_errors=0, skipped_overflow=0)

    monkeypatch.setattr(claude_md, "run_stale_scan", scan)
    return seen


def test_claude_md_leading_elsewhere_is_not_read(repo, judged, capsys):
    from carta import cli
    from carta.hook import claude_md
    (repo / ".git").mkdir()
    (repo / ".git" / "config").write_text(SECRET)
    for target in (repo.parent / "outside" / "x.md", repo / ".git" / "config",
                   repo / ".carta" / "config.yaml"):
        (repo / "CLAUDE.md").unlink(missing_ok=True)
        (repo / "CLAUDE.md").symlink_to(target)
        out = claude_md.scan_claude_md(repo, dict(CFG))
        assert out["scanned"] is False and "not read" in out["reason"]
        with pytest.raises(containment.OutsideRepoError):
            claude_md.record_sync(repo, "2026-01-01T00:00:00+00:00")
        cli._maybe_claude_md_nudge(SimpleNamespace(scanned=2), {}, repo)
    assert judged == [] and capsys.readouterr().err == ""


@pytest.mark.parametrize("target", ["AGENTS.md", "docs/AGENTS.md", ".claude/CLAUDE.md", None])
def test_claude_md_linked_inside_the_repo_is_read(repo, judged, capsys, target):
    from carta import cli
    from carta.hook import claude_md
    _config(repo, excluded_paths=[".claude/"])
    path = repo / (target or "CLAUDE.md")
    path.parent.mkdir(exist_ok=True)
    path.write_text("# Rules\n\nrules-text\n")
    if target:
        (repo / "CLAUDE.md").symlink_to(target)
    assert claude_md.scan_claude_md(repo, dict(CFG))["scanned"] is True
    assert "rules-text" in "".join(judged)
    cli._maybe_claude_md_nudge(SimpleNamespace(scanned=2), {}, repo)
    assert "claude-md-sync" in capsys.readouterr().err


def test_stale_scan_reads_a_link_as_git_stores_it(repo):
    """The git hook takes text from git objects, where a link is only its target's name."""
    import subprocess
    from carta.hook.stale_scan import collect_staged
    (repo / "docs" / "link.md").symlink_to(repo.parent / "outside" / "x.md")
    for args in (["init", "-q"], ["add", "docs"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    texts = {d.path: d.text for d in collect_staged(repo, dict(CFG))}
    assert SECRET not in texts["docs/link.md"] and "inside-text" in texts["docs/ok.md"]


# --- docs_root in scan, search --hops and the graph -------------------------------------

@pytest.fixture
def parsed(monkeypatch):
    from carta.scanner import scanner
    from carta.search import graph
    seen = []
    real = scanner.parse_frontmatter

    def parse(path):
        seen.append(os.path.realpath(path))
        return real(path)

    monkeypatch.setattr(scanner, "parse_frontmatter", parse)
    monkeypatch.setattr(graph, "parse_frontmatter", parse)
    return seen


@pytest.mark.parametrize("docs_root", ["../outside", "ABS", "home"])
def test_scan_and_graph_do_not_walk_a_refused_docs_root(repo, monkeypatch, parsed, capsys,
                                                        docs_root):
    from carta.audit.audit import detect_disconnected_files
    from carta.scanner.scanner import run_scan
    from carta.search.graph import build_doc_index, build_related_graph
    out = repo.parent / "outside"
    monkeypatch.setenv("HOME", str(out))
    (repo / "home").symlink_to(out)
    raw = str(out) if docs_root == "ABS" else docs_root
    cfg = {**CFG, "docs_root": raw}
    result = run_scan(repo, cfg)
    assert result["stats"]["docs_scanned"] == 0
    assert "docs_root" in capsys.readouterr().err
    build_related_graph(repo, repo / raw)
    build_doc_index(repo, repo / raw)
    detect_disconnected_files(repo, cfg, {}, {})
    assert not [p for p in parsed if p.startswith(os.path.realpath(out))]


def test_scan_and_graph_follow_a_linked_docs_folder(repo, parsed):
    from carta.scanner.scanner import run_scan
    from carta.search.graph import build_doc_index
    (repo / "manual").symlink_to(repo.parent / "outside")
    assert run_scan(repo, {**CFG, "docs_root": "manual/"})["stats"]["docs_scanned"] == 1
    assert build_doc_index(repo, repo / "manual")["x"] == "manual/x.md"


def test_related_entries_outside_are_broken_without_a_look(repo, monkeypatch):
    from carta.scanner.scanner import check_broken_related
    looked = []
    real = Path.exists
    monkeypatch.setattr(Path, "exists",
                        lambda self, **k: looked.append(str(self)) or real(self, **k))
    issues = check_broken_related(repo / "docs/ok.md", {
        "related": ["../outside/x.md", str(repo.parent / "outside/x.md"), "docs/ok.md"]}, repo)
    assert len(issues) == 2
    assert not [p for p in looked if p.endswith("outside/x.md")]


def test_transcripts_are_listed_only_inside(repo):
    from carta.scanner.scanner import check_embed_transcript_unprocessed
    out = repo.parent / "outside"
    for name in ("transcripts", "inputs"):
        (out / name).mkdir()
        (repo / "docs" / "audio" / name).mkdir(parents=True)
    (out / "transcripts" / "private.txt").write_text("x")
    (repo / "docs" / "audio" / "transcripts" / "a.txt").write_text("x")
    assert len(check_embed_transcript_unprocessed(repo, dict(CFG))) == 1
    cfg = {**CFG, "embed": {"audio_path": "../outside"}}
    assert check_embed_transcript_unprocessed(repo, cfg) == []


# --- every reader, on a repository full of links -------------------------------------

_opened: list | None = None


def _audit(event, args):
    if (_opened is not None and event == "open" and isinstance(args[0], (str, bytes))
            and args[2] & os.O_ACCMODE == os.O_RDONLY):
        _opened.append(os.path.realpath(os.fsdecode(args[0])))


sys.addaudithook(_audit)


@pytest.fixture
def linked_repo(repo, monkeypatch):
    """Links to outside files wherever Carta looks for documents, and a sidecar naming one."""
    global _opened
    out = repo.parent / "outside"
    text = f"---\nid: x\nlast_reviewed: 2020-01-01\n---\n# X\n\n{SECRET}\n"
    for folder in ("docs", "docs/reference", "docs/audio/inputs", "docs/audio/transcripts", "."):
        (repo / folder).mkdir(parents=True, exist_ok=True)
        for ext in ("md", "pdf", "csv", "xlsx", "txt", "mp3"):
            (out / f"f.{ext}").write_text(text)
            (repo / folder / f"link.{ext}").symlink_to(out / f"f.{ext}")
    (repo / "docs" / "dir").symlink_to(out)
    side = repo / ".carta" / "sidecars" / "docs"
    side.mkdir(parents=True)
    for name in ("link.md", "link.pdf"):
        (side / f"{name}.embed-meta.yaml").write_text(yaml.safe_dump({
            "slug": "link", "status": "embedded", "current_path": f"docs/{name}",
            "file_mtime": 1.0, "file_hash": "0", "chunk_count": 1, "visual_pending": [1]}))
    _opened = []
    yield repo
    _opened = None


def _outside_reads(repo):
    out = os.path.realpath(repo.parent / "outside")
    return [p for p in _opened if p.startswith(out + os.sep)]


def test_scan_neither_reads_nor_sends_linked_files(linked_repo, monkeypatch):
    from carta.scanner import scanner
    sent = []
    monkeypatch.setattr(scanner, "QdrantClient", lambda **k: MagicMock())
    monkeypatch.setattr(scanner, "get_embedding", lambda text, **k: sent.append(text) or [0.0])
    result = scanner.run_scan(linked_repo, dict(CFG))
    assert result["stats"]["docs_scanned"] == 1
    assert "inside-text" in "".join(sent) and SECRET not in "".join(sent)
    assert _outside_reads(linked_repo) == []


def test_graph_audit_and_embed_do_not_read_linked_files(linked_repo, no_index):
    from carta.audit import audit
    from carta.embed.orchestrator import run_embed
    from carta.search.graph import build_doc_index, build_related_graph
    root = linked_repo
    assert "x" not in build_doc_index(root)
    assert "docs/link.md" not in build_related_graph(root, use_cache=False)
    registry = audit._build_sidecar_registry(root, dict(CFG))
    audit.detect_stale_sidecars(root, dict(CFG), registry)
    audit.detect_disconnected_files(root, dict(CFG), registry, {})
    run_embed(root, dict(CFG))
    assert _outside_reads(root) == []
    assert SECRET not in "".join(no_index)


def test_the_graph_keeps_excluded_docs_and_in_repo_links(repo):
    from carta.search.graph import build_doc_index
    _config(repo, excluded_paths=["docs/old/"])
    (repo / "docs" / "old").mkdir()
    (repo / "docs" / "old" / "past.md").write_text("# Past\n")
    (repo / "docs" / "alias.md").symlink_to("ok.md")
    index = build_doc_index(repo)
    assert index["past"] == "docs/old/past.md" and index["alias"] == "docs/alias.md"


def test_related_entries_resolve_only_inside(repo):
    from carta.search.graph import resolve_entry
    assert resolve_entry("docs/ok.md", {}, repo) == "docs/ok.md"
    assert resolve_entry(str(repo.parent / "outside" / "x.md"), {}, repo) is None


@pytest.mark.parametrize("source", ["docs/link.pdf", "../outside/f.pdf", "ABS", "docs/dir/f.pdf"])
def test_focus_gives_no_image_for_a_refused_source(repo, monkeypatch, source):
    from carta.mcp import server
    from carta.search import focus
    fitz = pytest.importorskip("fitz")
    doc = fitz.open()
    doc.new_page()
    out = repo.parent / "outside"
    doc.save(str(out / "f.pdf"))
    doc.save(str(repo / "docs" / "good.pdf"))
    (repo / "docs" / "link.pdf").symlink_to(out / "f.pdf")
    (repo / "docs" / "dir").symlink_to(out)
    monkeypatch.setattr(focus, "make_client", lambda **k: MagicMock())
    monkeypatch.setattr(focus, "_embed_query_or_raise", lambda *a: [0.0])
    monkeypatch.setattr(focus, "collection_is_hybrid", lambda *a: False)
    monkeypatch.setattr(focus, "_rrf_merge_collections", lambda *a, **k: [
        {"type": "visual", "page": 1, "score": 1.0, "source": "s", "excerpt": "",
         "section_heading": ""}])
    monkeypatch.setattr(server, "_load_cfg", lambda: dict(CFG))
    rendered = []
    real = fitz.open
    monkeypatch.setattr(fitz, "open", lambda *a, **k: rendered.append(a) or real(*a, **k))
    source = str(out / "f.pdf") if source == "ABS" else source
    assert "image_b64" not in focus.run_focus(source, dict(CFG), query="q")[0]
    assert "image_b64" not in server.carta_focus(source, "q")[0]
    assert rendered == []
    assert server.carta_focus("docs/good.pdf", "q")[0]["image_b64"]


def test_export_leaves_links_behind(repo):
    from carta.share import _copy_state_tree
    side = repo / ".carta" / "sidecars"
    side.mkdir()
    (side / "a.md.embed-meta.yaml").write_text("slug: a\n")
    (side / "b.md.embed-meta.yaml").symlink_to(repo.parent / "outside" / "x.md")
    (side / "c").symlink_to(repo.parent / "outside")
    dest = repo.parent / "staging"
    _copy_state_tree(side, dest)
    assert [p.name for p in dest.rglob("*")] == ["a.md.embed-meta.yaml"]
