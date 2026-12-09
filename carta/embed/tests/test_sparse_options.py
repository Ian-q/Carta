"""#159: BM25 avg_len from config, and optional whole-identifier tokens.

fastembed is replaced by a fake module, so these run without the [hybrid] extra
and without a model download. All identifiers below are fictional.
"""
import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from carta.embed import sparse
from carta.embed.sparse import (
    SparseVec,
    document_kwargs,
    embed_sparse_document,
    embed_sparse_query,
    whole_identifier_id,
    whole_identifier_tokens,
)


class _FakeModel:
    """Stands in for SparseTextEmbedding: one token per whitespace word."""

    def __init__(self):
        self.model = None

    def embed(self, texts):
        for t in texts:
            words = t.split()
            yield SimpleNamespace(indices=list(range(len(words))), values=[0.5] * len(words))

    def query_embed(self, texts):
        for t in texts:
            words = t.split()
            yield SimpleNamespace(indices=list(range(len(words))), values=[1.0] * len(words))


@pytest.fixture
def fake_fastembed(monkeypatch):
    ctor = MagicMock(side_effect=lambda **kw: _FakeModel())
    mod = types.ModuleType("fastembed")
    mod.SparseTextEmbedding = ctor
    monkeypatch.setitem(sys.modules, "fastembed", mod)
    sparse._model.cache_clear()
    yield ctor
    sparse._model.cache_clear()


# --- whole-identifier tokenization -------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("Order part XY1234-Q1 today.", ["xy1234-q1"]),
    ("Write 0x1A2B3C4D to the register", ["0x1a2b3c4d"]),
    ("see src/parser/frame.py.", ["src/parser/frame.py", "frame.py"]),
    ("host 10.0.0.1 on rev v2", ["10.0.0.1", "v2"]),
])
def test_identifiers_come_out_whole(text, expected):
    assert whole_identifier_tokens(text) == expected


def test_plain_words_numbers_and_hyphenated_words_are_not_identifiers():
    assert whole_identifier_tokens("a real-time loop ran 2048 times") == []


# --- default path is unchanged -------------------------------------------------

def test_defaults_build_the_model_exactly_as_before(fake_fastembed):
    embed_sparse_document("part XY1234-Q1")
    fake_fastembed.assert_called_once_with(model_name="Qdrant/bm25")


def test_option_off_leaves_vectors_unchanged(fake_fastembed):
    text = "part XY1234-Q1 at 0x1A2B3C4D in src/parser/frame.py"
    base = _FakeModel()
    want_doc = next(base.embed([text]))
    want_q = next(base.query_embed([text]))
    doc = embed_sparse_document(text)
    q = embed_sparse_query(text)
    assert (doc.indices, doc.values) == (list(want_doc.indices), list(want_doc.values))
    assert (q.indices, q.values) == (list(want_q.indices), list(want_q.values))


def test_query_kwargs_empty_unless_enabled():
    assert sparse.query_kwargs({}) == {}
    assert sparse.query_kwargs({"bm25_avg_len": 400}) == {}
    assert sparse.query_kwargs({"bm25_whole_identifiers": True}) == {"whole_identifiers": True}


def test_document_kwargs_empty_config_is_model_name_only():
    assert document_kwargs({}) == {"model_name": "Qdrant/bm25"}
    assert document_kwargs({"search": {"hybrid": {"bm25_whole_identifiers": False}}}) == {
        "model_name": "Qdrant/bm25"}


# --- avg_len reaches fastembed --------------------------------------------------

def test_avg_len_reaches_the_fastembed_constructor(fake_fastembed):
    cfg = {"search": {"hybrid": {"bm25_model": "Qdrant/bm25", "bm25_avg_len": 430}}}
    embed_sparse_document("some text", **document_kwargs(cfg))
    fake_fastembed.assert_called_once_with(model_name="Qdrant/bm25", avg_len=430.0)


def test_avg_len_must_be_positive():
    with pytest.raises(ValueError):
        document_kwargs({"search": {"hybrid": {"bm25_avg_len": 0}}})


