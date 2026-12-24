"""Local BM25 sparse encoder via fastembed (ONNX, CPU, no API key).

Model is loaded lazily and cached. Document and query share the model; Qdrant
applies the IDF modifier server-side (set on the collection), so we ship raw
term frequencies here.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

DEFAULT_BM25_MODEL = "Qdrant/bm25"


def bm25_model_for(cfg: dict) -> str:
    """The sparse model ``search.hybrid.bm25_model`` names, else the default.

    The one place both sides read it: a document encoded with one model and a
    query with another share no term indices, so the BM25 lane matches nothing
    useful (#159). Indexing and every query path go through this.
    """
    hybrid = ((cfg or {}).get("search") or {}).get("hybrid") or {}
    return hybrid.get("bm25_model") or DEFAULT_BM25_MODEL


@dataclass
class SparseVec:
    indices: list[int]
    values: list[float]


@lru_cache(maxsize=4)
def _model(model_name: str):
    from fastembed import SparseTextEmbedding
    return SparseTextEmbedding(model_name=model_name)


def _to_sparsevec(emb) -> SparseVec:
    return SparseVec(indices=[int(i) for i in emb.indices],
                     values=[float(v) for v in emb.values])


def embed_sparse_document(text: str, model_name: str = DEFAULT_BM25_MODEL) -> SparseVec:
    return _to_sparsevec(next(iter(_model(model_name).embed([text]))))


def embed_sparse_query(text: str, model_name: str = DEFAULT_BM25_MODEL) -> SparseVec:
    return _to_sparsevec(next(iter(_model(model_name).query_embed([text]))))
