import pytest
from unittest.mock import MagicMock
import carta.embed.file_embed
import carta.embed.visual_drain
from carta.embed.visual_drain import _visual_chunk_index_pass2
from carta.embed.embed import _point_id_versioned
from carta.embed.visual_queue import VISUAL_PENDING_KEY, VISUAL_DONE_KEY


def _mock_router_embedder(monkeypatch):
    """Patch SmartRouter and ColPaliEmbedder so run_visual_embed doesn't need real models.

    run_visual_embed / _visual_embed_one_page import these *locally* from their source
    modules (carta.embed.colpali, carta.vision.router), so the patch must target the
    source modules — patching carta.embed.visual_drain.* has no effect and lets the real
    ColPaliEmbedder constructor run, which ImportErrors when the [visual] extra (torch)
    isn't installed (e.g. in CI).
    """
    monkeypatch.setattr("carta.vision.router.SmartRouter", lambda cfg: MagicMock(), raising=False)
    monkeypatch.setattr("carta.embed.colpali.ColPaliEmbedder", lambda **k: MagicMock())


def _touch(repo, rel):
    """Create the source file a drain test's sidecar names (the drain skips
    sidecars whose source is missing, #173)."""
    src = repo / rel
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(b"%PDF-1.4 fake")
    return src


def _drain_env(monkeypatch, queued, embed_one):
    monkeypatch.setattr("carta.embed.visual_drain._discover_visual_pending", lambda r: list(queued), raising=False)
    monkeypatch.setattr("carta.embed.visual_drain._update_sidecar", lambda *a, **k: None)
    monkeypatch.setattr("carta.embed.visual_drain._visual_embed_one_page", embed_one, raising=False)
    monkeypatch.setattr("carta.embed.colpali.is_colpali_available", lambda: True, raising=False)
    monkeypatch.setattr("carta.embed.visual_drain.make_client", lambda **k: MagicMock())
    monkeypatch.setattr("carta.embed.visual_drain._delete_visual_orphans", lambda *a, **k: None)
    _mock_router_embedder(monkeypatch)


def test_drain_skips_sidecar_whose_source_is_missing(monkeypatch, tmp_path, capsys):
    """#173: a sidecar that outlived its source is skipped — reported once per
    file, not counted as failed pages, never handed to the page embedder."""
    _touch(tmp_path, "docs/here.pdf")
    gone = {"current_path": "docs/gone.pdf", "slug": "gone",
            VISUAL_PENDING_KEY: [1, 2, 3], VISUAL_DONE_KEY: []}
    here = {"current_path": "docs/here.pdf", "slug": "here",
            VISUAL_PENDING_KEY: [1], VISUAL_DONE_KEY: []}
    called = []
    _drain_env(monkeypatch, [("sc_gone", gone), ("sc_here", here)],
               lambda sc, page, *a, **k: called.append((sc["current_path"], page)) or True)

    summary = carta.embed.visual_drain.run_visual_embed(tmp_path, {"qdrant_url": "x", "embed": {}})

    assert called == [("docs/here.pdf", 1)]
    assert summary["pages_failed"] == 0
    assert summary["pages_embedded"] == 1
    assert summary["files_missing"] == ["docs/gone.pdf"]
    assert summary["files"] == 1
    out = capsys.readouterr().out
    assert out.count("docs/gone.pdf") == 1
    assert "source file not found" in out


def _fast_grace(monkeypatch):
    """Keep the post-timeout cancel grace short in tests (it is
    vision_call_timeout_s + _CANCEL_GRACE_EXTRA_S in production)."""
    monkeypatch.setattr("carta.embed.visual_drain._CANCEL_GRACE_EXTRA_S", 0)


def test_drain_times_out_a_hung_page_and_continues(monkeypatch, tmp_path, capsys):
    """#183: embed.visual_timeout_s bounds each page; a hung page is failed
    (left pending), cancelled, and the drain moves on to the next page."""
    _fast_grace(monkeypatch)
    _touch(tmp_path, "docs/x.pdf")
    sc = {"current_path": "docs/x.pdf", "slug": "x",
          VISUAL_PENDING_KEY: [1, 2], VISUAL_DONE_KEY: []}

    def embed_one(sidecar, page, *a, watch=None, **k):
        if page == 1:
            watch.cancel.wait(10)  # hangs until the watchdog cancels it
            raise RuntimeError("cancelled")
        return {"text_chunks": 1, "failed_descriptions": []}

    _drain_env(monkeypatch, [("sc", sc)], embed_one)
    summary = carta.embed.visual_drain.run_visual_embed(
        tmp_path, {"qdrant_url": "x",
                   "embed": {"visual_timeout_s": 0.2, "vision_call_timeout_s": 2}})

    assert summary["pages_failed"] == 1
    assert summary["pages_embedded"] == 1
    assert summary["pages_timed_out"] == ["docs/x.pdf:1"]
    assert sc[VISUAL_PENDING_KEY] == [1]
    assert sc[VISUAL_DONE_KEY] == [2]
    assert "timed out" in capsys.readouterr().out


def test_page_that_keeps_making_progress_is_not_timed_out(monkeypatch, tmp_path):
    """#183: a deep page can honestly need far longer than visual_timeout_s
    (dozens of tiles, two model calls each). The limit is on inactivity: a page
    that reports progress (each finished model call) is never timed out."""
    import time
    _fast_grace(monkeypatch)
    _touch(tmp_path, "docs/x.pdf")
    sc = {"current_path": "docs/x.pdf", "slug": "x", "deep_scan": "requested",
          VISUAL_PENDING_KEY: [1], VISUAL_DONE_KEY: []}

    def embed_one(sidecar, page, *a, watch=None, **k):
        for _tile_call in range(20):  # 20 x 0.05 s = 1 s, twice the limit
            time.sleep(0.05)
            watch.beat()
        return {"text_chunks": 1, "failed_descriptions": []}

    _drain_env(monkeypatch, [("sc", sc)], embed_one)
    summary = carta.embed.visual_drain.run_visual_embed(
        tmp_path, {"qdrant_url": "x",
                   "embed": {"visual_timeout_s": 0.5, "vision_call_timeout_s": 2}})
    assert summary["pages_embedded"] == 1
    assert summary["pages_timed_out"] == []


def test_timed_out_page_stops_before_the_next_page_starts(monkeypatch, tmp_path):
    """#183: an abandoned page must not run alongside the next one (stacked
    Ollama streams, two PyMuPDF users, two ColPali passes). The watchdog sets
    the page's cancel event and waits for its worker to stop."""
    import time
    _fast_grace(monkeypatch)
    _touch(tmp_path, "docs/x.pdf")
    sc = {"current_path": "docs/x.pdf", "slug": "x",
          VISUAL_PENDING_KEY: [1, 2], VISUAL_DONE_KEY: []}
    events = []

    def embed_one(sidecar, page, *a, watch=None, **k):
        events.append(f"start {page}")
        if page == 1:
            watch.cancel.wait(10)
            time.sleep(0.2)  # finishing its current blocking call
            events.append("stop 1")
            raise RuntimeError("cancelled")
        return {"text_chunks": 1, "failed_descriptions": []}

    _drain_env(monkeypatch, [("sc", sc)], embed_one)
    carta.embed.visual_drain.run_visual_embed(
        tmp_path, {"qdrant_url": "x",
                   "embed": {"visual_timeout_s": 0.2, "vision_call_timeout_s": 2}})
    assert events == ["start 1", "stop 1", "start 2"]


def test_drain_stops_when_a_timed_out_page_will_not_stop(monkeypatch, tmp_path, capsys):
    """If the abandoned page is still running after the grace period, the drain
    stops rather than start another page beside it; the rest stay pending."""
    import threading
    _fast_grace(monkeypatch)
    _touch(tmp_path, "docs/x.pdf")
    sc = {"current_path": "docs/x.pdf", "slug": "x",
          VISUAL_PENDING_KEY: [1, 2], VISUAL_DONE_KEY: []}
    release = threading.Event()
    called = []

    def embed_one(sidecar, page, *a, **k):
        called.append(page)
        release.wait(10)  # ignores the cancel event
        return {"text_chunks": 1, "failed_descriptions": []}

    _drain_env(monkeypatch, [("sc", sc)], embed_one)
    try:
        summary = carta.embed.visual_drain.run_visual_embed(
            tmp_path, {"qdrant_url": "x",
                       "embed": {"visual_timeout_s": 0.2, "vision_call_timeout_s": 0.2}})
    finally:
        release.set()
    assert called == [1]
    assert summary["pages_timed_out"] == ["docs/x.pdf:1"]
    assert summary["stopped_early"]
    assert sc[VISUAL_PENDING_KEY] == [1, 2]
    assert "stopping the drain" in capsys.readouterr().out


