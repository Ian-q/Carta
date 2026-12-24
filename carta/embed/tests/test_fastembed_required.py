"""fastembed missing must never be silent (#180).

Without fastembed a new collection used to be created dense-only for good, and a
hybrid collection searched without it returned 0 hits with no message. fastembed is
now a hard dependency; the guards below cover the installs where it is still
missing anyway (a ``--no-deps`` upgrade, a broken onnxruntime, an offline first run).
"""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from carta.embed import embed as embed_mod
import carta.embed.orchestrator
import carta.search.hybrid


REPO_ROOT = Path(__file__).resolve().parents[3]


def test_fastembed_is_a_hard_dependency():
    text = (REPO_ROOT / "pyproject.toml").read_text()
    deps = re.search(r"^dependencies = \[(.*?)^\]", text, re.S | re.M)
    assert deps, "no [project].dependencies list in pyproject.toml"
    assert re.search(r'"fastembed>=', deps.group(1)), (
        "fastembed must be in [project].dependencies so a plain install gets hybrid search"
    )


# --------------------------------------------------------------------------- creation


def test_ensure_collection_refuses_dense_only_without_fastembed():
    client = MagicMock()
    client.collection_exists.return_value = False
    with patch("carta.embed.embed._fastembed_available", return_value=False):
        with pytest.raises(embed_mod.HybridUnavailableError) as exc:
            embed_mod.ensure_collection(client, "demo_doc")
    msg = str(exc.value)
    assert "fastembed" in msg and "demo_doc" in msg
    assert "hybrid.enabled" in msg  # names the explicit opt-out
    client.create_collection.assert_not_called()


def test_ensure_collection_creates_dense_only_when_explicitly_allowed():
    client = MagicMock()
    client.collection_exists.return_value = False
    with patch("carta.embed.embed._fastembed_available", return_value=False):
        embed_mod.ensure_collection(client, "demo_doc", allow_dense_only=True)
    kwargs = client.create_collection.call_args.kwargs
    assert "sparse_vectors_config" not in kwargs


def test_ensure_collection_leaves_existing_collection_alone_without_fastembed():
    client = MagicMock()
    client.collection_exists.return_value = True
    with patch("carta.embed.embed._fastembed_available", return_value=False):
        embed_mod.ensure_collection(client, "demo_doc")  # must not raise
    client.create_collection.assert_not_called()


@pytest.mark.parametrize("cfg, allowed", [
    ({}, False),
    ({"search": {}}, False),
    ({"search": {"hybrid": {"enabled": True}}}, False),
    ({"search": {"hybrid": {"enabled": False}}}, True),
])
def test_dense_only_allowed_follows_hybrid_enabled(cfg, allowed):
    assert embed_mod.dense_only_allowed(cfg) is allowed


def test_upsert_refuses_new_dense_only_collection_by_default():
    client = MagicMock()
    client.collection_exists.return_value = False
    cfg = {"embed": {"ollama_model": "m", "ollama_url": "http://x"},
           "qdrant_url": "http://x", "project_name": "demo"}
    chunks = [{"text": "hello", "doc_type": "reference", "file_path": "a.md",
               "chunk_index": 0, "slug": "a"}]
    with patch("carta.embed.embed._fastembed_available", return_value=False):
        with pytest.raises(embed_mod.HybridUnavailableError):
            embed_mod.upsert_chunks(chunks, cfg, client=client, collection="demo_doc")
    client.create_collection.assert_not_called()


def test_upsert_creates_dense_only_collection_when_hybrid_disabled():
    client = MagicMock()
    client.collection_exists.return_value = False
    cfg = {"embed": {"ollama_model": "m", "ollama_url": "http://x"},
           "qdrant_url": "http://x", "project_name": "demo",
           "search": {"hybrid": {"enabled": False}}}
    chunks = [{"text": "hello", "doc_type": "reference", "file_path": "a.md",
               "chunk_index": 0, "slug": "a"}]
    with patch("carta.embed.embed._fastembed_available", return_value=False), \
         patch("carta.embed.embed.collection_is_hybrid", return_value=False), \
         patch("carta.embed.embed.get_embedding", return_value=[0.1] * 768):
        embed_mod.upsert_chunks(chunks, cfg, client=client, collection="demo_doc")
    assert "sparse_vectors_config" not in client.create_collection.call_args.kwargs


