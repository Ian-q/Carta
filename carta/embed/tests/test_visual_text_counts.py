"""The visual drain's OCR chunks are counted on the sidecar, so the integrity scan
and `--repair` agree with Qdrant after a drain (#147); failed image descriptions
are recorded and can be retried (#148).

End to end against an in-memory Qdrant: a real PDF is text-embedded, its visual
queue drained through a stand-in OCR router and ColPali embedder, then scanned
and repaired. Ollama (text embeddings) is replaced by a fixed vector.
"""
from __future__ import annotations

import hashlib
from unittest.mock import MagicMock

import numpy as np
import pytest
import yaml
from qdrant_client import QdrantClient

from carta.config import collection_name
import carta.embed.orchestrator
import carta.embed.visual_drain
from carta.embed import repair
from carta.embed.embed import VECTOR_DIM
from carta.embed.induct import read_sidecar, sidecar_path
from carta.embed.integrity import scan_corpus_integrity
from carta.embed.visual_queue import (
    VISUAL_DONE_KEY, VISUAL_FAILED_KEY, VISUAL_PENDING_KEY, VISUAL_TEXT_CHUNKS_KEY,
)

REL = "docs/manual.pdf"


class FakeRouter:
    """Stands in for SmartRouter: per-page OCR chunks and per-page failures."""

    ocr_model = "glm-ocr"

    def __init__(self):
        self.analyzer = MagicMock()
        self.outputs: dict[int, list[dict]] = {}
        # Calls that fail while a page is routed (like SmartRouter._note_failure).
        self.failures: dict[int, list[dict]] = {}
        self._recorded: dict[int, list[dict]] = {}

    def _route(self, page, page_num, profile, doc):
        if page_num in self.failures:
            self._recorded[page_num] = self.failures.pop(page_num)
        return [dict(c) for c in self.outputs.get(page_num, [])]

    def planned_calls(self, page, deep=False):
        return {}  # nothing to run ahead: every page is routed once, when it is stored

    def extract_page_deep(self, page, page_num, **kwargs):
        return self._route(page, page_num, None, None)

    def pop_failures(self, page_num):
        return self._recorded.pop(page_num, [])


def _ocr(n: int, page: int) -> list[dict]:
    return [{"text": f"page {page} figure text {i}", "image_index": i,
             "model_used": "glm-ocr", "content_type": "visual"} for i in range(n)]