def test_visual_timeout_zero_means_unbounded(monkeypatch, tmp_path):
    _touch(tmp_path, "docs/x.pdf")
    sc = {"current_path": "docs/x.pdf", "slug": "x",
          VISUAL_PENDING_KEY: [1], VISUAL_DONE_KEY: []}
    _drain_env(monkeypatch, [("sc", sc)], lambda *a, **k: True)
    summary = carta.embed.visual_drain.run_visual_embed(
        tmp_path, {"qdrant_url": "x", "embed": {"visual_timeout_s": 0}})
    assert summary["pages_embedded"] == 1 and summary["pages_failed"] == 0


def test_cancelled_page_writes_nothing(monkeypatch, tmp_path):
    """#183: once the watchdog cancels a page, the worker must not go on to
    upsert OCR text or run ColPali for it."""
    from carta.embed.visual_drain import _visual_embed_one_page, _PageWatch
    from carta.vision.classifier import PageClass
    import sys

    upserts = []
    monkeypatch.setattr("carta.embed.visual_drain.upsert_chunks",
                        lambda chunks, cfg, client=None: upserts.append(chunks) or len(chunks))
    monkeypatch.setattr("carta.embed.visual_drain.upsert_visual_pages",
                        lambda pages, cfg, client=None: upserts.append(pages) or len(pages))
    watch = _PageWatch()
    fake_router = MagicMock()
    fake_router.analyzer.analyze.return_value.page_class = PageClass.STRUCTURED_TEXT

    def deep(page, page_num, cancel_event=None, on_progress=None):
        assert cancel_event is watch.cancel and on_progress == watch.beat
        cancel_event.set()  # the watchdog fired during the tile loop
        return [{"text": "partial", "image_index": 0}]

    fake_router.extract_page_deep.side_effect = deep
    fake_router.pop_failures.return_value = []
    fake_embedder = MagicMock()
    fake_doc = MagicMock()
    fake_doc.__len__ = MagicMock(return_value=5)
    fake_fitz = MagicMock()
    fake_fitz.open.return_value = fake_doc
    monkeypatch.setitem(sys.modules, "fitz", fake_fitz)
    _touch(tmp_path, "docs/x.pdf")
    sidecar = {"current_path": "docs/x.pdf", "slug": "x", "generation": 1,
               VISUAL_PENDING_KEY: [2], VISUAL_DONE_KEY: []}

    with pytest.raises(carta.embed.visual_drain._PageCancelled):
        _visual_embed_one_page(sidecar, 2, {"qdrant_url": "x", "embed": {}}, MagicMock(),
                               tmp_path, fake_router, fake_embedder, deep=True, watch=watch)
    assert upserts == []
    fake_embedder.embed_pdf_pages.assert_not_called()


def test_drainer_checkpoints_each_page(monkeypatch, tmp_path):
    _touch(tmp_path, "docs/x.pdf")
    sc = {"current_path": "docs/x.pdf", "slug": "x", VISUAL_PENDING_KEY: [1, 2], VISUAL_DONE_KEY: []}
    monkeypatch.setattr("carta.embed.visual_drain._discover_visual_pending", lambda repo_root: [("sc_path", sc)], raising=False)
    written = []
    monkeypatch.setattr("carta.embed.visual_drain._update_sidecar", lambda sc_path, updates: written.append(dict(updates)))
    monkeypatch.setattr("carta.embed.visual_drain._visual_embed_one_page",
                        lambda sidecar, page, cfg, client, repo_root, router, embedder, verbose=False, deep=False, watch=None: True,
                        raising=False)
    monkeypatch.setattr("carta.embed.colpali.is_colpali_available", lambda: True, raising=False)
    monkeypatch.setattr("carta.embed.visual_drain.make_client", lambda **k: MagicMock())
    monkeypatch.setattr("carta.embed.visual_drain._delete_visual_orphans", lambda *a, **k: None)
    _mock_router_embedder(monkeypatch)
    summary = carta.embed.visual_drain.run_visual_embed(tmp_path, {"qdrant_url": "x", "embed": {"visual_timeout_s": 0}})
    assert summary["pages_embedded"] == 2
    assert sc[VISUAL_PENDING_KEY] == [] and sc[VISUAL_DONE_KEY] == [1, 2]


def test_drainer_writes_status_file(monkeypatch, tmp_path):
    """run_visual_embed must drive StatusWriter so the status-line widget tracks
    the --visual pass (previously only `carta embed` wrote embed-status.json)."""
    import json
    _touch(tmp_path, "docs/x.pdf")
    sc = {"current_path": "docs/x.pdf", "slug": "x", VISUAL_PENDING_KEY: [1, 2], VISUAL_DONE_KEY: []}
    monkeypatch.setattr("carta.embed.visual_drain._discover_visual_pending", lambda r: [("sc_path", sc)], raising=False)
    monkeypatch.setattr("carta.embed.visual_drain._update_sidecar", lambda *a, **k: None)
    monkeypatch.setattr("carta.embed.visual_drain._visual_embed_one_page",
                        lambda *a, **k: True, raising=False)
    monkeypatch.setattr("carta.embed.colpali.is_colpali_available", lambda: True, raising=False)
    monkeypatch.setattr("carta.embed.visual_drain.make_client", lambda **k: MagicMock())
    monkeypatch.setattr("carta.embed.visual_drain._delete_visual_orphans", lambda *a, **k: None)
    _mock_router_embedder(monkeypatch)
    (tmp_path / ".carta").mkdir()  # StatusWriter writes into an existing .carta/

    carta.embed.visual_drain.run_visual_embed(tmp_path, {"qdrant_url": "x", "embed": {}})

    status_path = tmp_path / ".carta" / "embed-status.json"
    assert status_path.exists(), "run_visual_embed must write embed-status.json"
    st = json.loads(status_path.read_text())
    assert st["total"] == 2          # 2 pending pages
    assert st["embedded"] == 2
    assert st["phase"] == "done"


def test_drainer_leaves_failed_page_pending(monkeypatch, tmp_path):
    _touch(tmp_path, "docs/x.pdf")
    sc = {"current_path": "docs/x.pdf", "slug": "x", VISUAL_PENDING_KEY: [1], VISUAL_DONE_KEY: []}
    monkeypatch.setattr("carta.embed.visual_drain._discover_visual_pending", lambda r: [("sc", sc)], raising=False)
    monkeypatch.setattr("carta.embed.visual_drain._update_sidecar", lambda *a, **k: None)
    def boom(*a, **k):
        raise RuntimeError("model crashed")
    monkeypatch.setattr("carta.embed.visual_drain._visual_embed_one_page", boom, raising=False)
    monkeypatch.setattr("carta.embed.colpali.is_colpali_available", lambda: True, raising=False)
    monkeypatch.setattr("carta.embed.visual_drain.make_client", lambda **k: MagicMock())
    _mock_router_embedder(monkeypatch)
    summary = carta.embed.visual_drain.run_visual_embed(tmp_path, {"qdrant_url": "x", "embed": {}})
    assert summary["pages_embedded"] == 0
    assert summary["pages_failed"] == 1
    assert sc[VISUAL_PENDING_KEY] == [1]


def _text_only_env(monkeypatch, tmp_path, *, available, sc):
    """A real sidecar on disk, a router that OCRs, and a recording embedder."""
    from carta.embed.induct import sidecar_path
    import yaml
    src = _touch(tmp_path, sc["current_path"])
    sc_path = sidecar_path(src, tmp_path)
    sc_path.parent.mkdir(parents=True, exist_ok=True)
    sc_path.write_text(yaml.safe_dump(sc))
    built, vectors, ocr = [], [], []
    monkeypatch.setattr("carta.embed.colpali.is_colpali_available", lambda: available)
    monkeypatch.setattr("carta.embed.colpali.ColPaliEmbedder",
                        lambda **k: built.append(k) or MagicMock())
    monkeypatch.setattr("carta.vision.router.SmartRouter", lambda cfg: MagicMock())
    monkeypatch.setattr("carta.embed.visual_drain.make_client", lambda **k: MagicMock())
    monkeypatch.setattr("carta.embed.visual_drain._delete_visual_orphans", lambda *a, **k: None)
    monkeypatch.setattr("carta.embed.visual_drain._drain_text_counts", lambda *a: {})
    monkeypatch.setattr("carta.embed.visual_drain._visual_embed_one_page",
                        lambda s, page, *a, **k: ocr.append(page) or
                        {"text_chunks": 1, "failed_descriptions": []})
    monkeypatch.setattr("carta.embed.visual_drain._colpali_one_page",
                        lambda s, page, *a, **k: vectors.append(page))
    return (lambda: yaml.safe_load(sc_path.read_text())), built, ocr, vectors


