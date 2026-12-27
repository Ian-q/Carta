"""Audit, sidecar hygiene and dead-end embed states, against a corpus the real
embed pipeline wrote (#219, #220, #221).

Sidecars and points come from ``run_embed`` / ``run_embed_file`` into an in-memory
Qdrant; only the embedding call is faked. Hand-built sidecars are how the audit
could require a ``sidecar_id`` nothing writes and still pass its tests.
"""
import hashlib
import os
from pathlib import Path

import pytest
import yaml
from qdrant_client import QdrantClient

import carta.embed.orchestrator as orchestrator
from carta.audit.audit import run_audit
from carta.embed.embed import VECTOR_DIM
from carta.embed.induct import read_sidecar, sidecar_path

COMPANION = ".carta/companions/docs/panel.csv.extraction.md"


def _vec(text: str) -> list[float]:
    h = hashlib.md5(text.encode()).digest()
    return [float(b) + 1.0 for b in h] * (VECTOR_DIM // 16)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class Corpus:
    def __init__(self, repo: Path, client: QdrantClient, cfg: dict):
        self.repo, self.client, self.cfg = repo, client, cfg

    def embed(self) -> dict:
        return orchestrator.run_embed(self.repo, self.cfg)

    def embed_file(self, rel: str) -> dict:
        return orchestrator.run_embed_file(self.repo / rel, self.cfg, force=True)

    def sidecar(self, rel: str) -> Path:
        return sidecar_path(self.repo / rel, self.repo)

    def data(self, rel: str) -> dict:
        return read_sidecar(self.sidecar(rel))

    def edit(self, rel: str, **changes) -> None:
        self.sidecar(rel).write_text(yaml.safe_dump({**self.data(rel), **changes}))

    def points(self, rel: str, kind: str = "doc") -> int:
        coll = f"{self.cfg['project_name']}_{kind}"
        if not self.client.collection_exists(coll):
            return 0
        pts, _ = self.client.scroll(coll, limit=1000)
        return sum(1 for p in pts if p.payload.get("file_path") == rel)

    def audit(self) -> dict:
        return run_audit(self.cfg, self.repo)

    def categories(self) -> dict:
        return self.audit()["summary"]["by_category"]


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    repo = tmp_path / "acme"
    cfg_path = _write(repo / ".carta" / "config.yaml", "project_name: acme\n")
    cfg = {
        "project_name": "acme", "qdrant_url": "http://unused", "docs_root": "docs/",
        "excluded_paths": [],
        "embed": {"ollama_url": "http://unused", "ollama_model": "m",
                  "embedding_workers": 1, "status_file": False,
                  "chunking": {"max_tokens": 60, "overlap_fraction": 0.0}},
    }
    client = QdrantClient(":memory:")
    monkeypatch.setattr("carta.embed.embed.get_embedding", lambda text, **kw: _vec(text))
    monkeypatch.setattr(orchestrator, "find_config", lambda: cfg_path)
    for mod in ("carta.embed.orchestrator", "carta.embed.repair", "carta.audit.audit"):
        monkeypatch.setattr(f"{mod}.make_client", lambda **kw: client)
    _write(repo / "docs" / "pump.md", "# Pump\n\n" + "The pump runs at rated flow. " * 40)
    _write(repo / "docs" / "valve.md", "# Valve\n\nThe valve is normally closed.\n")
    _write(repo / "docs" / "quirks" / "gauge.md",
           "---\ndoc_type: quirk\n---\n\n# Gauge\n\nThe gauge sticks when cold.\n")
    c = Corpus(repo, client, cfg)
    c.embed()
    assert c.points("docs/pump.md") > 1 and c.points("docs/quirks/gauge.md", "notes") == 1
    return c


# ---------------------------------------------------------------------------
# #219: audit matches sidecars and points by source path
# ---------------------------------------------------------------------------

class TestAuditOnPipelineSidecars:
    def test_healthy_corpus_has_no_findings(self, corpus):
        assert corpus.audit()["issues"] == []

    def test_touched_but_unchanged_file_is_not_stale(self, corpus):
        os.utime(corpus.repo / "docs/valve.md", (2e9, 2e9))
        assert corpus.audit()["issues"] == []

    def test_changed_file_is_stale_and_mismatched(self, corpus):
        f = _write(corpus.repo / "docs/valve.md", "# Valve\n\nNow normally open.\n")
        os.utime(f, (2e9, 2e9))
        issues = corpus.audit()["issues"]
        assert {i["category"] for i in issues} == {"stale_sidecars", "hash_mismatches"}
        assert {i["file_path"] for i in issues} == {"docs/valve.md"}

    def test_lost_points_are_a_count_mismatch(self, corpus):
        corpus.client.delete_collection("acme_notes")
        [issue] = corpus.audit()["issues"]
        assert issue["category"] == "qdrant_sidecar_mismatches"
        assert issue["file_path"] == "docs/quirks/gauge.md"
        assert (issue["recorded_chunk_count"], issue["actual_chunk_count"]) == (1, 0)

    def test_missing_sidecar_and_orphan_are_told_apart(self, corpus):
        for rel in ("docs/pump.md", "docs/valve.md"):
            corpus.sidecar(rel).unlink()
        (corpus.repo / "docs/pump.md").unlink()
        found = {i["category"]: i for i in corpus.audit()["issues"]}
        assert set(found) == {"orphaned_chunks", "missing_sidecars"}
        assert found["orphaned_chunks"]["file_path"] == "docs/pump.md"
        assert found["orphaned_chunks"]["chunk_count"] == corpus.points("docs/pump.md")
        assert found["missing_sidecars"]["file_path"] == "docs/valve.md"

    def test_failed_scroll_is_an_error_not_a_pile_of_mismatches(self, corpus, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("connection reset")
        monkeypatch.setattr(corpus.client, "scroll", boom)
        result = corpus.audit()
        assert result["issues"] == [] and "connection reset" in result["summary"]["error"]


def test_partial_reembed_flags_the_previous_generation_stale(corpus, monkeypatch):
    """A partial upsert keeps the old points; they must be marked stale. The flag
    matched on sidecar_id, so it never was."""
    calls = []

    def flaky(text, **kw):
        calls.append(text)
        if len(calls) == 2:
            raise RuntimeError("ollama hiccup")
        return _vec(text)

    monkeypatch.setattr("carta.embed.embed.get_embedding", flaky)
    _write(corpus.repo / "docs/pump.md", "# Pump\n\n" + "The pump now runs at half flow. " * 40)
    corpus.embed_file("docs/pump.md")
    assert corpus.data("docs/pump.md")["status"] == "partial"
    pts, _ = corpus.client.scroll("acme_doc", limit=1000)
    by_gen = {}
    for p in pts:
        if p.payload["file_path"] == "docs/pump.md":
            by_gen.setdefault(p.payload["doc_generation"], set()).add(p.payload.get("status"))
        else:
            assert p.payload.get("status") != "stale"
    assert len(by_gen) == 2
    assert by_gen[min(by_gen)] == {"stale"} and "stale" not in by_gen[max(by_gen)]


# ---------------------------------------------------------------------------
# #220: a companion note's sidecar is not nested junk
# ---------------------------------------------------------------------------

@pytest.fixture
def with_companion(corpus):
    """A spreadsheet plus an enrichment note for it under .carta/companions/."""
    _write(corpus.repo / "docs/panel.csv", "part,note\nfuse,spare in the drawer\n")
    corpus.embed()
    _write(corpus.repo / COMPANION, "# Panel\n\nThe panel feeds two pumps.\n")
    corpus.embed_file(COMPANION)
    assert corpus.sidecar(COMPANION).is_file()
    return corpus


def _nested_copy(corpus, *parts) -> Path:
    """A worktree's sidecar tree swept in under this one, companion sidecar included."""
    sc = corpus.repo.joinpath(".carta", "sidecars", *parts, ".carta", "sidecars",
                              COMPANION + ".embed-meta.yaml")
    return _write(sc, corpus.sidecar(COMPANION).read_text())


class TestCompanionSidecars:
    def test_walk_keeps_it_and_drops_nested_copies(self, with_companion):
        from carta.embed.induct import iter_canonical_sidecars
        from carta.embed.sidecar_walk import find_junk_sidecars, iter_sidecar_files
        c = with_companion
        nested = {
            _nested_copy(c, ".worktrees", "feature-x"),
            _nested_copy(c),
            _nested_copy(c, ".carta", "companions", "docs"),
            _write(c.repo / ".carta/sidecars/.carta/notes/x.md.embed-meta.yaml", "slug: x\n"),
        }
        own = c.sidecar(COMPANION)
        walked = list(iter_sidecar_files(c.repo))
        assert own in walked and not nested & set(walked)
        assert [p for p, d in iter_canonical_sidecars(c.repo)
                if d["current_path"] == COMPANION] == [own]
        assert set(find_junk_sidecars(c.repo)["nested"]) == nested

    def test_doctor_fix_leaves_it_in_place(self, with_companion):
        from carta.cli import _doctor_sidecar_hygiene
        c = with_companion
        nested = _nested_copy(c, ".worktrees", "feature-x")
        out = _doctor_sidecar_hygiene(c.repo, fix=True, quiet=True)
        assert (out["nested_junk"], out["orphaned"]) == (1, 0)
        assert not nested.exists() and c.sidecar(COMPANION).is_file()

    def test_edited_companion_is_reembedded_and_none_is_inducted(self, with_companion):
        c = with_companion
        # The spreadsheet's own transparency note has no sidecar and must not gain one.
        plain = ".carta/companions/docs/panel.csv.md"
        assert (c.repo / plain).is_file()
        _write(c.repo / COMPANION, "# Panel\n\nThe panel feeds three pumps.\n")
        c.cfg["docs_root"] = "."
        assert c.embed()["reembedded"] == 1
        assert c.data(COMPANION)["generation"] == 2
        assert not c.sidecar(plain).exists() and c.points(plain) == 0

    def test_audit_integrity_and_status_accept_it(self, with_companion):
        from carta.embed.integrity import scan_corpus_integrity
        from carta.status import _gather_corpus
        c = with_companion
        assert c.audit()["issues"] == []
        report = scan_corpus_integrity(c.cfg, c.repo, client=c.client)
        assert report["affected_files"] == []
        assert _gather_corpus(c.repo)["done"] == 5

    def test_legacy_named_companion_sidecar_is_renamed(self, with_companion):
        from carta.embed.induct import legacy_sidecar_rel
        from carta.embed.sidecar_names import migrate_sidecar_names
        c = with_companion
        new = c.sidecar(COMPANION)
        old = c.repo / ".carta/sidecars" / legacy_sidecar_rel(Path(COMPANION))
        new.rename(old)
        assert migrate_sidecar_names(c.repo)["renamed"] == [(old, new)]

    def test_export_and_import_carry_it_but_not_nested_copies(self, with_companion, tmp_path):
        import shutil
        from carta.share import _copy_sidecars_non_destructive, _ignore_junk_sidecars
        c = with_companion
        _nested_copy(c, ".worktrees", "feature-x")
        _nested_copy(c)
        root = c.repo / ".carta" / "sidecars"
        own = c.sidecar(COMPANION).relative_to(root)
        shutil.copytree(root, tmp_path / "staged", ignore=_ignore_junk_sidecars(root))
        _copy_sidecars_non_destructive(root, tmp_path / "imported", rename_legacy=True)
        for dest in ("staged", "imported"):
            found = [p.relative_to(tmp_path / dest) for p in (tmp_path / dest).rglob("*.yaml")
                     if ".carta" in p.parts[len(tmp_path.parts):]]
            assert found == [own]


# ---------------------------------------------------------------------------
# #221: states no command could clear
# ---------------------------------------------------------------------------

def _scan(c) -> dict:
    from carta.embed.integrity import scan_corpus_integrity
    return scan_corpus_integrity(c.cfg, c.repo, client=c.client)


def _repair(c) -> dict:
    from carta.embed.repair import run_repair
    return run_repair(c.repo, c.cfg, verbose=False)


def _purge(c, confirm=lambda n_files, n_points: True) -> dict:
    from carta.embed.repair import purge_orphaned_points
    return purge_orphaned_points(c.repo, c.cfg, confirm=confirm)


def _forget(c, rel: str) -> None:
    """Delete a doc and its sidecar; its points stay behind."""
    c.sidecar(rel).unlink()
    (c.repo / rel).unlink()


class TestPendingEmbed:
    def test_status_counts_it_and_embed_clears_it(self, corpus):
        from carta.scanner.scanner import check_embed_induction_needed
        from carta.status import _gather_corpus
        _write(corpus.repo / "docs/reference/motor.md", "# Motor\n\nThree phase.\n")
        corpus.embed()
        corpus.edit("docs/valve.md", status="pending_embed")
        counts = _gather_corpus(corpus.repo)
        assert (counts["pending"], counts["other"]) == (1, 0)
        assert corpus.embed()["embedded"] == 1
        assert corpus.data("docs/valve.md")["status"] == "embedded"
        assert check_embed_induction_needed(corpus.repo, corpus.cfg) == []

    @pytest.mark.parametrize("status", ["embed_failed", "partial"])
    def test_unfinished_files_count_as_pending(self, corpus, status):
        from carta.status import _gather_corpus
        corpus.edit("docs/valve.md", status=status)
        assert _gather_corpus(corpus.repo)["pending"] == 1

    def test_unknown_status_is_not_all_done(self, corpus):
        from carta.status import format_other, gather_project_status
        corpus.edit("docs/valve.md", status="dropped")
        snap = gather_project_status(corpus.repo, name="acme", qdrant_url="http://unused")
        line = format_other(snap, color=False)
        assert "1 other" in line and "all done" not in line


class TestRepairClearsMismatches:
    def test_missing_source(self, corpus):
        """The purge left the sidecar's chunk_count, so the mismatch never cleared."""
        text = (corpus.repo / "docs/pump.md").read_text()
        (corpus.repo / "docs/pump.md").unlink()
        corpus.edit("docs/pump.md", chunk_count=99)
        assert "docs/pump.md" in _scan(corpus)["count_mismatches"]
        assert _repair(corpus)["purged_only"] == 1
        assert _scan(corpus)["count_mismatches"] == {}
        assert corpus.points("docs/pump.md") == 0
        # The file comes back (another branch): plain embed indexes it again.
        _write(corpus.repo / "docs/pump.md", text)
        corpus.embed()
        assert corpus.points("docs/pump.md") == corpus.data("docs/pump.md")["chunk_count"] > 0

    def test_missing_note_is_purged_from_the_notes_collection(self, corpus):
        rel = "docs/quirks/gauge.md"
        (corpus.repo / rel).unlink()
        corpus.edit(rel, chunk_count=99)
        _repair(corpus)
        assert corpus.points(rel, "notes") == 0 and _scan(corpus)["count_mismatches"] == {}

    @pytest.fixture
    def drawing(self, corpus):
        import fitz
        from qdrant_client.models import Distance, VectorParams
        pdf = corpus.repo / "docs/drawing.pdf"
        doc = fitz.open()
        for i in range(3):
            doc.new_page().insert_text((72, 72), f"Sheet {i}: the pump runs at rated flow. " * 3)
        doc.save(str(pdf))
        doc.close()
        corpus.embed()
        corpus.edit("docs/drawing.pdf", visual_pending=[], visual_done=[])  # record lost
        corpus.client.create_collection(
            "acme_visual", vectors_config=VectorParams(size=2, distance=Distance.COSINE))

        def plant(*pages):
            from qdrant_client.models import PointStruct
            corpus.client.upsert("acme_visual", points=[
                PointStruct(id=i + 1, vector=[1.0, 0.0], payload={
                    "file_path": "docs/drawing.pdf", **({"page_num": p} if p else {})})
                for i, p in enumerate(pages)])
            assert "docs/drawing.pdf" in _scan(corpus)["visual_count_mismatches"]
        return plant

    def test_visual_points_with_no_recorded_pages_are_requeued(self, corpus, drawing):
        drawing(2, 7)   # page 7 no longer exists: draining it could only fail
        assert _repair(corpus)["visual_requeued"] == 1
        assert corpus.data("docs/drawing.pdf")["visual_pending"] == [2]
        assert corpus.points("docs/drawing.pdf", "visual") == 2   # the drain sweeps, not this

    def test_visual_points_without_page_numbers_requeue_every_page(self, corpus, drawing):
        drawing(None)
        assert _repair(corpus)["visual_requeued"] == 1
        assert corpus.data("docs/drawing.pdf")["visual_pending"] == [1, 2, 3]

    def test_visual_points_only_for_pages_past_the_end_are_removed(self, corpus, drawing):
        drawing(7)
        assert _repair(corpus)["visual_purged"] == 1
        assert _scan(corpus)["visual_count_mismatches"] == {}

    def test_unreadable_source_is_reported_not_guessed(self, corpus, drawing, capsys):
        drawing(None)
        (corpus.repo / "docs/drawing.pdf").write_text("not a pdf")
        _repair(corpus)
        assert "docs/drawing.pdf" in capsys.readouterr().out
        assert corpus.points("docs/drawing.pdf", "visual") == 1


class TestOrphanedTextPoints:
    def test_only_the_explicit_purge_removes_them(self, corpus):
        from carta.cli import _doctor_sidecar_hygiene
        n = corpus.points("docs/pump.md")
        for rel in ("docs/pump.md", "docs/quirks/gauge.md"):
            _forget(corpus, rel)
        expected = {"docs/pump.md": {"acme_doc": n}, "docs/quirks/gauge.md": {"acme_notes": 1}}
        corpus.embed()
        _doctor_sidecar_hygiene(corpus.repo, fix=True, quiet=True)
        _repair(corpus)
        assert _scan(corpus)["orphaned_text_files"] == expected
        assert corpus.categories() == {"orphaned_chunks": 2}

        asked = []
        assert _purge(corpus, lambda f, p: asked.append((f, p)))["points"] == 0
        assert asked == [(2, n + 1)] and corpus.points("docs/pump.md") == n

        assert _purge(corpus) == {"files": 2, "points": n + 1, "failed": 0}
        assert _scan(corpus)["orphaned_text_files"] == {} and corpus.audit()["issues"] == []
        assert corpus.points("docs/valve.md") == 1

    def test_repair_leaves_one_that_also_has_an_empty_chunk(self, corpus):
        pts, _ = corpus.client.scroll("acme_doc", limit=1000)
        pid = next(p.id for p in pts if p.payload["file_path"] == "docs/pump.md")
        corpus.client.set_payload("acme_doc", {"text": ""}, points=[pid])
        n = corpus.points("docs/pump.md")
        assert "docs/pump.md" in _scan(corpus)["partial_empty_files"]
        _forget(corpus, "docs/pump.md")
        _repair(corpus)
        assert corpus.points("docs/pump.md") == n

    def test_a_sidecar_or_a_source_is_enough_to_keep_them(self, corpus):
        corpus.sidecar("docs/pump.md").unlink()
        (corpus.repo / "docs/valve.md").unlink()
        corpus.sidecar("docs/quirks/gauge.md").write_text("a: [unclosed")
        (corpus.repo / "docs/quirks/gauge.md").unlink()
        assert _scan(corpus)["orphaned_text_files"] == {}
        assert _purge(corpus)["points"] == 0

    def test_companion_points_are_not_orphans(self, with_companion):
        c = with_companion
        c.sidecar(COMPANION).unlink()     # what doctor --fix used to do
        assert c.points(COMPANION) == 1
        assert _scan(c)["orphaned_text_files"] == {}

    def _assert_left_alone(self, c, rel):
        n = c.points(rel)
        report = _scan(c)
        assert report["orphaned_text_files"] == {} and report["affected_files"] == []
        assert report["other_checkout_files"] == {rel: {"acme_doc": n}}
        _repair(c)
        assert _purge(c)["points"] == 0 and c.points(rel) == n > 0
        audit = c.audit()
        assert audit["issues"] == [] and audit["summary"]["other_checkout_files"] == 1

    def test_doc_of_another_worktree_is_left_alone(self, corpus, tmp_path):
        """Worktrees share the collection: a doc that exists only on another branch
        has points here but neither source nor sidecar."""
        import subprocess

        def git(*args):
            subprocess.run(["git", "-C", str(corpus.repo), *args], check=True,
                           capture_output=True)
        git("init", "-q")
        git("add", "docs")
        git("commit", "-qm", "docs")
        git("worktree", "add", "-q", str(tmp_path / "wt"), "-b", "feature-x")
        _forget(corpus, "docs/pump.md")
        self._assert_left_alone(corpus, "docs/pump.md")

    def test_doc_of_a_registered_clone_is_left_alone(self, corpus, tmp_path):
        from carta.registry import register_project
        clone = tmp_path / "clone"
        _write(clone / ".carta/config.yaml", "project_name: acme\n")
        _write(clone / "docs/pump.md", "# Pump\n")
        register_project(clone, "acme", "http://unused")
        _forget(corpus, "docs/pump.md")
        self._assert_left_alone(corpus, "docs/pump.md")

    def test_unlistable_worktrees_mean_no_purge(self, corpus):
        """A git checkout whose worktrees cannot be listed: unsure, so leave them."""
        _write(corpus.repo / ".git", "gitdir: /nonexistent\n")
        _forget(corpus, "docs/pump.md")
        self._assert_left_alone(corpus, "docs/pump.md")

    def test_visual_points_of_another_checkout_survive_repair(self, corpus, tmp_path):
        from qdrant_client.models import Distance, PointStruct, VectorParams
        from carta.registry import register_project
        clone = tmp_path / "clone"
        _write(clone / ".carta/config.yaml", "project_name: acme\n")
        _write(clone / "docs/b.pdf", "%PDF")
        register_project(clone, "acme", "http://unused")
        corpus.client.create_collection(
            "acme_visual", vectors_config=VectorParams(size=2, distance=Distance.COSINE))
        corpus.client.upsert("acme_visual", points=[
            PointStruct(id=1, vector=[1.0, 0.0], payload={"file_path": rel, "page_num": 1})
            if i == 0 else
            PointStruct(id=2, vector=[1.0, 0.0], payload={"file_path": rel, "page_num": 1})
            for i, rel in enumerate(["docs/b.pdf", "docs/gone.pdf"])])
        assert _scan(corpus)["orphaned_visual_files"] == ["docs/gone.pdf"]
        _repair(corpus)
        assert corpus.points("docs/b.pdf", "visual") == 1
        assert corpus.points("docs/gone.pdf", "visual") == 0


def test_doctor_reports_orphans_with_the_command_that_clears_them(
        corpus, monkeypatch, capsys):
    import carta.cli as cli
    from unittest.mock import MagicMock
    from carta.config import DEFAULTS, _deep_merge
    n = corpus.points("docs/pump.md")
    _forget(corpus, "docs/pump.md")
    checker = MagicMock()
    checker.return_value.run.return_value = MagicMock(
        fixable_failures=[], can_proceed=lambda: True)
    monkeypatch.setattr("carta.install.preflight.PreflightChecker", checker)
    monkeypatch.setattr(cli, "find_config", lambda *a: corpus.repo / ".carta/config.yaml")
    monkeypatch.setattr("carta.config.load_config",
                        lambda p: _deep_merge(DEFAULTS, corpus.cfg))
    monkeypatch.setattr("carta.embed.integrity.make_client", lambda **kw: corpus.client)
    with pytest.raises(SystemExit):
        cli.cmd_doctor(cli.build_parser().parse_args(["doctor", "--fix", "--yes", "--no-probe"]))
    out = capsys.readouterr().out
    assert f"1 deleted file(s) still searchable ({n} text point(s)" in out
    assert "docs/pump.md" in out and "carta embed --purge-orphans" in out
    assert corpus.points("docs/pump.md") == n


class TestPurgeOrphansCommand:
    @pytest.fixture
    def run(self, corpus, monkeypatch, capsys):
        import carta.cli as cli
        from carta.config import DEFAULTS, _deep_merge
        monkeypatch.setattr(cli, "find_config", lambda *a: corpus.repo / ".carta/config.yaml")
        monkeypatch.setattr("carta.config.load_config",
                            lambda p: _deep_merge(DEFAULTS, corpus.cfg))
        monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
        monkeypatch.setattr("signal.signal", lambda *a: None)

        def _run(*argv):
            args = cli.build_parser().parse_args(["embed", *argv])
            with pytest.raises(SystemExit) as e:
                cli.cmd_embed(args)
            (corpus.repo / ".carta/embed.lock").unlink(missing_ok=True)
            return e.value.code, capsys.readouterr().out
        return _run

    def test_lists_and_refuses_without_a_terminal_or_yes(self, corpus, run):
        _forget(corpus, "docs/pump.md")
        code, out = run("--purge-orphans")
        assert code == 1 and "docs/pump.md" in out and "--yes" in out
        assert corpus.points("docs/pump.md") > 0

    def test_yes_purges(self, corpus, run):
        _forget(corpus, "docs/pump.md")
        code, out = run("--purge-orphans", "--yes")
        assert code == 0 and "docs/pump.md" in out
        assert corpus.points("docs/pump.md") == 0
        assert run("--purge-orphans", "--yes")[0] == 0
