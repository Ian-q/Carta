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
    import carta.embed.file_embed

    f = _md(tmp_path)
    upsert = Mock(return_value=1)
    monkeypatch.setattr("carta.embed.file_embed.upsert_chunks", upsert)
    ev = threading.Event()
    ev.set()
    with pytest.raises(EmbedCancelled):
        carta.embed.file_embed._embed_one_file(f, {"slug": "widget", "doc_type": "guide"}, _cfg(),
                                 Mock(), tmp_path, 400, 0.15, cancel_event=ev)
    upsert.assert_not_called()


def test_embed_one_file_skips_cleanup_delete_once_cancelled(tmp_path, monkeypatch):
    """Cancelled during the upsert: the stale-point sweep must not run."""
    import carta.embed.file_embed

    f = _md(tmp_path)
    ev = threading.Event()

    def fake_upsert(chunks, cfg, client=None, cancel_event=None, **kw):
        ev.set()  # the watchdog fires while this batch is in flight
        return len([c for c in chunks if (c.get("text") or "").strip()])

    deleted = Mock()
    monkeypatch.setattr("carta.embed.file_embed.upsert_chunks", fake_upsert)
    monkeypatch.setattr("carta.embed.file_embed.delete_other_points", deleted)
    with pytest.raises(EmbedCancelled):
        carta.embed.file_embed._embed_one_file(f, {"slug": "widget", "doc_type": "guide"}, _cfg(),
                                 Mock(), tmp_path, 400, 0.15, cancel_event=ev)
    deleted.assert_not_called()


def _stub_run_embed(monkeypatch, work):
    class _FakeClient:
        def __init__(self, *a, **k): pass
        def get_collections(self): return None

    monkeypatch.setattr("carta.embed.orchestrator.migrate_sidecars", lambda *a, **k: None)
    monkeypatch.setattr("carta.embed.orchestrator._heal_sidecar_current_paths", lambda *a, **k: None)
    monkeypatch.setattr("carta.embed.orchestrator.detect_orphaned_sidecars", lambda *a, **k: [])
    monkeypatch.setattr("carta.embed.orchestrator.discover_pending_files", lambda *a, **k: work)
    monkeypatch.setattr("carta.embed.orchestrator.scan_staleness", lambda *a, **k: [])
    monkeypatch.setattr("carta.embed.orchestrator.ensure_collection", lambda *a, **k: None)
    monkeypatch.setattr("carta.embed.orchestrator.QdrantClient", _FakeClient)
    monkeypatch.setattr("carta.embed.orchestrator._resolve_perf_log_path", lambda *a, **k: None)


def test_run_embed_waits_for_timed_out_worker_to_stop(tmp_path, monkeypatch):
    """run_embed must not return (and so the caller must not drop the embed
    lock) while an abandoned worker is still running."""
    import carta.embed.orchestrator

    (tmp_path / ".carta").mkdir()
    f = _md(tmp_path)
    sc = tmp_path / ".carta" / "sidecars" / "docs" / "widget.embed-meta.yaml"
    work = [{"file_path": f, "sidecar_path": sc, "slug": "widget", "doc_type": "guide"}]
    _stub_run_embed(monkeypatch, work)

    seen = {}

    def slow_worker(*args):
        ev = args[-1]
        assert ev is not None
        ev.wait(5)                       # the watchdog cancels us
        seen["cancel_seen"] = ev.is_set()
        time.sleep(0.3)                  # an in-flight write finishing
        seen["stopped_at"] = time.monotonic()
        raise EmbedCancelled()

    monkeypatch.setattr("carta.embed.orchestrator._embed_one_file", slow_worker)
    summary = carta.embed.orchestrator.run_embed(tmp_path, _cfg(file_timeout_s=0.05))
    returned_at = time.monotonic()
    assert summary["timed_out"] == ["widget.md"]
    assert seen.get("cancel_seen") is True
    assert "stopped_at" in seen and seen["stopped_at"] <= returned_at


@pytest.mark.parametrize("late_exc", [RuntimeError("late failure of A"), EmbedCancelled()])
def test_late_worker_cannot_write_into_next_files_result(tmp_path, monkeypatch, late_exc):
    """A timed-out worker that finishes while the NEXT file is embedding must
    write only to its own result holder: the next file must not be recorded as
    an error (or a cancel) it never raised."""
    import carta.embed.orchestrator

    (tmp_path / ".carta").mkdir()
    docs = tmp_path / "docs"
    docs.mkdir()
    a = docs / "alpha.md"
    a.write_text("# A\n\nalpha\n")
    b = docs / "beta.md"
    b.write_text("# B\n\nbeta\n")
    sc_dir = tmp_path / ".carta" / "sidecars" / "docs"
    work = [
        {"file_path": a, "sidecar_path": sc_dir / "alpha.embed-meta.yaml",
         "slug": "alpha", "doc_type": "guide"},
        {"file_path": b, "sidecar_path": sc_dir / "beta.embed-meta.yaml",
         "slug": "beta", "doc_type": "guide"},
    ]
    _stub_run_embed(monkeypatch, work)

    b_started = threading.Event()
    a_finished = threading.Event()

    def fake(file_path, *args):
        ev = args[-1]
        if file_path.name == "alpha.md":
            ev.wait(5)                  # times out; the watchdog cancels it
            b_started.wait(5)           # ...and finishes late, during B
            a_finished.set()
            raise late_exc
        b_started.set()
        a_finished.wait(5)
        time.sleep(0.1)                 # let A's late write land first
        return 1, {"status": "embedded"}

    monkeypatch.setattr("carta.embed.orchestrator._embed_one_file", fake)
    summary = carta.embed.orchestrator.run_embed(tmp_path, _cfg(file_timeout_s=0.5))
    assert summary["timed_out"] == ["alpha.md"]
    assert summary["errors"] == []
    assert summary["embedded"] == 1