@pytest.mark.parametrize("enabled,available,mode", [
    (False, True, "off"), (None, False, "unavailable"), (True, False, "unavailable")])
def test_drain_without_colpali_does_ocr_only(monkeypatch, tmp_path, enabled, available, mode):
    """#226: opted out or not installed: OCR runs, no model is built, pages are done."""
    sc = {"current_path": "docs/x.pdf", "slug": "x", VISUAL_PENDING_KEY: [1, 2],
          VISUAL_DONE_KEY: []}
    read, built, ocr, _ = _text_only_env(monkeypatch, tmp_path, available=available, sc=sc)
    summary = carta.embed.visual_drain.run_visual_embed(
        tmp_path, {"qdrant_url": "x", "embed": {"colpali_enabled": enabled}})
    assert summary["colpali"] == mode
    assert (summary["pages_embedded"], summary["pages_failed"]) == (2, 0)
    assert built == [] and ocr == [1, 2]
    after = read()
    assert after[VISUAL_PENDING_KEY] == [] and after[VISUAL_DONE_KEY] == [1, 2]
    assert after["visual_text_only"] == [1, 2]


def test_turning_colpali_on_later_adds_only_the_vectors(monkeypatch, tmp_path):
    """#226: page 9 is stale (no longer done) and page 3 already has its vector."""
    sc = {"current_path": "docs/x.pdf", "slug": "x", VISUAL_PENDING_KEY: [],
          VISUAL_DONE_KEY: [1, 2, 3], "visual_text_only": [1, 2, 9]}
    read, built, ocr, vectors = _text_only_env(monkeypatch, tmp_path, available=True, sc=sc)
    summary = carta.embed.visual_drain.run_visual_embed(tmp_path, {"qdrant_url": "x", "embed": {}})
    assert len(built) == 1 and ocr == [] and vectors == [1, 2]
    assert summary["vectors_added"] == 2
    assert read()[VISUAL_DONE_KEY] == [1, 2, 3]
    assert carta.embed.visual_drain.text_only_pages(read()) == []


def test_page_without_an_embedder_writes_no_vector(monkeypatch, tmp_path):
    """#226: the real page function never touches the _visual collection."""
    import pymupdf
    doc = pymupdf.open(); doc.new_page()
    (tmp_path / "docs").mkdir(); doc.save(str(tmp_path / "docs/x.pdf"))
    monkeypatch.setattr("carta.embed.visual_drain.upsert_visual_pages",
                        lambda *a, **k: pytest.fail("no page vector expected"))
    monkeypatch.setattr("carta.embed.visual_drain.upsert_chunks", lambda c, cfg, client=None: len(c))
    router = MagicMock()
    router._route.return_value = [{"text": "Pin 1 is VCC", "image_index": 0}]
    router.pop_failures.return_value = []
    out = carta.embed.visual_drain._visual_embed_one_page(
        {"current_path": "docs/x.pdf", "slug": "x"}, 1, {"project_name": "p", "embed": {}},
        MagicMock(), tmp_path, router, None)
    assert out["text_chunks"] == 1


def test_text_only_pages_are_not_visual_drift():
    """#226: carta doctor must not report the missing vectors as damage."""
    from carta.embed.integrity import _visual_page_drift
    sc = {VISUAL_DONE_KEY: [1, 2], "visual_text_only": [1, 2]}
    assert _visual_page_drift(sc, "docs/x.pdf", 0, set(), True) is None


def test_pass2_chunks_carry_sidecar_generation(monkeypatch, tmp_path):
    """Pass-2 OCR chunks upserted by _visual_embed_one_page must carry doc_generation
    equal to the sidecar's 'generation' field (not default to 1).

    Regression: before fix, the chunk literal in _visual_embed_one_page omitted
    doc_generation, so build_point defaulted those points to generation 1 and the
    next re-embed's cleanup deleted them permanently.
    """
    from carta.embed.visual_drain import _visual_embed_one_page

    # Sidecar says this file is generation 3
    sidecar = {
        "current_path": "docs/x.pdf",
        "slug": "x",
        "generation": 3,
        VISUAL_PENDING_KEY: [2],
        VISUAL_DONE_KEY: [],
    }

    # Patch out heavy I/O — we only care what upsert_chunks receives
    captured_chunks: list[list[dict]] = []

    def fake_upsert(chunks, cfg, client=None):
        captured_chunks.append(list(chunks))
        return len(chunks)

    monkeypatch.setattr("carta.embed.visual_drain.upsert_chunks", fake_upsert)

    # Fake fitz so no real PDF is opened
    fake_page = MagicMock()
    fake_page.__len__ = lambda self: 5
    fake_doc = MagicMock()
    fake_doc.__len__ = MagicMock(return_value=5)
    fake_doc.__getitem__ = MagicMock(return_value=fake_page)
    fake_doc.__enter__ = MagicMock(return_value=fake_doc)
    fake_doc.__exit__ = MagicMock(return_value=False)
    fake_fitz = MagicMock()
    fake_fitz.open.return_value = fake_doc

    monkeypatch.setattr("carta.embed.visual_drain.upsert_visual_pages", lambda *a, **k: None)

    # Router that returns one OCR chunk for the page
    fake_router = MagicMock()
    fake_router.analyzer.analyze.return_value = MagicMock()
    fake_router._route.return_value = [{"text": "ocr text here", "image_index": 0, "model_used": "glm-ocr", "content_type": "visual"}]

    # ColPali embedder that returns nothing (keep test focused on text chunks)
    fake_embedder = MagicMock()
    fake_embedder.embed_pdf_pages.return_value = []

    # Patch fitz import inside the function
    import sys
    sys.modules["fitz"] = fake_fitz

    cfg = {"project_name": "test", "qdrant_url": "x", "embed": {"chunking": {"max_tokens": 400}}}
    # Create a real tmp file so file_path exists
    pdf_file = tmp_path / "docs" / "x.pdf"
    pdf_file.parent.mkdir(parents=True)
    pdf_file.write_bytes(b"%PDF-1.4 fake")

    sidecar["current_path"] = str(pdf_file.relative_to(tmp_path))

    _visual_embed_one_page(sidecar, 2, cfg, MagicMock(), tmp_path, fake_router, fake_embedder)

    sys.modules.pop("fitz", None)

    assert captured_chunks, "upsert_chunks was never called — no OCR chunks were produced"
    all_chunks = [c for batch in captured_chunks for c in batch]
    assert all_chunks, "upsert_chunks was called but with empty chunk list"
    bad = [c for c in all_chunks if c.get("doc_generation") != 3]
    assert not bad, (
        f"Expected all pass-2 chunks to have doc_generation=3 (sidecar generation), "
        f"but got: {[c.get('doc_generation') for c in all_chunks]}"
    )


def test_pass2_point_ids_disjoint_from_pass1():
    """Pass-2 visual/OCR chunk IDs must never collide with pass-1 text chunk IDs.

    upsert_chunks derives the Qdrant point ID as _point_id_versioned(file_path,
    chunk_index, generation), i.e. md5("{file_path}:{chunk_index}:g{gen}").

    Pass-1 uses integer chunk_index values  → md5("{key}:0:g1"), md5("{key}:1:g1"), …
    Pass-2 uses _visual_chunk_index_pass2() → md5("{key}:visual:{page}:{i}:g1")

    An integer string can never equal "visual:{page}:{i}" so the two namespaces
    are provably disjoint.  This test confirms the MD5 outputs don't collide in
    practice across a representative sample.
    """
    key = "docs/my-doc.md"

    # Pass-1: simulate up to 1000 text chunks (generous upper bound)
    pass1_ids = {_point_id_versioned(key, ci, 1) for ci in range(1000)}

    # Pass-2: pages 1..5, sub-indices 0..9 each
    pass2_ids = set()
    for page in range(6):  # includes page 0 edge case
        for i in range(10):
            ci = _visual_chunk_index_pass2(page, i)
            pass2_ids.add(_point_id_versioned(key, ci, 1))

    assert pass1_ids.isdisjoint(pass2_ids), (
        "Pass-1 and pass-2 point IDs collide — namespace isolation is broken"
    )