def _vec(text: str) -> list[float]:
    h = hashlib.md5(text.encode()).digest()
    v = [float(b) + 1.0 for b in h] * (VECTOR_DIM // 16)
    return v[:VECTOR_DIM]


@pytest.fixture
def env(tmp_path, monkeypatch):
    import fitz

    repo = tmp_path
    (repo / ".carta").mkdir()
    cfg_path = repo / ".carta" / "config.yaml"
    cfg_path.write_text("project_name: t\n")
    pdf = repo / REL
    pdf.parent.mkdir(parents=True)
    doc = fitz.open()
    for i in range(3):
        page = doc.new_page()
        page.insert_text((72, 72), f"Section {i}: the pump runs at rated flow. " * 3)
    doc.save(str(pdf))
    doc.close()

    cfg = {
        "project_name": "t",
        "qdrant_url": "http://unused",
        "docs_root": "docs/",
        "embed": {
            "ollama_url": "http://unused",
            "ollama_model": "m",
            "embedding_workers": 1,
            "status_file": False,
            "chunking": {"max_tokens": 400, "overlap_fraction": 0.0},
        },
        # The legacy dense-only schema below (fastembed patched absent) is created
        # only on this explicit opt-out (#180).
        "search": {"hybrid": {"enabled": False}},
    }
    client = QdrantClient(":memory:")
    router = FakeRouter()
    embedder = MagicMock()
    embedder.embed_pdf_pages.side_effect = lambda path, page_nums: [
        {"png_bytes": b"PNG", "vectors": np.ones((4, 128), dtype=float)} for _ in page_nums
    ]
    embedder.save_page_cache.side_effect = lambda path, page, png: repo / f"p{page}.png"

    monkeypatch.setattr("carta.embed.embed._fastembed_available", lambda: False)
    monkeypatch.setattr("carta.embed.embed.get_embedding",
                        lambda text, **kw: _vec(text))
    monkeypatch.setattr("carta.embed.orchestrator.find_config", lambda: cfg_path)
    monkeypatch.setattr("carta.embed.orchestrator.make_client", lambda **kw: client)
    monkeypatch.setattr("carta.embed.visual_drain.make_client", lambda **kw: client)
    monkeypatch.setattr(repair, "make_client", lambda **kw: client)
    # Pages 1 and 2 are the image-heavy ones the text pass queues for the drain.
    monkeypatch.setattr("carta.embed.file_embed._mark_or_collect_visual_pages",
                        lambda classes, cfg, rel="": {VISUAL_PENDING_KEY: [1, 2]})
    monkeypatch.setattr("carta.embed.colpali.is_colpali_available", lambda: True)
    monkeypatch.setattr("carta.vision.router.SmartRouter", lambda cfg: router)
    monkeypatch.setattr("carta.embed.colpali.ColPaliEmbedder", lambda **kw: embedder)

    return {"repo": repo, "cfg": cfg, "client": client, "router": router, "pdf": pdf}


def _sidecar(env) -> dict:
    return read_sidecar(sidecar_path(env["pdf"], env["repo"])) or {}


def _edit_sidecar(env, **changes) -> None:
    sc_path = sidecar_path(env["pdf"], env["repo"])
    data = read_sidecar(sc_path) or {}
    for k, v in changes.items():
        if v is None:
            data.pop(k, None)
        else:
            data[k] = v
    sc_path.write_text(yaml.dump(data, sort_keys=False))


def _doc_points(env) -> int:
    return env["client"].count(collection_name(env["cfg"], "doc"), exact=True).count


def _drain_points(env) -> dict[int, int]:
    return carta.embed.visual_drain.visual_text_counts_from_qdrant(env["client"], env["cfg"], REL)


def _embed_and_drain(env, page1=2, page2=1) -> dict:
    result = carta.embed.orchestrator.run_embed_file(env["pdf"], env["cfg"], force=True)
    assert result["status"] == "ok"
    env["router"].outputs = {1: _ocr(page1, 1), 2: _ocr(page2, 2)}
    return carta.embed.visual_drain.run_visual_embed(env["repo"], env["cfg"])


def _assert_clean(env) -> dict:
    report = scan_corpus_integrity(env["cfg"], env["repo"], client=env["client"])
    assert report["count_mismatches"] == {}
    assert report["visual_count_mismatches"] == {}
    assert report["affected_files"] == []
    return report


def test_drained_pdf_scans_clean_and_repair_is_a_no_op(env):
    summary = _embed_and_drain(env, page1=2, page2=1)
    assert summary["pages_embedded"] == 2 and summary["pages_failed"] == 0

    sc = _sidecar(env)
    text_chunks = sc["chunk_count"]
    assert text_chunks > 0
    assert sc[VISUAL_TEXT_CHUNKS_KEY] == {1: 2, 2: 1}
    assert sc[VISUAL_DONE_KEY] == [1, 2] and sc[VISUAL_PENDING_KEY] == []
    # Qdrant holds the text pass AND the drain's OCR chunks — more than chunk_count.
    assert _doc_points(env) == text_chunks + 3

    _assert_clean(env)

    before_points = _doc_points(env)
    before_sc = _sidecar(env)
    out = repair.run_repair(env["repo"], env["cfg"], verbose=False)
    assert out["affected"] == 0 and out["repaired"] == 0 and out["visual_requeued"] == 0
    assert out["visual_text_recorded"] == 0
    assert _doc_points(env) == before_points
    assert _sidecar(env) == before_sc  # nothing re-queued, nothing re-embedded


def test_redrain_of_a_page_replaces_its_count_instead_of_adding(env):
    _embed_and_drain(env, page1=3, page2=1)
    text_chunks = _sidecar(env)["chunk_count"]

    # Re-queue page 1 (as `carta flag` or --retry-failed would); it now yields 1 chunk.
    _edit_sidecar(env, **{VISUAL_PENDING_KEY: [1], VISUAL_DONE_KEY: [2]})
    env["router"].outputs[1] = _ocr(1, 1)
    carta.embed.visual_drain.run_visual_embed(env["repo"], env["cfg"])

    assert _sidecar(env)[VISUAL_TEXT_CHUNKS_KEY] == {1: 1, 2: 1}
    assert _drain_points(env) == {1: 1, 2: 1}  # the two extra old chunks were swept
    assert _doc_points(env) == text_chunks + 2
    _assert_clean(env)

    # Same output again: idempotent IDs, same count.
    _edit_sidecar(env, **{VISUAL_PENDING_KEY: [1], VISUAL_DONE_KEY: [2]})
    carta.embed.visual_drain.run_visual_embed(env["repo"], env["cfg"])
    assert _sidecar(env)[VISUAL_TEXT_CHUNKS_KEY] == {1: 1, 2: 1}
    assert _doc_points(env) == text_chunks + 2
    _assert_clean(env)


def test_forced_text_reembed_resets_the_drain_count_with_its_points(env):
    _embed_and_drain(env)
    gen_before = _sidecar(env)["generation"]

    # A forced re-embed bumps the generation and sweeps every point it did not just
    # write — the drain's OCR points included — so the drain count restarts at {}.
    carta.embed.orchestrator.run_embed_file(env["pdf"], env["cfg"], force=True)
    sc = _sidecar(env)
    assert sc["generation"] == gen_before + 1
    assert sc[VISUAL_TEXT_CHUNKS_KEY] == {}
    assert _drain_points(env) == {}
    assert sc[VISUAL_PENDING_KEY] == [1, 2]
    report = scan_corpus_integrity(env["cfg"], env["repo"], client=env["client"])
    assert report["count_mismatches"] == {} and report["affected_files"] == []
    # (The _visual collection still holds the ColPali pages while visual_done is
    # empty until the re-drain; that is the existing visual-lane check, not #147.)

    carta.embed.visual_drain.run_visual_embed(env["repo"], env["cfg"])
    assert _sidecar(env)[VISUAL_TEXT_CHUNKS_KEY] == {1: 2, 2: 1}
    _assert_clean(env)


def test_old_sidecar_without_counts_is_not_flagged_and_repair_records_them(env):
    _embed_and_drain(env, page1=2, page2=1)
    points = _doc_points(env)
    # A sidecar written before the fix: the drain never recorded its OCR chunks.
    _edit_sidecar(env, **{VISUAL_TEXT_CHUNKS_KEY: None})

    report = _assert_clean(env)
    assert report["visual_text_untracked"] == {REL: {1: 2, 2: 1}}

    out = repair.run_repair(env["repo"], env["cfg"], verbose=False)
    assert out["affected"] == 0 and out["repaired"] == 0
    assert out["visual_text_recorded"] == 1
    assert _doc_points(env) == points  # nothing purged or re-embedded
    assert _sidecar(env)[VISUAL_TEXT_CHUNKS_KEY] == {1: 2, 2: 1}
    report = _assert_clean(env)
    assert report["visual_text_untracked"] == {}


def test_old_sidecar_drained_again_keeps_earlier_pages_in_its_count(env):
    _embed_and_drain(env, page1=2, page2=1)
    _edit_sidecar(env, **{VISUAL_TEXT_CHUNKS_KEY: None,
                          VISUAL_PENDING_KEY: [2], VISUAL_DONE_KEY: [1]})
    env["router"].outputs[2] = _ocr(2, 2)
    carta.embed.visual_drain.run_visual_embed(env["repo"], env["cfg"])
    # Page 1's earlier chunks were read from Qdrant, not dropped from the count.
    assert _sidecar(env)[VISUAL_TEXT_CHUNKS_KEY] == {1: 2, 2: 2}
    _assert_clean(env)


def test_genuine_mismatch_is_still_reported(env):
    _embed_and_drain(env)
    _edit_sidecar(env, **{VISUAL_TEXT_CHUNKS_KEY: {1: 5, 2: 1}})
    report = scan_corpus_integrity(env["cfg"], env["repo"], client=env["client"])
    mm = report["count_mismatches"][REL]
    assert mm["visual_text"] == {"sidecar": 6, "qdrant": 3}
    assert mm["text"]["sidecar"] == mm["text"]["qdrant"]
    assert report["affected_files"] == [REL]


def test_failed_descriptions_are_recorded_counted_and_retried(env):
    carta.embed.orchestrator.run_embed_file(env["pdf"], env["cfg"], force=True)
    router = env["router"]
    router.outputs = {1: _ocr(1, 1), 2: _ocr(1, 2)}
    router.failures = {2: [{"model": "vlm", "image_index": 1,
                            "error": "Ollama returned 400: request exceeds the available context size"}]}
    summary = carta.embed.visual_drain.run_visual_embed(env["repo"], env["cfg"])
    assert summary["descriptions_failed"] == 1
    assert summary["pages_with_failed_descriptions"] == 1
    sc = _sidecar(env)
    assert sc[VISUAL_DONE_KEY] == [1, 2]  # the page's other output was stored
    assert list(sc[VISUAL_FAILED_KEY]) == [2]
    assert sc[VISUAL_FAILED_KEY][2][0]["image_index"] == 1
    report = _assert_clean(env)
    assert report["visual_failed_pages"] == {REL: 1}

    # A plain drain leaves it alone; --retry-failed re-queues and clears it.
    assert carta.embed.visual_drain.run_visual_embed(env["repo"], env["cfg"])["pages_embedded"] == 0
    router.outputs[2] = _ocr(2, 2)
    summary = carta.embed.visual_drain.run_visual_embed(env["repo"], env["cfg"], retry_failed=True)
    assert summary["pages_requeued"] == 1 and summary["pages_embedded"] == 1
    assert summary["descriptions_failed"] == 0
    sc = _sidecar(env)
    assert sc[VISUAL_FAILED_KEY] == {}
    assert sc[VISUAL_DONE_KEY] == [1, 2]
    assert sc[VISUAL_TEXT_CHUNKS_KEY] == {1: 1, 2: 2}
    _assert_clean(env)


def test_page_whose_every_call_failed_keeps_its_earlier_chunks(env):
    _embed_and_drain(env, page1=2, page2=1)
    points = _doc_points(env)
    _edit_sidecar(env, **{VISUAL_PENDING_KEY: [1], VISUAL_DONE_KEY: [2]})
    env["router"].outputs[1] = []
    env["router"].failures = {1: [{"model": "ocr", "image_index": 0, "error": "timeout"}]}
    carta.embed.visual_drain.run_visual_embed(env["repo"], env["cfg"])
    sc = _sidecar(env)
    assert sc[VISUAL_TEXT_CHUNKS_KEY] == {1: 2, 2: 1}
    assert _doc_points(env) == points
    assert list(sc[VISUAL_FAILED_KEY]) == [1]
    _assert_clean(env)


def test_page_that_now_yields_nothing_drops_its_old_chunks(env):
    _embed_and_drain(env, page1=2, page2=1)
    _edit_sidecar(env, **{VISUAL_PENDING_KEY: [1], VISUAL_DONE_KEY: [2]})
    env["router"].outputs[1] = []
    carta.embed.visual_drain.run_visual_embed(env["repo"], env["cfg"])
    assert _sidecar(env)[VISUAL_TEXT_CHUNKS_KEY] == {2: 1}
    assert _drain_points(env) == {2: 1}
    _assert_clean(env)
