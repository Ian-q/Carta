"""#152: plain `carta embed` re-embeds files whose content changed since they
were embedded, and sidecars with no recorded file_hash are not invisible."""
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from carta.embed.induct import sidecar_path as get_sidecar_path
from carta.embed.lifecycle import compute_file_hash


def _write_sidecar(repo_root: Path, rel: str, **fields) -> Path:
    sc = get_sidecar_path(repo_root / rel, repo_root)
    sc.parent.mkdir(parents=True, exist_ok=True)
    data = {"slug": Path(rel).stem, "current_path": rel, "status": "embedded"}
    data.update(fields)
    sc.write_text(yaml.dump(data))
    return sc


def _reembed_sources(repo_root):
    """The files run_embed re-embeds as changed: scan_staleness's REEMBED_KINDS."""
    from carta.embed.staleness import REEMBED_KINDS, scan_staleness
    return [e.source for e in scan_staleness(repo_root) if e.kind in REEMBED_KINDS]


def _read(sc: Path) -> dict:
    return yaml.safe_load(sc.read_text())


def _src(repo_root: Path, rel: str, text: str = "# content\n") -> Path:
    p = repo_root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

class TestScanStaleness:
    def test_hash_mismatch_is_changed(self, tmp_path):
        from carta.embed.staleness import scan_staleness, CHANGED
        _src(tmp_path, "docs/a.md")
        _write_sidecar(tmp_path, "docs/a.md", file_hash="0" * 64)
        entries = scan_staleness(tmp_path)
        assert [(e.source.name, e.kind) for e in entries] == [("a.md", CHANGED)]

    def test_hash_match_is_not_listed(self, tmp_path):
        from carta.embed.staleness import scan_staleness
        f = _src(tmp_path, "docs/a.md")
        _write_sidecar(tmp_path, "docs/a.md", file_hash=compute_file_hash(f))
        assert scan_staleness(tmp_path) == []

    def test_hashless_untouched_since_embed_is_backfill_only(self, tmp_path):
        """file_mtime recorded at embed time equals the file's mtime now: the
        file was not touched, so its hash can be backfilled without re-embedding."""
        from carta.embed.staleness import scan_staleness, UNHASHED_UNCHANGED
        f = _src(tmp_path, "docs/a.md")
        _write_sidecar(tmp_path, "docs/a.md", file_mtime=os.path.getmtime(f))
        entries = scan_staleness(tmp_path)
        assert [e.kind for e in entries] == [UNHASHED_UNCHANGED]

    def test_hashless_touched_since_embed_is_unknown_and_reembedded(self, tmp_path):
        from carta.embed.staleness import scan_staleness, UNHASHED_CHANGED
        f = _src(tmp_path, "docs/a.md")
        _write_sidecar(tmp_path, "docs/a.md", file_mtime=os.path.getmtime(f) - 100.0)
        entries = scan_staleness(tmp_path)
        assert [e.kind for e in entries] == [UNHASHED_CHANGED]

    def test_hashless_no_mtime_falls_back_to_indexed_at(self, tmp_path):
        from carta.embed.staleness import scan_staleness, UNHASHED_CHANGED, UNHASHED_UNCHANGED
        old = _src(tmp_path, "docs/old.md")
        new = _src(tmp_path, "docs/new.md")
        m = datetime.fromtimestamp(os.path.getmtime(old), tz=timezone.utc)
        _write_sidecar(tmp_path, "docs/old.md",
                       indexed_at=(m + timedelta(hours=1)).isoformat())
        _write_sidecar(tmp_path, "docs/new.md",
                       indexed_at=(m - timedelta(hours=1)).isoformat())
        kinds = {e.source.name: e.kind for e in scan_staleness(tmp_path)}
        assert kinds == {"old.md": UNHASHED_UNCHANGED, "new.md": UNHASHED_CHANGED}

    def test_hashless_with_no_timestamps_is_unknown(self, tmp_path):
        from carta.embed.staleness import scan_staleness, UNHASHED_CHANGED
        _src(tmp_path, "docs/a.md")
        _write_sidecar(tmp_path, "docs/a.md")
        assert [e.kind for e in scan_staleness(tmp_path)] == [UNHASHED_CHANGED]

    @pytest.mark.parametrize("status", ["pending", "embed_failed", "partial"])
    def test_repickable_statuses_are_left_to_pending_discovery(self, tmp_path, status):
        _src(tmp_path, "docs/a.md")
        _write_sidecar(tmp_path, "docs/a.md", status=status, file_hash="0" * 64)
        from carta.embed.staleness import scan_staleness
        assert scan_staleness(tmp_path) == []

    def test_quick_mode_trusts_unchanged_mtime(self, tmp_path):
        """quick=True (carta status) skips hashing when the mtime is unchanged."""
        from carta.embed.staleness import scan_staleness
        f = _src(tmp_path, "docs/a.md")
        _write_sidecar(tmp_path, "docs/a.md", file_hash="0" * 64,
                       file_mtime=os.path.getmtime(f))
        assert scan_staleness(tmp_path, quick=True) == []
        assert len(scan_staleness(tmp_path)) == 1

    def test_spreadsheet_sidecar_is_scanned(self, tmp_path):
        from carta.embed.staleness import scan_staleness, CHANGED
        _src(tmp_path, "docs/data.csv", "name,note\nwidget,blue\n")
        _write_sidecar(tmp_path, "docs/data.csv", file_hash="0" * 64)
        assert [e.kind for e in scan_staleness(tmp_path)] == [CHANGED]

    def test_reembed_sources_include_unknown_hashless(self, tmp_path):
        changed = _src(tmp_path, "docs/changed.md")
        unknown = _src(tmp_path, "docs/unknown.md")
        untouched = _src(tmp_path, "docs/untouched.md")
        _write_sidecar(tmp_path, "docs/changed.md", file_hash="0" * 64)
        _write_sidecar(tmp_path, "docs/unknown.md")
        _write_sidecar(tmp_path, "docs/untouched.md",
                       file_mtime=os.path.getmtime(untouched))
        assert sorted(_reembed_sources(tmp_path)) == sorted([changed, unknown])


