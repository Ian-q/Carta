"""Audit, sidecar hygiene and dead-end embed states, against a corpus the real
embed pipeline wrote (#219, #220, #221).

Sidecars and points come from ``run_embed`` / ``run_embed_file`` into an in-memory
Qdrant; only the embedding call is faked. Hand-built sidecars are how the audit
could require a ``sidecar_id`` nothing writes and still pass its tests.
"""
import hashlib
import os
import subprocess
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

    def test_folder_case_change_is_not_a_disconnected_file(self, corpus):
        (corpus.repo / "docs/quirks").rename(corpus.repo / "docs/Quirks")
        if not (corpus.repo / "docs/quirks").exists():
            pytest.skip("case-sensitive filesystem")
        assert corpus.audit()["issues"] == []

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


@pytest.mark.parametrize("batch", [False, True])
def test_partial_reembed_flags_the_previous_generation_stale(corpus, monkeypatch, batch):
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
    if batch:
        assert corpus.embed()["partial"] == ["pump.md"]
    else:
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


def _purge(c, confirm=lambda n_files, n_points: True, **kw) -> dict:
    from carta.embed.repair import purge_orphaned_points
    return purge_orphaned_points(c.repo, c.cfg, confirm=confirm, **kw)


def _git(cwd: Path, *args) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                          text=True).stdout


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", "-A", "docs")
    _git(repo, "add", "-u")  # tracked sidecars
    _git(repo, "commit", "-qm", message)


def _plant_visual(c, *points) -> None:
    """``(file_path, page_num or None)`` points in the _visual collection."""
    from qdrant_client.models import Distance, PointStruct, VectorParams
    c.client.create_collection(
        "acme_visual", vectors_config=VectorParams(size=2, distance=Distance.COSINE))
    c.client.upsert("acme_visual", points=[
        PointStruct(id=i, vector=[1.0, 0.0],
                    payload={"file_path": rel, **({"page_num": page} if page else {})})
        for i, (rel, page) in enumerate(points, 1)])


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
        pdf = corpus.repo / "docs/drawing.pdf"
        doc = fitz.open()
        for i in range(3):
            doc.new_page().insert_text((72, 72), f"Sheet {i}: the pump runs at rated flow. " * 3)
        doc.save(str(pdf))
        doc.close()
        corpus.embed()
        corpus.edit("docs/drawing.pdf", visual_pending=[], visual_done=[])  # record lost

        def plant(*pages):
            _plant_visual(corpus, *(("docs/drawing.pdf", p) for p in pages))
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

    def test_recorded_pages_past_the_end_are_forgotten_with_their_points(self, corpus, drawing):
        corpus.edit("docs/drawing.pdf", visual_done=[7, 8])
        drawing(7)
        assert _repair(corpus)["visual_purged"] == 1
        assert _scan(corpus)["visual_count_mismatches"] == {}
        assert corpus.data("docs/drawing.pdf")["visual_done"] == []

    def test_unreadable_source_is_reported_not_guessed(self, corpus, drawing, capsys):
        drawing(None)
        (corpus.repo / "docs/drawing.pdf").write_text("not a pdf")
        _repair(corpus)
        assert "docs/drawing.pdf" in capsys.readouterr().out
        assert corpus.points("docs/drawing.pdf", "visual") == 1


class _Judged:
    def _assert_left_alone(self, c, rel, reason, unverified=False):
        """Neither --repair nor a confirmed --purge-orphans touches ``rel``."""
        n = c.points(rel)
        report = _scan(c)
        assert report["orphaned_text_files"] == {} and report["affected_files"] == []
        kept = report["missing_kept_files"]
        assert list(kept) == [rel] and reason in kept[rel]["reason"]
        assert kept[rel]["points"] == {"acme_doc": n} and kept[rel]["unverified"] == unverified
        _repair(c)
        assert _purge(c)["points"] == 0 and c.points(rel) == n > 0
        audit = c.audit()
        assert audit["issues"] == [] and audit["summary"]["missing_kept_files"] == 1
        if not unverified:
            assert _purge(c, include_unverified=True)["points"] == 0 and c.points(rel) == n

    def _assert_gone(self, c, rel):
        report = _scan(c)
        assert list(report["orphaned_text_files"]) == [rel] and not report["missing_kept_files"]
        assert _purge(c)["files"] == 1 and c.points(rel) == 0