def test_inline_colpali_sweeps_orphans(monkeypatch, tmp_path):
    """_embed_visual_pages_colpali sweeps the file's orphans after upserting its pages."""
    import numpy as np
    import carta.embed.file_embed

    class _FakeEmbedder:
        def __init__(self, **kw):
            pass
        def embed_pdf_pages(self, file_path, page_nums=None):
            return [{"page_num": 1, "vectors": np.zeros((4, 128), dtype=np.float32), "png_bytes": b"x"}]
        def save_page_cache(self, file_path, page_num, png_bytes):
            return tmp_path / ".carta" / "visual_cache" / "x" / "page_0001.png"

    monkeypatch.setattr("carta.embed.colpali.is_colpali_available", lambda: True, raising=False)
    monkeypatch.setattr("carta.embed.colpali.ColPaliEmbedder", lambda **kw: _FakeEmbedder(), raising=False)
    monkeypatch.setattr("carta.embed.file_embed.upsert_visual_pages", lambda pages, cfg, client=None, **kw: len(pages))

    swept = []
    monkeypatch.setattr("carta.embed.file_embed._delete_visual_orphans",
                        lambda client, cfg, rel_path, keep, **kw: swept.append((rel_path, list(keep))))

    pdf = tmp_path / "docs" / "x.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF-1.4")

    carta.embed.file_embed._embed_visual_pages_colpali(
        pdf, {"slug": "x"}, {"project_name": "test", "embed": {}}, MagicMock(), tmp_path,
    )

    assert swept == [("docs/x.pdf", [1])]


def test_drainer_sweeps_orphans_after_clean_file(monkeypatch, tmp_path):
    """After a file drains cleanly, its visual orphans are swept with keep = visual_done."""
    _touch(tmp_path, "docs/x.pdf")
    sc = {"current_path": "docs/x.pdf", "slug": "x", VISUAL_PENDING_KEY: [1, 2], VISUAL_DONE_KEY: []}
    monkeypatch.setattr("carta.embed.visual_drain._discover_visual_pending", lambda r: [("sc", sc)], raising=False)
    monkeypatch.setattr("carta.embed.visual_drain._update_sidecar", lambda *a, **k: None)
    monkeypatch.setattr("carta.embed.visual_drain._visual_embed_one_page", lambda *a, **k: True, raising=False)
    monkeypatch.setattr("carta.embed.colpali.is_colpali_available", lambda: True, raising=False)
    monkeypatch.setattr("carta.embed.visual_drain.make_client", lambda **k: MagicMock())
    _mock_router_embedder(monkeypatch)

    swept = []
    monkeypatch.setattr("carta.embed.visual_drain._delete_visual_orphans",
                        lambda client, cfg, rel_path, keep, **kw: swept.append((rel_path, list(keep))))

    carta.embed.visual_drain.run_visual_embed(tmp_path, {"qdrant_url": "x", "embed": {}})

    assert swept == [("docs/x.pdf", [1, 2])]


def test_drainer_skips_sweep_when_a_page_fails(monkeypatch, tmp_path):
    """If any page of a file fails this run, the file's sweep is skipped."""
    _touch(tmp_path, "docs/x.pdf")
    sc = {"current_path": "docs/x.pdf", "slug": "x", VISUAL_PENDING_KEY: [1], VISUAL_DONE_KEY: []}
    monkeypatch.setattr("carta.embed.visual_drain._discover_visual_pending", lambda r: [("sc", sc)], raising=False)
    monkeypatch.setattr("carta.embed.visual_drain._update_sidecar", lambda *a, **k: None)

    def boom(*a, **k):
        raise RuntimeError("colpali failed")
    monkeypatch.setattr("carta.embed.visual_drain._visual_embed_one_page", boom, raising=False)
    monkeypatch.setattr("carta.embed.colpali.is_colpali_available", lambda: True, raising=False)
    monkeypatch.setattr("carta.embed.visual_drain.make_client", lambda **k: MagicMock())
    _mock_router_embedder(monkeypatch)

    swept = []
    monkeypatch.setattr("carta.embed.visual_drain._delete_visual_orphans", lambda *a, **k: swept.append(a))

    carta.embed.visual_drain.run_visual_embed(tmp_path, {"qdrant_url": "x", "embed": {}})

    assert swept == []


def test_delete_visual_orphans_keeps_only_listed_pages(monkeypatch):
    """_delete_visual_orphans sweeps {project}_visual for rel_path, keeping only
    the stable IDs of the given page numbers."""
    from unittest.mock import MagicMock
    import carta.embed.file_embed
    from carta.embed.embed import _visual_point_id

    calls = []
    monkeypatch.setattr("carta.embed.file_embed.delete_other_points",
        lambda client, collection_name, rel_path, keep_ids, **kw: calls.append((collection_name, rel_path, keep_ids)),
    )

    carta.embed.file_embed._delete_visual_orphans(MagicMock(), {"project_name": "proj"}, "docs/x.pdf", [1, 2])

    assert len(calls) == 1
    coll, rel_path, keep_ids = calls[0]
    assert coll == "proj_visual"
    assert rel_path == "docs/x.pdf"
    assert keep_ids == [_visual_point_id("docs/x.pdf", 1), _visual_point_id("docs/x.pdf", 2)]


# ---------------------------------------------------------------------------
# Drain-safety: a silently-short upsert must NOT let the page be marked done.
# _visual_embed_one_page's docstring promises "Raises on any failure so the
# caller leaves the page in visual_pending", but it discarded both upsert
# return values and returned True unconditionally — so a Qdrant/Ollama hiccup
# mid-drain lost the page's OCR text and/or ColPali vectors permanently.
# ---------------------------------------------------------------------------

def _drain_one_page(monkeypatch, tmp_path, *, upsert_chunks_ret, upsert_visual_ret,
                    with_visual_page=True):
    from carta.embed.visual_drain import _visual_embed_one_page

    def fake_upsert_chunks(chunks, cfg, client=None):
        # Honour the real filter: empties are legitimately not upserted.
        n_nonempty = sum(1 for c in chunks if (c.get("text") or "").strip())
        return upsert_chunks_ret if upsert_chunks_ret is not None else n_nonempty
    monkeypatch.setattr("carta.embed.visual_drain.upsert_chunks", fake_upsert_chunks)

    def fake_upsert_visual(pages, cfg, client=None):
        return upsert_visual_ret if upsert_visual_ret is not None else len(pages)
    monkeypatch.setattr("carta.embed.visual_drain.upsert_visual_pages", fake_upsert_visual)

    fake_router = MagicMock()
    fake_router.analyzer.analyze.return_value = MagicMock()
    fake_router._route.return_value = [
        {"text": "ocr text here", "image_index": 0, "model_used": "glm-ocr", "content_type": "visual"}
    ]

    fake_embedder = MagicMock()
    if with_visual_page:
        fake_embedder.embed_pdf_pages.return_value = [{"png_bytes": b"PNG", "vectors": [[0.1] * 128]}]
        fake_embedder.save_page_cache.return_value = tmp_path / "docs" / "x.png"
    else:
        fake_embedder.embed_pdf_pages.return_value = []

    fake_page = MagicMock()
    fake_doc = MagicMock()
    fake_doc.__len__ = MagicMock(return_value=5)
    fake_doc.__getitem__ = MagicMock(return_value=fake_page)
    fake_fitz = MagicMock()
    fake_fitz.open.return_value = fake_doc
    import sys
    sys.modules["fitz"] = fake_fitz

    cfg = {"project_name": "test", "qdrant_url": "x", "embed": {"chunking": {"max_tokens": 400}}}
    pdf_file = tmp_path / "docs" / "x.pdf"
    pdf_file.parent.mkdir(parents=True, exist_ok=True)
    pdf_file.write_bytes(b"%PDF-1.4 fake")
    sidecar = {"current_path": str(pdf_file.relative_to(tmp_path)), "slug": "x", "generation": 3,
               VISUAL_PENDING_KEY: [2], VISUAL_DONE_KEY: []}
    try:
        return _visual_embed_one_page(sidecar, 2, cfg, MagicMock(), tmp_path,
                                      fake_router, fake_embedder)
    finally:
        sys.modules.pop("fitz", None)


def test_ocr_upsert_shortfall_raises(monkeypatch, tmp_path):
    """If the OCR text upsert stores fewer chunks than were produced (e.g. Qdrant
    down → upsert_chunks returns 0), the page must NOT be reported done."""
    import pytest
    with pytest.raises(RuntimeError):
        _drain_one_page(monkeypatch, tmp_path, upsert_chunks_ret=0, upsert_visual_ret=None,
                        with_visual_page=False)