# --------------------------------------------------------------------------- search


def _pt(pid, score):
    return SimpleNamespace(id=pid, score=score, payload={"file_path": f"{pid}.md"})


def test_lane_queries_fall_back_to_dense_when_sparse_encoder_missing(capsys):
    """A hybrid collection searched without fastembed used to raise inside the
    per-collection try and be skipped: 0 hits, no message. It must return the dense
    lane and say so."""
    client = MagicMock()
    client.query_points.return_value = SimpleNamespace(points=[_pt("a", 0.9), _pt("b", 0.8)])
    carta.search.hybrid._SPARSE_FALLBACK_WARNED.clear()
    with patch("carta.search.hybrid.embed_sparse_query",
                      side_effect=ImportError("No module named 'fastembed'")):
        dense, sparse = carta.search.hybrid._lane_queries(
            client, "demo_doc", "query", [0.0] * 768, 40, "Qdrant/bm25")
    assert [p.id for p in dense] == ["a", "b"]
    assert sparse == []
    assert client.query_points.call_count == 1  # dense lane only
    err = capsys.readouterr().err
    assert "demo_doc" in err and "dense-only" in err and "fastembed" in err


def test_sparse_fallback_notice_prints_once_per_collection(capsys):
    client = MagicMock()
    client.query_points.return_value = SimpleNamespace(points=[_pt("a", 0.9)])
    carta.search.hybrid._SPARSE_FALLBACK_WARNED.clear()
    with patch("carta.search.hybrid.embed_sparse_query", side_effect=RuntimeError("offline")):
        for _ in range(3):
            carta.search.hybrid._lane_queries(client, "demo_doc", "q", [0.0] * 768, 40, "Qdrant/bm25")
    assert capsys.readouterr().err.count("dense-only") == 1


def test_hybrid_query_collection_returns_dense_hits_without_fastembed(capsys):
    client = MagicMock()
    client.query_points.return_value = SimpleNamespace(points=[_pt("a", 0.9), _pt("b", 0.8)])
    carta.search.hybrid._SPARSE_FALLBACK_WARNED.clear()
    with patch("carta.search.hybrid.embed_sparse_query", side_effect=ImportError("fastembed")):
        fused = carta.search.hybrid._hybrid_query_collection(
            client, "demo_doc", "q", [0.0] * 768, 5, prefetch_limit=40,
            bm25_model="Qdrant/bm25")
    assert [e["point"].id for e in fused] == ["a", "b"]
    assert fused[0]["ranks"] == {"dense": 0, "sparse": None}
    assert fused[0]["dense_score"] == 0.9


def test_run_embed_reports_refusal_instead_of_traceback(tmp_path, monkeypatch, capsys):
    """`carta embed` on a fresh project without fastembed stops with the reason in
    summary['errors'] and on stderr, before touching any sidecar."""
    client = MagicMock()
    client.collection_exists.return_value = False
    monkeypatch.setattr("carta.embed.orchestrator.QdrantClient", lambda **kw: client)
    monkeypatch.setattr("carta.embed.embed._fastembed_available", lambda: False)
    monkeypatch.setattr("carta.embed.orchestrator.migrate_sidecars", lambda *a, **k: None)
    monkeypatch.setattr("carta.embed.orchestrator._warn_junk_sidecars", lambda *a, **k: None)
    cfg = {"project_name": "demo", "qdrant_url": "http://x", "docs_root": "docs/",
           "embed": {"ollama_model": "m", "ollama_url": "http://x"}}
    summary = carta.embed.orchestrator.run_embed(tmp_path, cfg)
    assert summary["errors"] and "fastembed" in summary["errors"][0]
    assert "fastembed" in capsys.readouterr().err
    client.create_collection.assert_not_called()