def test_run_embed_join_is_bounded_when_a_worker_hangs(tmp_path, monkeypatch):
    """One worker stuck in a call that never returns must not block the run
    forever: run_embed waits at most the cancel grace, then reports it."""
    import carta.embed.orchestrator

    (tmp_path / ".carta").mkdir()
    f = _md(tmp_path)
    sc = tmp_path / ".carta" / "sidecars" / "docs" / "widget.embed-meta.yaml"
    work = [{"file_path": f, "sidecar_path": sc, "slug": "widget", "doc_type": "guide"}]
    _stub_run_embed(monkeypatch, work)

    release = threading.Event()

    def hung(*args):
        release.wait(30)                # a stuck Ollama/vision call
        raise EmbedCancelled()

    monkeypatch.setattr("carta.embed.orchestrator._embed_one_file", hung)
    monkeypatch.setattr("carta.embed.orchestrator.UPSERT_CLIENT_TIMEOUT_S", 0.1)
    monkeypatch.setattr("carta.embed.orchestrator.CANCEL_GRACE_MARGIN_S", 0.1)
    t0 = time.monotonic()
    try:
        summary = carta.embed.orchestrator.run_embed(
            tmp_path, _cfg(file_timeout_s=0.05, cancel_grace_s=0.3))
        took = time.monotonic() - t0
    finally:
        release.set()
    assert took < 5
    assert summary["timed_out"] == ["widget.md"]
    assert summary["still_running"] == ["widget.md"]


def test_cancel_grace_defaults_cover_an_in_flight_qdrant_write():
    import carta.embed.orchestrator
    from carta.embed.embed import UPSERT_CLIENT_TIMEOUT_S

    assert carta.embed.orchestrator._cancel_grace_s(_cfg()) > UPSERT_CLIENT_TIMEOUT_S
    # A configured grace can lengthen the wait, never cut it below the bound
    # on one Qdrant request already in flight.
    assert carta.embed.orchestrator._cancel_grace_s(_cfg(cancel_grace_s=2)) > UPSERT_CLIENT_TIMEOUT_S
    assert carta.embed.orchestrator._cancel_grace_s(_cfg(cancel_grace_s=500)) == 500


def test_delete_other_points_checks_cancel_before_each_attempt():
    from carta.embed.lifecycle import delete_other_points

    ev = threading.Event()
    client = Mock()

    def failing_delete(**kw):
        ev.set()                        # the watchdog fires during attempt 1
        raise RuntimeError("connection reset")

    client.delete.side_effect = failing_delete
    with pytest.raises(EmbedCancelled):
        delete_other_points(client, "demo_doc", rel_path="docs/widget.md",
                            keep_ids=[], cancel_event=ev)
    assert client.delete.call_count == 1   # no retry once cancelled

    client2 = Mock()
    with pytest.raises(EmbedCancelled):
        delete_other_points(client2, "demo_doc", rel_path="docs/widget.md",
                            keep_ids=[], cancel_event=ev)
    client2.delete.assert_not_called()


def test_visual_orphan_sweep_is_cancellable():
    import carta.embed.file_embed

    ev = threading.Event()
    ev.set()
    client = Mock()
    with pytest.raises(EmbedCancelled):
        carta.embed.file_embed._delete_visual_orphans(client, _cfg(), "docs/invented.pdf", [1],
                                        cancel_event=ev)
    client.delete.assert_not_called()


def test_embed_one_file_sweep_receives_the_cancel_event(tmp_path, monkeypatch):
    import carta.embed.file_embed

    f = _md(tmp_path)
    ev = threading.Event()
    seen = {}
    monkeypatch.setattr("carta.embed.file_embed.upsert_chunks",
                        lambda chunks, cfg, client=None, cancel_event=None, **kw:
                        len([c for c in chunks if (c.get("text") or "").strip()]))
    monkeypatch.setattr("carta.embed.file_embed.delete_other_points",
                        lambda *a, **kw: seen.update(kw))
    carta.embed.file_embed._embed_one_file(f, {"slug": "widget", "doc_type": "guide"}, _cfg(),
                             Mock(), tmp_path, 400, 0.15, cancel_event=ev)
    assert seen.get("cancel_event") is ev