def test_colpali_upsert_shortfall_raises(monkeypatch, tmp_path):
    """If the ColPali visual upsert stores fewer pages than expected (Qdrant hiccup
    → upsert_visual_pages returns 0), the page must NOT be reported done."""
    import pytest
    with pytest.raises(RuntimeError):
        _drain_one_page(monkeypatch, tmp_path, upsert_chunks_ret=None, upsert_visual_ret=0,
                        with_visual_page=True)


def test_full_success_returns_true(monkeypatch, tmp_path):
    """When both upserts store everything expected, the page is done: it returns
    the page's stored OCR chunk count and no failed descriptions (#147, #148)."""
    assert _drain_one_page(monkeypatch, tmp_path, upsert_chunks_ret=None, upsert_visual_ret=None,
                           with_visual_page=True) == {"text_chunks": 1, "failed_descriptions": []}


def test_drain_processes_out_of_scope_file(monkeypatch, tmp_path):
    """The drain must OCR every queued file regardless of colpali_scoped_paths —
    only the ColPali step inside _visual_embed_one_page keeps the scope check
    (spec Component 1). A file outside colpali_scoped_paths must still be
    drained (OCR text upserted), not silently dropped from the queue."""
    _touch(tmp_path, "docs/reference/x.pdf")
    sc = {"current_path": "docs/reference/x.pdf", "slug": "x",
          VISUAL_PENDING_KEY: [1], VISUAL_DONE_KEY: []}
    monkeypatch.setattr("carta.embed.visual_drain._discover_visual_pending", lambda r: [("sc", sc)], raising=False)
    monkeypatch.setattr("carta.embed.visual_drain._update_sidecar", lambda *a, **k: None)
    monkeypatch.setattr("carta.embed.visual_drain._visual_embed_one_page", lambda *a, **k: True, raising=False)
    monkeypatch.setattr("carta.embed.colpali.is_colpali_available", lambda: True)
    monkeypatch.setattr("carta.embed.visual_drain.make_client", lambda **k: MagicMock())
    monkeypatch.setattr("carta.embed.visual_drain._delete_visual_orphans", lambda *a, **k: None)
    _mock_router_embedder(monkeypatch)
    cfg = {"qdrant_url": "x", "embed": {"colpali_scoped_paths": ["docs/components/"]}}

    summary = carta.embed.visual_drain.run_visual_embed(tmp_path, cfg)

    assert summary["pages_embedded"] == 1


# ---------------------------------------------------------------------------
# _visual_embed_one_page is the ONLY place colpali_scoped_paths still applies
# (spec Component 1): OCR must run unconditionally; the ColPali embed step
# alone must skip when the sidecar's current_path is out of scope. The drain
# test above mocks _visual_embed_one_page away entirely, so it can't catch a
# regression in the real gate — these two tests drive the real function.
# ---------------------------------------------------------------------------

def _run_visual_embed_one_page_with_scope(monkeypatch, tmp_path, *, doc_rel_path, colpali_scoped_paths):
    """Mirrors the _drain_one_page helper above, but exposes the OCR/ColPali
    upsert calls (rather than just the boolean result) so scope-gating on the
    ColPali step can be asserted from both sides."""
    from carta.embed.visual_drain import _visual_embed_one_page

    upsert_chunks_calls: list = []

    def fake_upsert_chunks(chunks, cfg, client=None):
        upsert_chunks_calls.append(list(chunks))
        return sum(1 for c in chunks if (c.get("text") or "").strip())
    monkeypatch.setattr("carta.embed.visual_drain.upsert_chunks", fake_upsert_chunks)

    upsert_visual_calls: list = []

    def fake_upsert_visual(pages, cfg, client=None):
        upsert_visual_calls.append(list(pages))
        return len(pages)
    monkeypatch.setattr("carta.embed.visual_drain.upsert_visual_pages", fake_upsert_visual)

    fake_router = MagicMock()
    fake_router.analyzer.analyze.return_value = MagicMock()
    fake_router._route.return_value = [
        {"text": "ocr text here", "image_index": 0, "model_used": "glm-ocr", "content_type": "visual"}
    ]

    fake_embedder = MagicMock()
    fake_embedder.embed_pdf_pages.return_value = [{"png_bytes": b"PNG", "vectors": [[0.1] * 128]}]
    fake_embedder.save_page_cache.return_value = tmp_path / "page_0002.png"

    fake_page = MagicMock()
    fake_doc = MagicMock()
    fake_doc.__len__ = MagicMock(return_value=5)
    fake_doc.__getitem__ = MagicMock(return_value=fake_page)
    fake_fitz = MagicMock()
    fake_fitz.open.return_value = fake_doc
    import sys
    sys.modules["fitz"] = fake_fitz

    cfg = {"project_name": "test", "qdrant_url": "x",
           "embed": {"chunking": {"max_tokens": 400},
                     "colpali_scoped_paths": colpali_scoped_paths}}
    pdf_file = tmp_path / doc_rel_path
    pdf_file.parent.mkdir(parents=True, exist_ok=True)
    pdf_file.write_bytes(b"%PDF-1.4 fake")
    sidecar = {"current_path": str(pdf_file.relative_to(tmp_path)), "slug": "x", "generation": 1,
               VISUAL_PENDING_KEY: [2], VISUAL_DONE_KEY: []}
    try:
        result = _visual_embed_one_page(sidecar, 2, cfg, MagicMock(), tmp_path,
                                        fake_router, fake_embedder)
    finally:
        sys.modules.pop("fitz", None)

    return result, fake_embedder, upsert_chunks_calls, upsert_visual_calls


def test_visual_embed_one_page_skips_colpali_when_out_of_scope(monkeypatch, tmp_path):
    """A sidecar current_path outside colpali_scoped_paths must still get its OCR
    text upserted, but the ColPali embedder must NOT be invoked at all."""
    result, fake_embedder, upsert_chunks_calls, upsert_visual_calls = (
        _run_visual_embed_one_page_with_scope(
            monkeypatch, tmp_path,
            doc_rel_path="docs/reference/x.pdf",  # OUT of scope
            colpali_scoped_paths=["docs/components/"],
        )
    )

    assert result["text_chunks"] == 1
    assert upsert_chunks_calls, "OCR chunks must still be upserted for an out-of-scope file"
    fake_embedder.embed_pdf_pages.assert_not_called()
    assert upsert_visual_calls == []


def test_visual_embed_one_page_runs_colpali_when_in_scope(monkeypatch, tmp_path):
    """Sibling case: a sidecar current_path inside colpali_scoped_paths gets both
    OCR text AND the ColPali embed step."""
    result, fake_embedder, upsert_chunks_calls, upsert_visual_calls = (
        _run_visual_embed_one_page_with_scope(
            monkeypatch, tmp_path,
            doc_rel_path="docs/components/x.pdf",  # IN scope
            colpali_scoped_paths=["docs/components/"],
        )
    )

    assert result["text_chunks"] == 1
    assert upsert_chunks_calls, "OCR chunks must be upserted"
    fake_embedder.embed_pdf_pages.assert_called_once()
    assert upsert_visual_calls, "ColPali page must be upserted for an in-scope file"


def test_drain_sort_key_orders_flagged_then_triage_then_fifo():
    """Drain order: flagged (oldest request first) -> triage-path prefixes -> FIFO."""
    from carta.embed.visual_drain import _drain_sort_key
    triage = ["docs/reference/suppliers/"]
    flagged = ("p1", {"current_path": "docs/z.pdf", "priority": "high",
                      "deep_scan_requested_at": "2026-07-29T00:00:00+00:00"})
    supplier = ("p2", {"current_path": "docs/reference/suppliers/AcmeCells/a.pdf"})
    other = ("p3", {"current_path": "docs/a.pdf"})
    items = [other, supplier, flagged]
    items.sort(key=lambda it: _drain_sort_key(it, triage))
    assert [i[0] for i in items] == ["p1", "p2", "p3"]


def test_drain_sort_key_respects_request_age():
    """Within the flagged category, oldest request comes first."""
    from carta.embed.visual_drain import _drain_sort_key
    older = ("p1", {"current_path": "docs/a.pdf", "priority": "high",
                    "deep_scan_requested_at": "2026-07-29T00:00:00+00:00"})
    newer = ("p2", {"current_path": "docs/b.pdf", "priority": "high",
                    "deep_scan_requested_at": "2026-07-29T01:00:00+00:00"})
    items = [newer, older]
    items.sort(key=lambda it: _drain_sort_key(it, []))
    assert [i[0] for i in items] == ["p1", "p2"]


