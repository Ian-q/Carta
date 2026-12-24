import pytest

import os

# These tests exercise the real fastembed BM25 model, which downloads Qdrant/bm25
# from the Hugging Face hub on first use. fastembed is a core dependency now (#180),
# so CI has it — but tests must never touch the network, so they run only on request:
# CARTA_REAL_MODEL_TESTS=1 pytest carta/embed/tests/test_sparse.py
if not os.environ.get("CARTA_REAL_MODEL_TESTS"):
    pytest.skip("loads the real BM25 model (network); set CARTA_REAL_MODEL_TESTS=1",
                allow_module_level=True)
pytest.importorskip("fastembed", reason="fastembed not installed")

from carta.embed.sparse import embed_sparse_document, embed_sparse_query, SparseVec


def test_sparse_document_returns_aligned_indices_and_values():
    sv = embed_sparse_document("the serial bridge runs at 921600 baud")
    assert isinstance(sv, SparseVec)
    assert len(sv.indices) == len(sv.values)
    assert len(sv.indices) > 0
    assert all(v >= 0 for v in sv.values)


def test_sparse_query_shape_matches():
    sv = embed_sparse_query("serial bridge baud rate")
    assert isinstance(sv, SparseVec)
    assert len(sv.indices) == len(sv.values)


def test_underscore_identifier_query_shares_tokens_with_document():
    """Spreadsheet retrieval leans on BM25 matching identifiers like
    SIGNAL_TEMP verbatim. Pin that the fastembed Qdrant/bm25 tokenizer
    gives a whole-identifier query and the document overlapping token
    indices. (Fragment queries like "TMS" do NOT match — the tokenizer
    hashes identifiers whole rather than splitting on underscores; see
    docs/field-notes.md.)"""
    pytest.importorskip("fastembed")
    from carta.embed.sparse import embed_sparse_document, embed_sparse_query
    doc = embed_sparse_document(
        "Signal: BMS_PackVoltage, BMS_PackCurrent, SIGNAL_TEMP, TMS_FlowRate")
    qv = embed_sparse_query("SIGNAL_TEMP")
    overlap = set(qv.indices) & set(doc.indices)
    assert overlap, "query 'SIGNAL_TEMP' shares no BM25 tokens with the document"
