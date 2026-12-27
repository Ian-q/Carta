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