def test_drain_sort_key_preserves_fifo_within_tier():
    """Equal-tier files preserve discovery order (stable sort, no alphabetization)."""
    from carta.embed.visual_drain import _drain_sort_key
    # Two FIFO files in reverse alphabetical order (z before a)
    z_file = ("pz", {"current_path": "docs/z.pdf"})
    a_file = ("pa", {"current_path": "docs/a.pdf"})
    items = [z_file, a_file]
    items.sort(key=lambda it: _drain_sort_key(it, []))
    # Must remain in discovery order [z, a], not alphabetized [a, z]
    assert [i[0] for i in items] == ["pz", "pa"]


def test_drain_deep_scan_requested_marks_done_on_clean(monkeypatch, tmp_path):
    """A file with deep_scan: 'requested' drains cleanly ends with deep_scan: 'done'."""
    _touch(tmp_path, "docs/x.pdf")
    sc = {"current_path": "docs/x.pdf", "slug": "x", "deep_scan": "requested",
          VISUAL_PENDING_KEY: [1], VISUAL_DONE_KEY: []}
    monkeypatch.setattr("carta.embed.visual_drain._discover_visual_pending", lambda r: [("sc_path", sc)], raising=False)

    sidecar_updates = []
    def record_updates(sc_path, updates):
        sidecar_updates.append(dict(updates))
    monkeypatch.setattr("carta.embed.visual_drain._update_sidecar", record_updates)

    monkeypatch.setattr("carta.embed.visual_drain._visual_embed_one_page",
                        lambda *a, **k: True, raising=False)
    monkeypatch.setattr("carta.embed.colpali.is_colpali_available", lambda: True)
    monkeypatch.setattr("carta.embed.visual_drain.make_client", lambda **k: MagicMock())
    monkeypatch.setattr("carta.embed.visual_drain._delete_visual_orphans", lambda *a, **k: None)
    _mock_router_embedder(monkeypatch)

    carta.embed.visual_drain.run_visual_embed(tmp_path, {"qdrant_url": "x", "embed": {}})

    # Check that deep_scan: "done" was written
    assert any("deep_scan" in u and u["deep_scan"] == "done" for u in sidecar_updates), \
        f"Expected deep_scan: 'done' in updates, got: {sidecar_updates}"


def test_drain_respects_sort_order_flagged_first_when_discovered_second(monkeypatch, tmp_path):
    """Integration: flagged file discovered SECOND must be processed FIRST.

    Validates the full sort pipeline: discovery order [plain, flagged] becomes
    process order [flagged, plain] due to _drain_sort_key ordering.
    """
    # Discovery order: plain file first, flagged file second
    plain = ("sc_plain", {"current_path": "docs/plain.pdf", "slug": "plain",
                          VISUAL_PENDING_KEY: [1], VISUAL_DONE_KEY: []})
    flagged = ("sc_flagged", {"current_path": "docs/flagged.pdf", "slug": "flagged",
                              "priority": "high", "deep_scan_requested_at": "2026-07-29T00:00:00+00:00",
                              VISUAL_PENDING_KEY: [1], VISUAL_DONE_KEY: []})
    _touch(tmp_path, "docs/plain.pdf")
    _touch(tmp_path, "docs/flagged.pdf")
    discovery_order = [plain, flagged]

    monkeypatch.setattr("carta.embed.visual_drain._discover_visual_pending",
                        lambda r: list(discovery_order), raising=False)

    # Record the order in which _visual_embed_one_page is called
    process_order = []
    def record_process_order(sc, page, cfg, client, repo_root, router, embedder, verbose=False, deep=False, watch=None):
        process_order.append(sc["current_path"])
        return True
    monkeypatch.setattr("carta.embed.visual_drain._visual_embed_one_page", record_process_order, raising=False)

    # Sidecar updates (needed for deep_scan write path)
    monkeypatch.setattr("carta.embed.visual_drain._update_sidecar", lambda *a, **k: None)

    monkeypatch.setattr("carta.embed.colpali.is_colpali_available", lambda: True)
    monkeypatch.setattr("carta.embed.visual_drain.make_client", lambda **k: MagicMock())
    monkeypatch.setattr("carta.embed.visual_drain._delete_visual_orphans", lambda *a, **k: None)
    _mock_router_embedder(monkeypatch)

    carta.embed.visual_drain.run_visual_embed(tmp_path, {"qdrant_url": "x", "embed": {}})

    # Assert: flagged was processed first, despite being discovered second
    assert process_order == ["docs/flagged.pdf", "docs/plain.pdf"], \
        f"Expected flagged first, got: {process_order}"


# ---------------------------------------------------------------------------
# Deep-tier dispatch (Task 6): _visual_embed_one_page routes to
# router.extract_page_deep instead of router._route when deep=True or the
# page classifies VECTOR_DRAWING; run_visual_embed computes deep per FILE
# from sidecar["deep_scan"] == "requested".
# ---------------------------------------------------------------------------

def _run_visual_embed_one_page_deep_dispatch(monkeypatch, tmp_path, *, deep, page_class):
    """Drives the real _visual_embed_one_page and returns the fake_router so
    the caller can assert which of extract_page_deep / _route was invoked."""
    from carta.embed.visual_drain import _visual_embed_one_page

    monkeypatch.setattr("carta.embed.visual_drain.upsert_chunks",
        lambda chunks, cfg, client=None: sum(1 for c in chunks if (c.get("text") or "").strip()),
    )
    monkeypatch.setattr("carta.embed.visual_drain.upsert_visual_pages", lambda pages, cfg, client=None: len(pages))

    fake_router = MagicMock()
    profile = MagicMock()
    profile.page_class = page_class
    fake_router.analyzer.analyze.return_value = profile
    fake_router._route.return_value = [
        {"text": "route text", "image_index": 0, "model_used": "glm-ocr", "content_type": "visual"}
    ]
    fake_router.extract_page_deep.return_value = [
        {"text": "deep transcription", "image_index": 0, "model_used": "glm-ocr:latest",
         "content_type": "deep_scan", "tile": 0, "extraction": "transcription"},
        {"text": "deep structure", "image_index": 0, "model_used": "qwen3-vl:8b",
         "content_type": "deep_scan", "tile": 0, "extraction": "structure"},
    ]

    fake_embedder = MagicMock()
    fake_embedder.embed_pdf_pages.return_value = []

    fake_page = MagicMock()
    fake_doc = MagicMock()
    fake_doc.__len__ = MagicMock(return_value=5)
    fake_doc.__getitem__ = MagicMock(return_value=fake_page)
    fake_fitz = MagicMock()
    fake_fitz.open.return_value = fake_doc
    import sys
    sys.modules["fitz"] = fake_fitz

    cfg = {"project_name": "test", "qdrant_url": "x", "embed": {"chunking": {"max_tokens": 400}}}
    pdf_file = tmp_path / "docs" / "x.pdf"
    pdf_file.parent.mkdir(parents=True, exist_ok=True)
    pdf_file.write_bytes(b"%PDF-1.4 fake")
    sidecar = {"current_path": str(pdf_file.relative_to(tmp_path)), "slug": "x", "generation": 1,
               VISUAL_PENDING_KEY: [2], VISUAL_DONE_KEY: []}
    try:
        _visual_embed_one_page(sidecar, 2, cfg, MagicMock(), tmp_path, fake_router, fake_embedder, deep=deep)
    finally:
        sys.modules.pop("fitz", None)

    return fake_router


def test_visual_embed_one_page_deep_flag_dispatches_to_extract_page_deep(monkeypatch, tmp_path):
    """deep=True must call router.extract_page_deep, never router._route —
    even for a page that classifies as an ordinary STRUCTURED_TEXT page."""
    from carta.vision.classifier import PageClass
    fake_router = _run_visual_embed_one_page_deep_dispatch(
        monkeypatch, tmp_path, deep=True, page_class=PageClass.STRUCTURED_TEXT
    )
    fake_router.extract_page_deep.assert_called_once()
    fake_router._route.assert_not_called()


def test_visual_embed_one_page_vector_drawing_dispatches_to_extract_page_deep(monkeypatch, tmp_path):
    """A VECTOR_DRAWING page must route to extract_page_deep even with deep=False
    (the file wasn't flagged, but the page itself is dense vector-CAD)."""
    from carta.vision.classifier import PageClass
    fake_router = _run_visual_embed_one_page_deep_dispatch(
        monkeypatch, tmp_path, deep=False, page_class=PageClass.VECTOR_DRAWING
    )
    fake_router.extract_page_deep.assert_called_once()
    fake_router._route.assert_not_called()