# ---------------------------------------------------------------------------
# run_embed: the CLI's no-argument path
# ---------------------------------------------------------------------------

@pytest.fixture
def stub_pipeline(monkeypatch):
    """Stub out Qdrant and the per-file embed; record what got embedded."""

    class _FakeClient:
        def __init__(self, *a, **k): pass
        def get_collections(self): return None

    calls = {"embedded": [], "stale_flagged": []}

    def fake_embed_one_file(file_path, file_info, cfg, client, repo_root, *a, **k):
        calls["embedded"].append((file_path.name, file_info.get("generation")))
        return 3, {"status": "embedded", "chunk_count": 3,
                   "generation": int(file_info.get("generation") or 1),
                   "file_mtime": os.path.getmtime(file_path),
                   "indexed_at": datetime.now(timezone.utc).isoformat()}

    def fake_mark_stale(client, coll, sidecar_id, now, exclude_generation=None):
        calls["stale_flagged"].append((sidecar_id, exclude_generation))

    monkeypatch.setattr("carta.embed.orchestrator.QdrantClient", _FakeClient)
    monkeypatch.setattr("carta.embed.orchestrator.ensure_collection", lambda *a, **k: None)
    monkeypatch.setattr("carta.embed.orchestrator.collection_name", lambda *a, **k: "t_doc")
    monkeypatch.setattr("carta.embed.sidecar_updates.collection_name", lambda *a, **k: "t_doc")
    monkeypatch.setattr("carta.embed.orchestrator._embed_one_file", fake_embed_one_file)
    monkeypatch.setattr("carta.embed.sidecar_updates.mark_sidecar_stale", fake_mark_stale)
    return calls


CFG = {"qdrant_url": "http://x", "embed": {"status_file": False},
       "modules": {}, "docs_root": "docs/"}