class TestOrphanedTextPoints(_Judged):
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

    def test_doc_of_another_worktree_is_left_alone(self, corpus, tmp_path):
        """Worktrees share the collection: a doc that exists only on another branch
        has points here but neither source nor sidecar."""
        _git(corpus.repo, "init", "-q")
        _commit(corpus.repo, "docs")
        _git(corpus.repo, "worktree", "add", "-q", str(tmp_path / "wt"), "-b", "feature-x")
        _forget(corpus, "docs/pump.md")
        _commit(corpus.repo, "drop the pump doc")
        self._assert_left_alone(corpus, "docs/pump.md", "another checkout")

    @pytest.mark.parametrize("empty_mount_point", [False, True])
    def test_a_worktree_that_is_not_on_disk_blocks_the_purge(
            self, corpus, tmp_path, capsys, empty_mount_point):
        """An unmounted volume: whether that worktree has the doc cannot be known."""
        import shutil
        wt = tmp_path / "volume" / "wt"
        _git(corpus.repo, "init", "-q")
        _commit(corpus.repo, "docs")
        _git(corpus.repo, "worktree", "add", "-q", str(wt), "-b", "feature-x")
        _forget(corpus, "docs/pump.md")
        _commit(corpus.repo, "drop the pump doc")
        shutil.rmtree(wt)
        if empty_mount_point:
            wt.mkdir()
        self._assert_left_alone(corpus, "docs/pump.md", "git worktree prune")
        assert str(wt) in capsys.readouterr().out
        _git(corpus.repo, "worktree", "prune")
        self._assert_gone(corpus, "docs/pump.md")

    def test_visual_points_survive_repair_while_a_worktree_is_not_on_disk(
            self, corpus, tmp_path):
        import shutil
        _git(corpus.repo, "init", "-q")
        _commit(corpus.repo, "docs")
        _git(corpus.repo, "worktree", "add", "-q", str(tmp_path / "wt"), "-b", "feature-x")
        shutil.rmtree(tmp_path / "wt")
        _plant_visual(corpus, ("docs/sheet.pdf", 1))
        assert _scan(corpus)["orphaned_visual_files"] == []
        _repair(corpus)
        assert corpus.points("docs/sheet.pdf", "visual") == 1

    def test_dead_registry_entries_are_named_but_do_not_block(self, corpus, tmp_path, capsys):
        from carta.registry import register_project
        register_project(tmp_path / "old-clone", "acme", "http://unused")
        register_project(tmp_path / "unrelated", "other", "http://unused")
        _forget(corpus, "docs/pump.md")
        shown = []
        _purge(corpus, lambda *a: shown.append(capsys.readouterr().out) or True)
        assert "old-clone" in shown[0] and "unrelated" not in shown[0]
        assert corpus.points("docs/pump.md") == 0

    def test_doc_of_a_registered_clone_is_left_alone(self, corpus, tmp_path):
        from carta.registry import register_project
        clone = tmp_path / "clone"
        _write(clone / ".carta/config.yaml", "project_name: acme\n")
        _write(clone / "docs/pump.md", "# Pump\n")
        register_project(clone, "acme", "http://unused")
        _forget(corpus, "docs/pump.md")
        self._assert_left_alone(corpus, "docs/pump.md", "another checkout")

    def test_unlistable_worktrees_mean_no_purge(self, corpus):
        """A git checkout whose worktrees cannot be listed: unsure, so leave them."""
        _write(corpus.repo / ".git", "gitdir: /nonexistent\n")
        _forget(corpus, "docs/pump.md")
        self._assert_left_alone(corpus, "docs/pump.md", "could not be listed")

    def test_visual_points_of_another_checkout_survive_repair(self, corpus, tmp_path):
        from carta.registry import register_project
        clone = tmp_path / "clone"
        _write(clone / ".carta/config.yaml", "project_name: acme\n")
        _write(clone / "docs/b.pdf", "%PDF")
        register_project(clone, "acme", "http://unused")
        _plant_visual(corpus, ("docs/b.pdf", 1), ("docs/gone.pdf", 1))
        assert _scan(corpus)["orphaned_visual_files"] == ["docs/gone.pdf"]
        _repair(corpus)
        assert corpus.points("docs/b.pdf", "visual") == 1
        assert corpus.points("docs/gone.pdf", "visual") == 0