def test_visual_embed_one_page_non_deep_non_vector_uses_route(monkeypatch, tmp_path):
    """Neither deep=True nor VECTOR_DRAWING -> existing _route path, unaffected
    (regression guard for every non-flagged, non-vector-CAD page)."""
    from carta.vision.classifier import PageClass
    fake_router = _run_visual_embed_one_page_deep_dispatch(
        monkeypatch, tmp_path, deep=False, page_class=PageClass.STRUCTURED_TEXT
    )
    fake_router._route.assert_called_once()
    fake_router.extract_page_deep.assert_not_called()


def test_deep_chunks_carry_tile_and_extraction_into_upsert(monkeypatch, tmp_path):
    """tile/extraction on router.extract_page_deep's chunks must flow into the
    per-part chunk dicts passed to upsert_chunks (so they land in the Qdrant
    payload for free — embed.py's build_point copies all non-text chunk keys),
    and each of the 3 deep chunks (2 tiles x prompts, one tile's structure
    prompt having failed) gets a distinct chunk_index."""
    from carta.embed.visual_drain import _visual_embed_one_page
    from carta.vision.classifier import PageClass

    captured: list[dict] = []

    def fake_upsert(chunks, cfg, client=None):
        captured.extend(chunks)
        return sum(1 for c in chunks if (c.get("text") or "").strip())
    monkeypatch.setattr("carta.embed.visual_drain.upsert_chunks", fake_upsert)
    monkeypatch.setattr("carta.embed.visual_drain.upsert_visual_pages", lambda pages, cfg, client=None: len(pages))

    fake_router = MagicMock()
    profile = MagicMock()
    profile.page_class = PageClass.VECTOR_DRAWING
    fake_router.analyzer.analyze.return_value = profile
    fake_router.extract_page_deep.return_value = [
        {"text": "transcription text", "image_index": 0, "model_used": "glm-ocr:latest",
         "content_type": "deep_scan", "tile": 0, "extraction": "transcription"},
        {"text": "structure text", "image_index": 0, "model_used": "qwen3-vl:8b",
         "content_type": "deep_scan", "tile": 0, "extraction": "structure"},
        {"text": "tile 1 transcription", "image_index": 1, "model_used": "glm-ocr:latest",
         "content_type": "deep_scan", "tile": 1, "extraction": "transcription"},
    ]

    fake_embedder = MagicMock()
    fake_embedder.embed_pdf_pages.return_value = []

    fake_page = MagicMock()
    fake_doc = MagicMock()
    fake_doc.__len__ = MagicMock(return_value=5)
    fake_doc.__getitem__ = MagicMock(return_value=fake_page)
    fake_fitz = MagicMock()
    fake_fitz.open.return_value = fake_doc
    import sys
    sys.modules["fitz"] = fake_fitz

    cfg = {"project_name": "test", "qdrant_url": "x", "embed": {"chunking": {"max_tokens": 400}}}
    pdf_file = tmp_path / "docs" / "x.pdf"
    pdf_file.parent.mkdir(parents=True, exist_ok=True)
    pdf_file.write_bytes(b"%PDF-1.4 fake")
    sidecar = {"current_path": str(pdf_file.relative_to(tmp_path)), "slug": "x", "generation": 1,
               VISUAL_PENDING_KEY: [2], VISUAL_DONE_KEY: []}
    try:
        _visual_embed_one_page(sidecar, 2, cfg, MagicMock(), tmp_path, fake_router, fake_embedder)
    finally:
        sys.modules.pop("fitz", None)

    assert len(captured) == 3
    # chunk_index must be unique across all 3 (tiles x prompts): i enumerates
    # every deep chunk distinctly via the existing nested-loop counter.
    assert len({c["chunk_index"] for c in captured}) == 3
    by_text = {c["text"]: c for c in captured}
    assert by_text["transcription text"]["tile"] == 0
    assert by_text["transcription text"]["extraction"] == "transcription"
    assert by_text["structure text"]["tile"] == 0
    assert by_text["structure text"]["extraction"] == "structure"
    assert by_text["tile 1 transcription"]["tile"] == 1
    assert by_text["tile 1 transcription"]["extraction"] == "transcription"


def test_run_visual_embed_computes_deep_flag_per_file(monkeypatch, tmp_path):
    """deep = sc.get('deep_scan') == 'requested', computed per FILE and passed
    through to _visual_embed_one_page — a flagged file gets deep=True, a
    plain file gets deep=False."""
    flagged = ("sc_flagged", {"current_path": "docs/flagged.pdf", "slug": "flagged",
                              "deep_scan": "requested",
                              VISUAL_PENDING_KEY: [1], VISUAL_DONE_KEY: []})
    plain = ("sc_plain", {"current_path": "docs/plain.pdf", "slug": "plain",
                          VISUAL_PENDING_KEY: [1], VISUAL_DONE_KEY: []})
    _touch(tmp_path, "docs/plain.pdf")
    _touch(tmp_path, "docs/flagged.pdf")
    monkeypatch.setattr("carta.embed.visual_drain._discover_visual_pending", lambda r: [flagged, plain], raising=False)
    monkeypatch.setattr("carta.embed.visual_drain._update_sidecar", lambda *a, **k: None)

    captured_deep = {}

    def record_deep(sc, page, cfg, client, repo_root, router, embedder, verbose=False, deep=False, watch=None):
        captured_deep[sc["current_path"]] = deep
        return True
    monkeypatch.setattr("carta.embed.visual_drain._visual_embed_one_page", record_deep, raising=False)

    monkeypatch.setattr("carta.embed.colpali.is_colpali_available", lambda: True)
    monkeypatch.setattr("carta.embed.visual_drain.make_client", lambda **k: MagicMock())
    monkeypatch.setattr("carta.embed.visual_drain._delete_visual_orphans", lambda *a, **k: None)
    _mock_router_embedder(monkeypatch)

    carta.embed.visual_drain.run_visual_embed(tmp_path, {"qdrant_url": "x", "embed": {}})

    assert captured_deep == {"docs/flagged.pdf": True, "docs/plain.pdf": False}


# --- #229: redoing pages whose stored OCR text repeats itself ----------------

LOOPED = "Keep all numbers exactly as shown. " * 30


def _redo_env(monkeypatch, tmp_path, points, page_result, **sidecar):
    """One drained two-page PDF, a fake Qdrant scroll, and a scripted page function."""
    import yaml
    from carta.embed.induct import sidecar_path
    src = _touch(tmp_path, "docs/x.pdf")
    sc_path = sidecar_path(src, tmp_path)
    sc_path.parent.mkdir(parents=True, exist_ok=True)
    sc_path.write_text(yaml.safe_dump({
        "current_path": "docs/x.pdf", "slug": "x", VISUAL_PENDING_KEY: [],
        VISUAL_DONE_KEY: [1, 2], "visual_text_chunks": {1: 1, 2: 1}, **sidecar}))
    client = MagicMock()
    client.scroll.return_value = ([MagicMock(payload=p) for p in points], None)
    calls = []

    def embed_one(sc, page, cfg, client, root, router, embedder, verbose=False, **kw):
        calls.append((page, embedder, kw))
        if isinstance(page_result, Exception):
            raise page_result
        return page_result
    monkeypatch.setattr("carta.embed.visual_drain._visual_embed_one_page", embed_one)
    monkeypatch.setattr("carta.embed.colpali.is_colpali_available", lambda: True)
    monkeypatch.setattr("carta.embed.visual_drain.make_client", lambda **k: client)
    monkeypatch.setattr("carta.embed.visual_drain._delete_visual_orphans", lambda *a, **k: None)
    _mock_router_embedder(monkeypatch)
    run = lambda: carta.embed.visual_drain.run_visual_embed(
        tmp_path, {"qdrant_url": "x", "project_name": "p", "embed": {}}, redo_repeated=True)
    return run, client, calls, lambda: yaml.safe_load(sc_path.read_text())


def _point(page, text, source="visual_drainer"):
    return {"file_path": "docs/x.pdf", "page_num": page, "text": text, "source": source}


def test_redo_repeated_requeues_only_matching_pages(monkeypatch, tmp_path):
    points = [_point(1, "Pin 1 is VCC"), _point(2, LOOPED), _point(1, LOOPED, source=None)]
    run, client, calls, read = _redo_env(
        monkeypatch, tmp_path, points, {"text_chunks": 3, "failed_descriptions": []},
        deep_scan="done")
    summary = run()
    assert summary["pages_requeued"] == 1
    ((page, embedder, kw),) = calls
    assert page == 2 and kw["redo"] is True
    assert kw["deep"] is True        # a deep-scanned file is redone at the same depth
    assert embedder is None          # its page vector is still valid
    after = read()
    assert after[VISUAL_DONE_KEY] == [1, 2] and after["visual_redo"] == []
    assert after["visual_text_chunks"] == {1: 1, 2: 3}
    assert "visual_text_only" not in after
    client.delete.assert_not_called()