# --- whole identifiers on -------------------------------------------------------

def test_option_on_appends_whole_tokens_matching_between_doc_and_query(fake_fastembed):
    doc_text = "Swap XY1234-Q1 then flash 0x1A2B3C4D per src/parser/frame.py"
    doc = embed_sparse_document(doc_text, whole_identifiers=True)
    base_n = len(doc_text.split())
    assert doc.indices[:base_n] == list(range(base_n)), "base tokens must be kept as-is"
    extra = set(doc.indices[base_n:])
    for tok in ("xy1234-q1", "0x1a2b3c4d", "src/parser/frame.py", "frame.py"):
        assert whole_identifier_id(tok) in extra
    assert all(v > 0 for v in doc.values)

    q = embed_sparse_query("where is xy1234-q1", whole_identifiers=True)
    assert whole_identifier_id("xy1234-q1") in q.indices
    assert set(q.indices) & extra == {whole_identifier_id("xy1234-q1")}
    q2 = embed_sparse_query("open frame.py", whole_identifiers=True)
    assert whole_identifier_id("frame.py") in set(q2.indices) & extra


def test_whole_identifier_id_is_stable_and_31_bit():
    a = whole_identifier_id("xy1234-q1")
    assert a == whole_identifier_id("xy1234-q1")
    assert 0 <= a < 2 ** 31
    assert a != whole_identifier_id("xy1234-q2")


def test_document_kwargs_enables_whole_identifiers_at_index_time(monkeypatch):
    """upsert_chunks passes the config's options into the document encoder."""
    from carta.embed import embed as embed_mod

    seen = {}

    def fake_doc(text, **kw):
        seen.update(kw)
        return SparseVec(indices=[1], values=[0.5])

    monkeypatch.setattr(sparse, "embed_sparse_document", fake_doc)
    monkeypatch.setattr(embed_mod, "collection_is_hybrid", lambda c, n: True)
    monkeypatch.setattr(embed_mod, "ensure_collection", lambda c, n: None)
    monkeypatch.setattr(embed_mod, "get_embedding",
                        lambda *a, **k: [0.0] * embed_mod.VECTOR_DIM)
    cfg = {"project_name": "proj", "qdrant_url": "http://x",
           "embed": {"ollama_url": "http://o", "ollama_model": "m", "embedding_workers": 1},
           "search": {"hybrid": {"bm25_avg_len": 400, "bm25_whole_identifiers": True}}}
    chunk = {"text": "part XY1234-Q1", "file_path": "a.md", "slug": "a", "chunk_index": 0,
             "doc_type": "reference"}
    embed_mod.upsert_chunks([chunk], cfg, client=MagicMock())
    assert seen == {"model_name": "Qdrant/bm25", "avg_len": 400.0, "whole_identifiers": True}


def test_query_path_forwards_whole_identifiers(monkeypatch):
    from carta.embed import pipeline

    seen = []
    monkeypatch.setattr(pipeline, "embed_sparse_query",
                        lambda q, **kw: seen.append(kw) or SparseVec([1], [1.0]))
    client = MagicMock()
    client.query_points.return_value = MagicMock(points=[])
    pipeline._hybrid_query_collection(client, "c", "q", [0.0] * 768, 5,
                                      prefetch_limit=10, bm25_model="Qdrant/bm25")
    pipeline._hybrid_query_collection(client, "c", "q", [0.0] * 768, 5,
                                      prefetch_limit=10, bm25_model="Qdrant/bm25",
                                      whole_identifiers=True)
    assert seen == [{"model_name": "Qdrant/bm25"},
                    {"model_name": "Qdrant/bm25", "whole_identifiers": True}]


def test_measure_avg_len_falls_back_without_fastembed_internals(fake_fastembed):
    # The fake model has no Bm25 internals, so the \w+ count is used.
    assert sparse.measure_avg_len(["a b c", "d e f g h", "  "]) == 4.0