class TestGitHistoryDecides(_Judged):
    """In a git repository a missing doc is gone only if this branch deleted it."""

    @pytest.fixture
    def tracked(self, corpus):
        """The corpus committed, sidecars included, on ``main``."""
        _git(corpus.repo, "init", "-q", "-b", "main")
        _git(corpus.repo, "add", "-A", "docs", ".carta/sidecars")
        _git(corpus.repo, "commit", "-qm", "docs")
        return corpus

    def _add_on_branch(self, c, rel, text="# Fan\n\nThe fan is reversible.\n"):
        """Embed and commit ``rel`` with its sidecar on ``feature-x``; return to main."""
        _git(c.repo, "checkout", "-qb", "feature-x")
        _write(c.repo / rel, text)
        c.embed()
        _git(c.repo, "add", "-A", "docs", ".carta/sidecars")
        _git(c.repo, "commit", "-qm", "add a doc")
        _git(c.repo, "checkout", "-q", "main")
        assert not (c.repo / rel).exists() and c.points(rel) > 0

    def test_doc_on_a_branch_not_checked_out_survives(self, tracked):
        self._add_on_branch(tracked, "docs/fan.md")
        self._assert_left_alone(tracked, "docs/fan.md", "another branch")
        _git(tracked.repo, "checkout", "-q", "feature-x")
        assert tracked.audit()["issues"] == []      # still embedded, still searchable

    def test_doc_deleted_here_is_gone_although_old_branches_have_it(self, tracked):
        _git(tracked.repo, "branch", "old")
        _git(tracked.repo, "tag", "v1")
        _forget(tracked, "docs/pump.md")
        _commit(tracked.repo, "drop the pump doc")
        self._assert_gone(tracked, "docs/pump.md")

    def test_doc_added_and_deleted_on_a_merged_branch_is_gone(self, tracked):
        """Plain `git log -- path` simplifies such a side branch away."""
        self._add_on_branch(tracked, "docs/fan.md")
        _git(tracked.repo, "checkout", "-q", "feature-x")
        _forget(tracked, "docs/fan.md")
        _commit(tracked.repo, "drop it again")
        _git(tracked.repo, "checkout", "-q", "main")
        _git(tracked.repo, "merge", "-q", "--no-ff", "-m", "merge", "feature-x")
        self._assert_gone(tracked, "docs/fan.md")

    def test_uncommitted_deletion_is_kept(self, tracked):
        _forget(tracked, "docs/pump.md")
        self._assert_left_alone(tracked, "docs/pump.md", "current commit")

    def test_renamed_doc_old_path_is_gone(self, tracked):
        _git(tracked.repo, "config", "diff.renames", "true")
        tracked.sidecar("docs/pump.md").unlink()
        _git(tracked.repo, "mv", "docs/pump.md", "docs/pump-v2.md")
        _commit(tracked.repo, "rename")
        self._assert_gone(tracked, "docs/pump.md")

    def test_renamed_on_another_branch_keeps_the_new_path(self, tracked):
        _git(tracked.repo, "checkout", "-qb", "feature-x")
        _git(tracked.repo, "mv", "docs/pump.md", "docs/pump-v2.md")
        tracked.embed()
        _commit(tracked.repo, "rename")
        _git(tracked.repo, "checkout", "-qf", "main")
        tracked.sidecar("docs/pump-v2.md").unlink()
        self._assert_left_alone(tracked, "docs/pump-v2.md", "another branch")

    def test_doc_git_never_saw_needs_include_unverified(self, tracked, capsys):
        _write(tracked.repo / "docs/draft.md", "# Draft\n\nNever committed.\n")
        tracked.embed()
        _plant_visual(tracked, ("docs/draft.md", 1))
        _forget(tracked, "docs/draft.md")
        kept = _scan(tracked)["missing_kept_files"]["docs/draft.md"]
        assert kept["unverified"] and "no record" in kept["reason"]
        _repair(tracked)
        assert _purge(tracked)["points"] == 0
        assert "--include-unverified" in capsys.readouterr().out
        assert _purge(tracked, include_unverified=True)["points"] == 2
        assert tracked.points("docs/draft.md") == tracked.points("docs/draft.md", "visual") == 0

    def test_shallow_clone_cannot_tell(self, tracked, tmp_path):
        _forget(tracked, "docs/pump.md")
        _commit(tracked.repo, "drop the pump doc")
        _git(tracked.repo, "commit", "-q", "--allow-empty", "-m", "later")
        _git(tmp_path, "clone", "-q", "--depth", "1", f"file://{tracked.repo}", "shallow")
        shallow = Corpus(tmp_path / "shallow", tracked.client, tracked.cfg)
        self._assert_left_alone(shallow, "docs/pump.md", "shallow", unverified=True)

    @pytest.mark.parametrize("form", ["NFC", "NFD"])
    def test_non_ascii_and_glob_names(self, tracked, form):
        import unicodedata
        rel = unicodedata.normalize(form, "docs/überdruck [v1]*.md")
        self._add_on_branch(tracked, rel)
        self._assert_left_alone(tracked, rel, "another branch")
        _git(tracked.repo, "merge", "-q", "feature-x")
        _forget(tracked, rel)
        _commit(tracked.repo, "drop it")
        self._assert_gone(tracked, rel)

    def test_project_in_a_subdirectory(self, corpus):
        top = corpus.repo.parent
        _git(top, "init", "-q")
        _git(top, "add", "acme/docs")
        _git(top, "commit", "-qm", "docs")
        _forget(corpus, "docs/pump.md")
        self._assert_left_alone(corpus, "docs/pump.md", "current commit")
        _git(top, "commit", "-qam", "drop the pump doc")
        self._assert_gone(corpus, "docs/pump.md")

    def test_history_is_read_with_one_call_however_many_paths(self, tracked, monkeypatch):
        from carta.embed import orphans
        real, logs = orphans._git, []

        def spy(cwd, *args, **kw):
            logs.extend(a for a in args if a == "log")
            return real(cwd, *args, **kw)
        monkeypatch.setattr(orphans, "_git", spy)
        rels = [f"docs/{'x' * 100}-{i}.md" for i in range(20000)]
        gone, kept = orphans.split_missing(tracked.repo, tracked.cfg, rels)
        assert not gone and len(kept) == 20000 and len(logs) == 2   # HEAD, then --all

    def test_git_failure_is_not_proof(self, tracked, monkeypatch):
        from carta.embed import orphans
        _forget(tracked, "docs/pump.md")
        _commit(tracked.repo, "drop the pump doc")
        monkeypatch.setattr(orphans, "_paths_in_history", lambda *a: None)
        self._assert_left_alone(tracked, "docs/pump.md", "could not search", unverified=True)


@pytest.mark.parametrize("restore", ["source", "sidecar"])
def test_a_file_restored_while_the_question_was_open_is_kept(corpus, restore):
    source, sidecar = corpus.repo / "docs/pump.md", corpus.sidecar("docs/pump.md")
    saved = {p: p.read_text() for p in (source, sidecar)}
    n = corpus.points("docs/pump.md")
    _forget(corpus, "docs/pump.md")
    back = source if restore == "source" else sidecar

    def answer(*_):
        back.write_text(saved[back])
        return True
    assert _purge(corpus, answer)["points"] == 0 and corpus.points("docs/pump.md") == n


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
        assert code == 0 and "docs/pump.md" in out and "another machine" in out
        assert corpus.points("docs/pump.md") == 0
        assert run("--purge-orphans", "--yes")[0] == 0