class TestRunEmbedReembedsChanged:
    def test_changed_file_is_reembedded_with_lifecycle(self, tmp_path, stub_pipeline):
        import carta.embed.orchestrator
        f = _src(tmp_path, "docs/a.md", "# v2\n")
        sc = _write_sidecar(tmp_path, "docs/a.md", file_hash="0" * 64, generation=1,
                            sidecar_id="sid-a", file_mtime=0.0)

        summary = carta.embed.orchestrator.run_embed(tmp_path, dict(CFG))

        assert stub_pipeline["embedded"] == [("a.md", 2)]
        assert stub_pipeline["stale_flagged"] == [("sid-a", 2)]
        data = _read(sc)
        assert data["file_hash"] == compute_file_hash(f)
        assert data["generation"] == 2
        assert data["status"] == "embedded"
        assert summary["reembedded"] == 1
        assert _reembed_sources(tmp_path) == []

    def test_unchanged_file_is_not_reembedded(self, tmp_path, stub_pipeline):
        import carta.embed.orchestrator
        f = _src(tmp_path, "docs/a.md")
        _write_sidecar(tmp_path, "docs/a.md", file_hash=compute_file_hash(f),
                       file_mtime=os.path.getmtime(f))
        summary = carta.embed.orchestrator.run_embed(tmp_path, dict(CFG))
        assert stub_pipeline["embedded"] == []
        assert summary["reembedded"] == 0

    def test_hashless_untouched_file_gets_hash_backfilled_not_reembedded(
            self, tmp_path, stub_pipeline):
        import carta.embed.orchestrator
        f = _src(tmp_path, "docs/a.md")
        sc = _write_sidecar(tmp_path, "docs/a.md", file_mtime=os.path.getmtime(f),
                            chunk_count=4)
        summary = carta.embed.orchestrator.run_embed(tmp_path, dict(CFG))
        assert stub_pipeline["embedded"] == []
        data = _read(sc)
        assert data["file_hash"] == compute_file_hash(f)
        assert data["chunk_count"] == 4  # nothing else touched
        assert summary["hashes_backfilled"] == 1

    def test_hashless_touched_file_is_reembedded_once(self, tmp_path, stub_pipeline):
        import carta.embed.orchestrator
        f = _src(tmp_path, "docs/a.md")
        sc = _write_sidecar(tmp_path, "docs/a.md", file_mtime=1.0)
        carta.embed.orchestrator.run_embed(tmp_path, dict(CFG))
        assert [n for n, _ in stub_pipeline["embedded"]] == ["a.md"]
        assert _read(sc)["file_hash"] == compute_file_hash(f)
        # Second run: nothing left to do.
        carta.embed.orchestrator.run_embed(tmp_path, dict(CFG))
        assert len(stub_pipeline["embedded"]) == 1

    def test_pending_file_gets_file_hash_stamped(self, tmp_path, stub_pipeline):
        """The batch path used to stamp no file_hash at all — the source of
        every hashless sidecar."""
        import carta.embed.orchestrator
        f = _src(tmp_path, "docs/new.md")
        sc = _write_sidecar(tmp_path, "docs/new.md", status="pending", file_hash=None)
        carta.embed.orchestrator.run_embed(tmp_path, dict(CFG))
        assert [n for n, _ in stub_pipeline["embedded"]] == ["new.md"]
        assert _read(sc)["file_hash"] == compute_file_hash(f)

    def test_stale_only_skips_pending(self, tmp_path, stub_pipeline):
        import carta.embed.orchestrator
        _src(tmp_path, "docs/new.md")
        _src(tmp_path, "docs/changed.md")
        _write_sidecar(tmp_path, "docs/new.md", status="pending")
        _write_sidecar(tmp_path, "docs/changed.md", file_hash="0" * 64)
        summary = carta.embed.orchestrator.run_embed(tmp_path, dict(CFG), stale_only=True)
        assert [n for n, _ in stub_pipeline["embedded"]] == ["changed.md"]
        assert summary["reembedded"] == 1

    def test_missing_dependency_leaves_stale_file_untouched_but_pending(
            self, tmp_path, stub_pipeline, monkeypatch):
        """A spreadsheet skipped for a missing optional dependency must not get a
        fresh hash stamped (it would then never be re-picked)."""
        import carta.embed.orchestrator
        _src(tmp_path, "docs/data.csv", "name\nwidget\n")
        sc = _write_sidecar(tmp_path, "docs/data.csv", file_hash="0" * 64, generation=1)
        monkeypatch.setattr("carta.embed.orchestrator._embed_one_file",
                            lambda *a, **k: (0, {"status": "pending"}))
        carta.embed.orchestrator.run_embed(tmp_path, dict(CFG))
        data = _read(sc)
        assert data["status"] == "pending"
        assert data["file_hash"] == "0" * 64
        assert data["generation"] == 1