@pytest.mark.parametrize("fn", ["upsert_chunks", "upsert_visual_pages"])
def test_upserts_create_no_collection_once_cancelled(monkeypatch, fn):
    from carta.embed import embed as embed_mod

    ev = threading.Event()
    ev.set()
    client = Mock()
    client.collection_exists.return_value = False
    with pytest.raises(EmbedCancelled):
        getattr(embed_mod, fn)([{"slug": "w", "file_path": "docs/w.md", "chunk_index": 0,
                                 "page_num": 1, "vectors": [[0.0]], "text": "x"}],
                               _cfg(), client=client, cancel_event=ev)
    client.create_collection.assert_not_called()
    client.upsert.assert_not_called()


@pytest.mark.parametrize("workers", [1, 2])
def test_vision_router_writes_no_checkpoint_once_cancelled(tmp_path, monkeypatch, workers):
    """A page whose model call returns after the watchdog fired must not be
    persisted to the resume checkpoint by the abandoned worker."""
    import pymupdf
    from carta.vision.router import SmartRouter

    pdf = tmp_path / "invented.pdf"
    doc = pymupdf.open()
    for _ in range(2):
        doc.new_page().insert_text((72, 72), "a page")
    doc.save(pdf)
    doc.close()

    router = SmartRouter(_cfg(vision_workers=workers))
    ev = threading.Event()

    def route(page, page_num, profile, doc):
        ev.set()                        # the watchdog fires during the call
        return [{"text": "late", "model_used": "glm-ocr", "page_num": page_num}]

    monkeypatch.setattr(router, "_route", route)
    cp = tmp_path / "checkpoint.json"
    router.extract_pdf(pdf, cancel_event=ev, checkpoint_path=cp)
    assert not cp.exists()


def test_colpali_writes_no_page_cache_once_cancelled(tmp_path, monkeypatch):
    import carta.embed.file_embed
    from carta.embed import colpali

    pdf = tmp_path / "docs" / "invented.pdf"
    pdf.parent.mkdir()
    pdf.write_bytes(b"%PDF-1.4")
    ev = threading.Event()
    saved = []

    class FakeEmbedder:
        def __init__(self, **kw): pass
        def embed_pdf_pages(self, path, page_nums=None):
            ev.set()                    # timed out during the model pass
            return [{"page_num": 1, "vectors": [[0.0]], "png_bytes": b"x"}]
        def save_page_cache(self, *a):
            saved.append(a)
            return tmp_path / "p1.png"

    monkeypatch.setattr(colpali, "is_colpali_available", lambda: True)
    monkeypatch.setattr(colpali, "ColPaliEmbedder", FakeEmbedder)
    with pytest.raises(EmbedCancelled):
        carta.embed.file_embed._embed_visual_pages_colpali(
            pdf, {"slug": "invented"}, _cfg(), Mock(), tmp_path, cancel_event=ev)
    assert saved == []


# ---------------------------------------------------------------------------
# #182 — atomic sidecars
# ---------------------------------------------------------------------------

def test_update_sidecar_refuses_to_overwrite_unreadable_sidecar(tmp_path):
    from carta.embed.sidecar_updates import _update_sidecar
    from carta.embed.sidecar_io import SidecarUnreadable

    sc = tmp_path / "a.embed-meta.yaml"
    bad = "sidecar_id: abc\ncurrent_path: docs/a.md\n  : : [unclosed\n"
    sc.write_text(bad)
    with pytest.raises(SidecarUnreadable) as ei:
        _update_sidecar(sc, {"status": "embedded"})
    assert str(sc) in str(ei.value)
    assert sc.read_text() == bad


def test_update_sidecar_creates_missing_sidecar(tmp_path):
    from carta.embed.sidecar_updates import _update_sidecar

    sc = tmp_path / "a.embed-meta.yaml"
    _update_sidecar(sc, {"status": "pending"})
    assert yaml.safe_load(sc.read_text()) == {"status": "pending"}


def test_update_sidecar_merges_and_keeps_existing_fields(tmp_path):
    from carta.embed.sidecar_updates import _update_sidecar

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
    from carta.embed.sidecar_updates import _update_sidecar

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
    import carta.embed.orchestrator

    (tmp_path / ".carta").mkdir()
    f = _md(tmp_path)
    sc = tmp_path / ".carta" / "sidecars" / "docs" / "widget.embed-meta.yaml"
    sc.parent.mkdir(parents=True)
    sc.write_text("current_path: [docs/widget.md\n")
    work = [{"file_path": f, "sidecar_path": sc, "slug": "widget", "doc_type": "guide"}]
    _stub_run_embed(monkeypatch, work)
    monkeypatch.setattr("carta.embed.orchestrator._embed_one_file",
                        lambda *a, **k: (1, {"status": "embedded"}))
    summary = carta.embed.orchestrator.run_embed(tmp_path, _cfg())
    assert summary["embedded"] == 0
    assert any(str(sc) in e for e in summary["errors"])
    assert sc.read_text() == "current_path: [docs/widget.md\n"