def test_failed_redo_stays_queued_as_a_redo(monkeypatch, tmp_path):
    run, client, _, read = _redo_env(
        monkeypatch, tmp_path, [_point(2, LOOPED)], RuntimeError("model down"))
    assert run()["pages_failed"] == 1
    after = read()
    assert after[VISUAL_PENDING_KEY] == [2] and after["visual_redo"] == [2]
    client.delete.assert_not_called()


@pytest.mark.parametrize("chunks,failures,raises", [
    ([{"text": "half", "image_index": 0}], [{"model": "m", "image_index": 1, "error": "x"}], True),
    ([], [], False),
])
def test_redo_without_a_full_replacement_keeps_the_old_text(
        monkeypatch, tmp_path, chunks, failures, raises):
    import pymupdf
    doc = pymupdf.open(); doc.new_page()
    (tmp_path / "docs").mkdir(); doc.save(str(tmp_path / "docs/x.pdf"))
    monkeypatch.setattr("carta.embed.visual_drain.upsert_chunks",
                        lambda *a, **k: pytest.fail("nothing complete to store"))
    monkeypatch.setattr("carta.embed.visual_drain._replace_page_ocr_points",
                        lambda *a, **k: pytest.fail("the old text must stay"))
    router = MagicMock()
    router._route.return_value = chunks
    router.pop_failures.side_effect = [[], failures]
    client = MagicMock()
    client.scroll.return_value = ([MagicMock(id="a", payload={"text": LOOPED})], None)
    call = lambda: carta.embed.visual_drain._visual_embed_one_page(
        {"current_path": "docs/x.pdf", "slug": "x"}, 1, {"project_name": "p", "embed": {}},
        client, tmp_path, router, None, redo=True)
    if raises:
        with pytest.raises(RuntimeError, match="stored text is kept"):
            call()
    else:
        out = call()
        assert out["text_chunks"] is None and out["failed_descriptions"][0]["degraded"] == "no_text"


def test_degraded_page_is_counted_and_retryable(monkeypatch, tmp_path):
    """Text kept from an unfinished call: done, but on the --retry-failed list."""
    from carta.embed.visual_queue import requeue_failed_pages
    rec = {"model": "m", "image_index": 0, "error": "aborted", "degraded": "no_end_token"}
    run, _, _, read = _redo_env(monkeypatch, tmp_path, [_point(2, LOOPED)],
                                {"text_chunks": 1, "failed_descriptions": [rec]})
    summary = run()
    assert (summary["pages_degraded"], summary["descriptions_failed"]) == (1, 0)
    after = read()
    assert after["visual_failed"] == {2: [rec]}
    assert requeue_failed_pages(after) == [2]


def test_reembed_of_changed_content_forgets_the_redo_mark(tmp_path):
    from datetime import datetime, timezone
    from carta.embed.sidecar_updates import _reembed_lifecycle_updates
    src = _touch(tmp_path, "docs/x.pdf")
    out = _reembed_lifecycle_updates(src, {"visual_redo": [2]}, {}, "h", datetime.now(timezone.utc))
    assert out["visual_redo"] == []


def test_audit_reports_repeated_ocr_pages():
    from carta.audit.audit import detect_repeated_ocr
    index = {"docs/x.pdf": [{"id": "1", "payload": _point(2, LOOPED)},
                            {"id": "2", "payload": _point(3, "fine")}],
             "docs/y.md": [{"id": "3", "payload": _point(1, LOOPED, source=None)}]}
    (issue,) = detect_repeated_ocr(index)
    assert issue["file_path"] == "docs/x.pdf" and issue["pages"] == [2]


# --- page images stay inside the repository (#232) in the OCR-only-capable drain ---

def test_drain_ignores_an_image_folder_outside_the_repo(monkeypatch, tmp_path, capsys):
    repo = tmp_path / "repo"
    sc = {"current_path": "docs/x.pdf", "slug": "x", VISUAL_PENDING_KEY: [1], VISUAL_DONE_KEY: []}
    _, built, _, _ = _text_only_env(monkeypatch, repo, available=True, sc=sc)
    carta.embed.visual_drain.run_visual_embed(repo, {
        "qdrant_url": "x", "embed": {"colpali_sidecar_path": str(tmp_path / "elsewhere")}})
    assert [k["cache_dir"] for k in built] == [str(repo / ".carta/visual_cache")]
    assert "colpali_sidecar_path not used" in "".join(capsys.readouterr())


@pytest.mark.parametrize("pending,done,text_only", [
    ([1, 2], [], []),        # the normal drain
    ([], [1, 2], [1, 2]),    # adding vectors to pages drained without ColPali
])
def test_refused_page_image_fails_that_page_only(
        monkeypatch, tmp_path, capsys, pending, done, text_only):
    from carta.embed.containment import UnsafeWriteError
    real_colpali = carta.embed.visual_drain._colpali_one_page
    sc = {"current_path": "docs/x.pdf", "slug": "x", VISUAL_PENDING_KEY: pending,
          VISUAL_DONE_KEY: done, "visual_text_only": text_only}
    read, _, _, _ = _text_only_env(monkeypatch, tmp_path, available=True, sc=sc)
    monkeypatch.setattr("carta.embed.visual_drain._colpali_one_page", real_colpali)
    monkeypatch.setattr("carta.embed.visual_drain.upsert_visual_pages", lambda p, *a, **k: len(p))

    def save(pdf, page, png):
        if page == 1:
            raise UnsafeWriteError("Not written: page 1 leads outside")
        return tmp_path / ".carta/visual_cache/x/page.png"
    embedder = MagicMock()
    embedder.embed_pdf_pages.return_value = [{"png_bytes": b"p", "vectors": [[0.0]]}]
    embedder.save_page_cache.side_effect = save
    monkeypatch.setattr("carta.embed.colpali.ColPaliEmbedder", lambda **k: embedder)

    def one_page(sc, page, cfg, client, root, router, emb, verbose=False, watch=None, **k):
        real_colpali(sc, page, cfg, client, root, emb, verbose, watch)
        return {"text_chunks": 1, "failed_descriptions": []}
    monkeypatch.setattr("carta.embed.visual_drain._visual_embed_one_page", one_page)

    summary = carta.embed.visual_drain.run_visual_embed(tmp_path, {"qdrant_url": "x", "embed": {}})

    assert summary["pages_failed"] == 1
    assert summary["pages_embedded"] + summary["vectors_added"] == 1
    assert "page 1 leads outside" in capsys.readouterr().out
    after = read()
    if pending:
        assert after[VISUAL_PENDING_KEY] == [1] and after[VISUAL_DONE_KEY] == [2]
    else:
        assert after["visual_text_only"] == [1]


@pytest.mark.parametrize("others,left", [([], 0), ([("b", "Fuse F2: 5 A")], 1)])
def test_redo_of_a_wordless_page_drops_stored_ocr_instructions(monkeypatch, tmp_path, others, left):
    """#240: the old text is kept when a redo finds none, but not Carta's own prompt."""
    import pymupdf
    from carta.vision.router import GLM_OCR_PROMPT
    doc = pymupdf.open(); doc.new_page()
    (tmp_path / "docs").mkdir(); doc.save(str(tmp_path / "docs/x.pdf"))
    kept = []
    monkeypatch.setattr("carta.embed.visual_drain._replace_page_ocr_points",
                        lambda *a, keep_ids, **k: kept.append(keep_ids))
    router = MagicMock()
    router._route.return_value = [{"text": "", "image_index": 0}]
    router.pop_failures.side_effect = [[], []]
    client = MagicMock()
    client.scroll.return_value = ([MagicMock(id=i, payload={"text": t})
                                   for i, t in [("a", GLM_OCR_PROMPT), *others]], None)
    out = carta.embed.visual_drain._visual_embed_one_page(
        {"current_path": "docs/x.pdf", "slug": "x"}, 1, {"project_name": "p", "embed": {}},
        client, tmp_path, router, None, redo=True)
    assert kept[0] == [i for i, _ in others]
    assert out["text_chunks"] == left
    assert bool(out["failed_descriptions"]) == bool(left)


def test_redo_repeated_also_finds_stored_ocr_instructions(monkeypatch, tmp_path):
    from carta.vision.router import GLM_OCR_PROMPT
    run, _, calls, _ = _redo_env(
        monkeypatch, tmp_path, [_point(1, "Fuse F2: 5 A"), _point(2, GLM_OCR_PROMPT)],
        {"text_chunks": 1, "failed_descriptions": []})
    run()
    assert [c[0] for c in calls] == [2]