# ---------------------------------------------------------------------------
# Reporting: doctor (corpus integrity) and status
# ---------------------------------------------------------------------------

class TestReporting:
    def test_integrity_reports_changed_and_unhashed(self, tmp_path):
        from unittest.mock import MagicMock
        from carta.embed.integrity import scan_corpus_integrity
        _src(tmp_path, "docs/changed.md")
        _src(tmp_path, "docs/unknown.md")
        u = _src(tmp_path, "docs/untouched.md")
        _write_sidecar(tmp_path, "docs/changed.md", file_hash="0" * 64)
        _write_sidecar(tmp_path, "docs/unknown.md")
        _write_sidecar(tmp_path, "docs/untouched.md", file_mtime=os.path.getmtime(u))
        client = MagicMock()
        client.collection_exists.return_value = False
        client.scroll.return_value = ([], None)
        cfg = {"project_name": "t", "qdrant_url": "http://x",
               "embed": {"ollama_url": "http://x", "ollama_model": "m"}}
        report = scan_corpus_integrity(cfg, tmp_path, client=client)
        assert report["changed_since_embed"] == ["docs/changed.md", "docs/unknown.md"]
        assert report["unhashed_sidecars"] == ["docs/unknown.md", "docs/untouched.md"]

    def test_status_corpus_counts_changed_and_unhashed(self, tmp_path):
        from carta.status import _gather_corpus
        _src(tmp_path, "docs/changed.md")
        _src(tmp_path, "docs/unknown.md")
        _write_sidecar(tmp_path, "docs/changed.md", file_hash="0" * 64)
        _write_sidecar(tmp_path, "docs/unknown.md")
        co = _gather_corpus(tmp_path)
        assert co["changed"] == 2
        assert co["unhashed"] == 1


# ---------------------------------------------------------------------------
# MCP carta_embed(scope='stale') shares run_embed's code path
# ---------------------------------------------------------------------------

def test_mcp_scope_stale_delegates_to_run_embed(monkeypatch, capsys):
    from carta.mcp import server
    seen = {}

    def fake_run_embed(repo_root, cfg, verbose=False, progress=None, stale_only=False):
        seen["stale_only"] = stale_only
        print("pipeline chatter")  # must not reach the MCP transport (stdout)
        return {"reembedded": 2, "hashes_backfilled": 5, "failed": [],
                "partial": [], "errors": [], "timed_out": ["big.pdf"]}

    monkeypatch.setattr(server, "run_embed", fake_run_embed)
    monkeypatch.setattr(server, "_repo_root_from_cfg", lambda: Path("/nonexistent"))
    out = server._carta_embed_run("stale", None, False, {})
    assert seen["stale_only"] is True
    assert out == {"status": "ok", "scope": "stale", "reembedded": 2,
                   "hashes_backfilled": 5, "timed_out": ["big.pdf"]}
    assert "pipeline chatter" not in capsys.readouterr().out


@pytest.mark.parametrize("status", ["dropped", "weird", None])
def test_non_indexed_statuses_are_never_stale(tmp_path, status):
    """Only sidecars whose status says the file is indexed are classified: a
    hashless 'dropped' sidecar must not be resurrected by `carta embed`."""
    from carta.embed.staleness import scan_staleness
    _src(tmp_path, "docs/a.md")
    _write_sidecar(tmp_path, "docs/a.md", status=status)
    assert scan_staleness(tmp_path) == []


def test_status_ignores_nested_junk_sidecar_copies(tmp_path):
    from carta.status import _gather_corpus
    _src(tmp_path, "docs/a.md")
    junk = (tmp_path / ".carta" / "sidecars" / ".worktrees" / "x" / ".carta"
            / "sidecars" / "docs" / "a.embed-meta.yaml")
    junk.parent.mkdir(parents=True)
    junk.write_text(yaml.dump({"current_path": "docs/a.md", "status": "embedded",
                               "file_hash": "0" * 64}))
    co = _gather_corpus(tmp_path)
    assert co["changed"] == 0 and co["unhashed"] == 0
