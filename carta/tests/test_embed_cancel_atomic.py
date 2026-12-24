"""#181 (timed-out embed keeps writing) and #182 (non-atomic sidecars, read failure wipes)."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from carta.embed.cancel import EmbedCancelled


def _cfg(**embed):
    return {
        "project_name": "demo",
        "docs_root": "docs",
        "qdrant_url": "http://qdrant.invalid:6333",
        "modules": {},
        "embed": {
            "ollama_url": "http://ollama.invalid:11434",
            "ollama_model": "nomic-embed-text",
            "chunking": {"max_tokens": 400, "overlap_fraction": 0.15},
            "status_file": False,
            "embedding_workers": 1,
            **embed,
        },
    }


def _md(repo: Path) -> Path:
    p = repo / "docs" / "widget.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("# Widget\n\nThe widget spins at a steady rate.\n")
    return p


# ---------------------------------------------------------------------------
# #181 — cancellation
# ---------------------------------------------------------------------------

def test_upsert_chunks_checks_cancel_before_writing(monkeypatch):
    from carta.embed import embed as embed_mod

    monkeypatch.setattr(embed_mod, "get_embedding", lambda *a, **k: [0.0] * embed_mod.VECTOR_DIM)
    monkeypatch.setattr(embed_mod, "ensure_collection", lambda *a, **k: None)
    monkeypatch.setattr(embed_mod, "collection_is_hybrid", lambda *a, **k: False)
    client = Mock()
    ev = threading.Event()
    ev.set()
    chunks = [{"slug": "w", "file_path": "docs/widget.md", "chunk_index": 0,
               "text": "hello", "doc_type": "guide"}]
    with pytest.raises(EmbedCancelled):
        embed_mod.upsert_chunks(chunks, _cfg(), client=client, cancel_event=ev)
    client.upsert.assert_not_called()


def test_embed_one_file_cancelled_before_start_writes_nothing(tmp_path, monkeypatch):
    from carta.embed import pipeline

    f = _md(tmp_path)
    upsert = Mock(return_value=1)
    monkeypatch.setattr(pipeline, "upsert_chunks", upsert)
    ev = threading.Event()
    ev.set()
    with pytest.raises(EmbedCancelled):
        pipeline._embed_one_file(f, {"slug": "widget", "doc_type": "guide"}, _cfg(),
                                 Mock(), tmp_path, 400, 0.15, cancel_event=ev)
    upsert.assert_not_called()


def test_embed_one_file_skips_cleanup_delete_once_cancelled(tmp_path, monkeypatch):
    """Cancelled during the upsert: the stale-point sweep must not run."""
    from carta.embed import pipeline

    f = _md(tmp_path)
    ev = threading.Event()

    def fake_upsert(chunks, cfg, client=None, cancel_event=None, **kw):
        ev.set()  # the watchdog fires while this batch is in flight
        return len([c for c in chunks if (c.get("text") or "").strip()])

    deleted = Mock()
    monkeypatch.setattr(pipeline, "upsert_chunks", fake_upsert)
    monkeypatch.setattr(pipeline, "delete_other_points", deleted)
    with pytest.raises(EmbedCancelled):
        pipeline._embed_one_file(f, {"slug": "widget", "doc_type": "guide"}, _cfg(),
                                 Mock(), tmp_path, 400, 0.15, cancel_event=ev)
    deleted.assert_not_called()


def _stub_run_embed(monkeypatch, pipeline, work):
    class _FakeClient:
        def __init__(self, *a, **k): pass
        def get_collections(self): return None

    monkeypatch.setattr(pipeline, "migrate_sidecars", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "_heal_sidecar_current_paths", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "detect_orphaned_sidecars", lambda *a, **k: [])
    monkeypatch.setattr(pipeline, "discover_pending_files", lambda *a, **k: work)
    monkeypatch.setattr(pipeline, "scan_staleness", lambda *a, **k: [])
    monkeypatch.setattr(pipeline, "ensure_collection", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "QdrantClient", _FakeClient)
    monkeypatch.setattr(pipeline, "_resolve_perf_log_path", lambda *a, **k: None)


def test_run_embed_waits_for_timed_out_worker_to_stop(tmp_path, monkeypatch):
    """run_embed must not return (and so the caller must not drop the embed
    lock) while an abandoned worker is still running."""
    from carta.embed import pipeline

    (tmp_path / ".carta").mkdir()
    f = _md(tmp_path)
    sc = tmp_path / ".carta" / "sidecars" / "docs" / "widget.embed-meta.yaml"
    work = [{"file_path": f, "sidecar_path": sc, "slug": "widget", "doc_type": "guide"}]
    _stub_run_embed(monkeypatch, pipeline, work)

    seen = {}

    def slow_worker(*args):
        ev = args[-1]
        assert ev is not None
        ev.wait(5)                       # the watchdog cancels us
        seen["cancel_seen"] = ev.is_set()
        time.sleep(0.3)                  # an in-flight write finishing
        seen["stopped_at"] = time.monotonic()
        raise EmbedCancelled()

    monkeypatch.setattr(pipeline, "_embed_one_file", slow_worker)
    summary = pipeline.run_embed(tmp_path, _cfg(file_timeout_s=0.05))
    returned_at = time.monotonic()
    assert summary["timed_out"] == ["widget.md"]
    assert seen.get("cancel_seen") is True
    assert "stopped_at" in seen and seen["stopped_at"] <= returned_at


# ---------------------------------------------------------------------------
# #182 — atomic sidecars
# ---------------------------------------------------------------------------

def test_update_sidecar_refuses_to_overwrite_unreadable_sidecar(tmp_path):
    from carta.embed.pipeline import _update_sidecar
    from carta.embed.sidecar_io import SidecarUnreadable

    sc = tmp_path / "a.embed-meta.yaml"
    bad = "sidecar_id: abc\ncurrent_path: docs/a.md\n  : : [unclosed\n"
    sc.write_text(bad)
    with pytest.raises(SidecarUnreadable) as ei:
        _update_sidecar(sc, {"status": "embedded"})
    assert str(sc) in str(ei.value)
    assert sc.read_text() == bad


def test_update_sidecar_creates_missing_sidecar(tmp_path):
    from carta.embed.pipeline import _update_sidecar

    sc = tmp_path / "a.embed-meta.yaml"
    _update_sidecar(sc, {"status": "pending"})
    assert yaml.safe_load(sc.read_text()) == {"status": "pending"}


def test_update_sidecar_merges_and_keeps_existing_fields(tmp_path):
    from carta.embed.pipeline import _update_sidecar

    sc = tmp_path / "a.embed-meta.yaml"
    sc.write_text(yaml.dump({"sidecar_id": "abc", "current_path": "docs/a.md",
                             "version_history": [{"generation": 1}]}))
    _update_sidecar(sc, {"status": "embedded"})
    data = yaml.safe_load(sc.read_text())
    assert data["sidecar_id"] == "abc" and data["version_history"] == [{"generation": 1}]
    assert data["status"] == "embedded"


def test_sidecar_write_failure_leaves_previous_file_intact(tmp_path, monkeypatch):
    """A crash mid-dump must not leave a truncated sidecar (or a temp file)."""
    from carta.embed import sidecar_io
    from carta.embed.pipeline import _update_sidecar

    sc = tmp_path / "a.embed-meta.yaml"
    original = yaml.dump({"sidecar_id": "abc", "current_path": "docs/a.md"})
    sc.write_text(original)

    def exploding_dump(data, stream, **kw):
        stream.write("sidecar_id: ab")  # partial bytes, then the crash
        raise OSError("disk full")

    monkeypatch.setattr(sidecar_io.yaml, "dump", exploding_dump)
    with pytest.raises(OSError):
        _update_sidecar(sc, {"status": "embedded"})
    assert sc.read_text() == original
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.embed-meta.yaml"]


def test_write_sidecar_is_atomic(tmp_path, monkeypatch):
    from carta.embed import sidecar_io
    from carta.embed.induct import sidecar_path, write_sidecar

    src = _md(tmp_path)
    sc = sidecar_path(src, tmp_path)
    sc.parent.mkdir(parents=True)
    sc.write_text("slug: widget\n")
    replaced = []
    real_replace = os.replace
    monkeypatch.setattr(sidecar_io.os, "replace",
                        lambda a, b: (replaced.append((Path(a), Path(b))), real_replace(a, b)))
    write_sidecar(src, {"slug": "widget", "status": "pending"}, tmp_path)
    assert replaced and replaced[0][1] == sc and replaced[0][0].parent == sc.parent
    assert yaml.safe_load(sc.read_text()) == {"slug": "widget", "status": "pending"}


def test_write_sync_sidecar_is_atomic(tmp_path, monkeypatch):
    from carta.embed import sidecar_io
    from carta.hook.claude_md_sidecar import sync_sidecar_path, write_sync_sidecar

    replaced = []
    real_replace = os.replace
    monkeypatch.setattr(sidecar_io.os, "replace",
                        lambda a, b: (replaced.append(Path(b)), real_replace(a, b)))
    write_sync_sidecar(tmp_path, {"schema": 1, "sections": {}})
    assert replaced == [sync_sidecar_path(tmp_path)]


def test_flag_file_refuses_to_replace_unreadable_sidecar(tmp_path):
    from carta.embed.flags import flag_file
    from carta.embed.induct import sidecar_path
    from carta.embed.sidecar_io import SidecarUnreadable

    src = _md(tmp_path)
    sc = sidecar_path(src, tmp_path)
    sc.parent.mkdir(parents=True)
    sc.write_text("[not, a, mapping\n")
    with pytest.raises(SidecarUnreadable):
        flag_file(tmp_path, {"docs_root": "docs"}, Path("docs/widget.md"), "test")
    assert sc.read_text() == "[not, a, mapping\n"


def test_run_embed_reports_unreadable_sidecar_and_continues(tmp_path, monkeypatch):
    """The per-file sidecar write refusing must not abort the whole run."""
    from carta.embed import pipeline

    (tmp_path / ".carta").mkdir()
    f = _md(tmp_path)
    sc = tmp_path / ".carta" / "sidecars" / "docs" / "widget.embed-meta.yaml"
    sc.parent.mkdir(parents=True)
    sc.write_text("current_path: [docs/widget.md\n")
    work = [{"file_path": f, "sidecar_path": sc, "slug": "widget", "doc_type": "guide"}]
    _stub_run_embed(monkeypatch, pipeline, work)
    monkeypatch.setattr(pipeline, "_embed_one_file",
                        lambda *a, **k: (1, {"status": "embedded"}))
    summary = pipeline.run_embed(tmp_path, _cfg())
    assert summary["embedded"] == 0
    assert any(str(sc) in e for e in summary["errors"])
    assert sc.read_text() == "current_path: [docs/widget.md\n"
