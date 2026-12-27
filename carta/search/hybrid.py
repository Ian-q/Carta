"""Hybrid retrieval primitives shared by search and focus.

Query embedding, the dense and BM25 lane queries, client-side Reciprocal Rank
Fusion over the two lanes (so per-lane ranks survive for tracing and the recall
hook's gate), and the text-hit dict every text producer builds.
"""

import sys

from qdrant_client import QdrantClient
from qdrant_client import models as qmodels
from qdrant_client.models import Filter

from carta.config import query_ollama_url
from carta.embed.embed import (
    get_embedding,
    DENSE_VECTOR_NAME,
    SPARSE_VECTOR_NAME,
)
from carta.embed.sparse import embed_sparse_query


# Qdrant's server-side RRF uses k=2. Client-side fusion starts here to preserve
# ordering exactly; see docs/archive/superpowers/specs/2026-08-09-retrieval-path-repair-
# and-tracing-design.md Component 2.
QDRANT_RRF_K = 2


# Collections whose dense-only fallback was already announced in this process: one
# notice per collection, not one per query (the MCP server is long-lived).
_SPARSE_FALLBACK_WARNED: set = set()


def _warn_sparse_fallback(coll_name: str, exc: Exception) -> None:
    if coll_name in _SPARSE_FALLBACK_WARNED:
        return
    _SPARSE_FALLBACK_WARNED.add(coll_name)
    print(
        f"Warning: BM25 lane unavailable for {coll_name} ({type(exc).__name__}: {exc}) — "
        f"searching dense-only. Hybrid search needs fastembed and its Qdrant/bm25 "
        f"model; run `carta doctor` to check.",
        file=sys.stderr, flush=True,
    )


def _lane_queries(client: QdrantClient, coll_name: str, query: str, dense_vec: list[float],
                  prefetch_limit: int, bm25_model: str,
                  query_filter: Filter | None = None,
                  sparse_hyde: tuple[str, int] | None = None) -> tuple[list, list]:
    """Query the dense and sparse lanes separately and return both point lists.

    ``sparse_hyde`` — ``(hypothetical, query_repeat)``, set only when
    ``search.hyde.sparse`` is on — adds a caller-written hypothetical to the BM25
    query (``carta/search/hyde.py::sparse_blend``, #162). None sends the raw query.

    When the BM25 query cannot be encoded — fastembed missing, or its model not
    loadable (offline first run, reaped cache) — the sparse lane comes back empty
    and a one-line notice goes to stderr, so the search degrades to dense-only
    instead of raising into the caller's per-collection ``except`` and returning
    0 hits with no message (#180).
    """
    try:
        sv = embed_sparse_query(query, model_name=bm25_model)
        if sparse_hyde is not None:
            from carta.search import hyde
            hypothetical, repeat = sparse_hyde
            sv = hyde.sparse_blend(
                sv, embed_sparse_query(hypothetical, model_name=bm25_model), repeat)
    except Exception as e:  # ImportError, model download/load failure, ...
        sv = None
        _warn_sparse_fallback(coll_name, e)
    dense_resp = client.query_points(
        collection_name=coll_name, query=dense_vec, using=DENSE_VECTOR_NAME,
        limit=prefetch_limit, query_filter=query_filter, with_payload=True,
    )
    if sv is None:
        return dense_resp.points, []
    sparse_resp = client.query_points(
        collection_name=coll_name,
        query=qmodels.SparseVector(indices=sv.indices, values=sv.values),
        using=SPARSE_VECTOR_NAME, limit=prefetch_limit,
        query_filter=query_filter, with_payload=True,
    )
    return dense_resp.points, sparse_resp.points


def _fuse_lanes(dense_points, sparse_points, top_n: int,
                k: int = QDRANT_RRF_K) -> list[dict]:
    """Reciprocal Rank Fusion over two lanes, returning ranks alongside scores.

    Mirrors Qdrant's server-side RRF at k=2. A point present in only one lane is
    admitted with the other lane recorded as None — dropping it would be a silent
    recall bug.

    Each entry also carries `dense_score`: the dense lane's RAW cosine for that
    point, or None when the dense lane never returned it. The fused score is a
    rank artifact whose scale depends on k and lane count and says nothing about
    whether a result matches the query; the dense cosine is the one absolute
    relevance measure on this path, and the recall hook's gate needs it (a rank
    is relative to the result set, so it cannot express "all of these are bad").
    Recording it does not affect ordering.
    """
    acc: dict = {}
    for lane, points in (("dense", dense_points), ("sparse", sparse_points)):
        for rank, p in enumerate(points):
            entry = acc.setdefault(
                p.id, {"point": p, "score": 0.0, "dense_score": None,
                       "ranks": {"dense": None, "sparse": None}})
            entry["score"] += 1.0 / (k + rank)
            entry["ranks"][lane] = rank
            if lane == "dense":
                entry["dense_score"] = p.score
    fused = sorted(acc.values(), key=lambda e: (-e["score"], str(e["point"].id)))
    return fused[:top_n]


def _hybrid_query_collection(client, coll_name, query, dense_vec, top_n,
                              prefetch_limit, bm25_model, query_filter=None,
                              rrf_k: int = QDRANT_RRF_K,
                              sparse_hyde: tuple[str, int] | None = None):
    """Run a hybrid BM25+dense query, fused client-side so per-lane ranks are available.

    Fetches `prefetch_limit` candidates from each of the dense and sparse
    indexes, then fuses them with Reciprocal Rank Fusion (matching Qdrant's
    server-side RRF at k=2) and returns the top `top_n` results.

    `top_n` controls how many fused results are returned. When reranking is
    enabled, callers should pass `fetch_limit` (= candidate_pool) here so that
    the reranker has a wide enough pool to promote lower-ranked relevant
    documents.

    `query_filter` (optional) is applied to BOTH lanes so the filter takes
    effect before fusion (used by run_focus to scope to one file).

    `sparse_hyde` (optional) is passed to `_lane_queries`; see there.

    Returns a list of dicts: `{"point": <qdrant point>, "score": float,
    "ranks": {"dense": int | None, "sparse": int | None},
    "dense_score": float | None}`.
    """
    dense_points, sparse_points = _lane_queries(
        client, coll_name, query, dense_vec, prefetch_limit, bm25_model, query_filter,
        sparse_hyde=sparse_hyde,
    )
    return _fuse_lanes(dense_points, sparse_points, top_n, rrf_k)


def _visual_collection_ready(client, coll_name: str) -> bool:
    """True when the visual collection exists and holds at least one point.

    Used to auto-gate visual search: in the default (auto) mode we only pay the
    ColPali model load + query embed when there's actually something to search.
    Any error (missing collection, transport failure) is treated as not-ready.
    """
    try:
        info = client.get_collection(coll_name)
    except Exception:
        return False
    count = getattr(info, "points_count", None)
    return bool(count and count > 0)


def _text_source(payload: dict) -> str:
    """Classify a hit's provenance from existing payload fields.

    The tier reflects TRANSCRIPTION vs INTERPRETATION: glm-ocr transcribes visible text
    (reliable, no fabrication) on both structured-text and flattened/scanned pages, so all
    glm-ocr output is "ocr_table" (trusted); llava *describes/infers* diagrams, so it is
    "ocr_visual" (doubted). "text_layer" is real PDF text (trusted). An unmarked
    image_description chunk defaults to ocr_visual because the embed pipeline's legacy
    model_used fallback is llava.
    """
    if payload.get("doc_type") != "image_description":
        return "text_layer"
    model = (payload.get("model_used") or "").lower()
    content = (payload.get("content_type") or "").lower()
    if "glm" in model or content == "structured_text":
        return "ocr_table"
    return "ocr_visual"


def _text_hit(payload: dict, score: float, lane_ranks: dict | None,
              dense_score: float | None = None) -> dict:
    """Build a text-collection hit dict from a Qdrant point's payload.

    Shared by the hybrid (per-lane ranks known) and non-hybrid/legacy
    (``lane_ranks=None``) branches in both ``run_search`` and ``_focus_deep``,
    so the file_path/slug fallback, the page/page_num fallback, and the
    `_text_source` classification stay in lockstep across all four call sites
    instead of drifting independently.

    ``dense_score`` is the dense lane's raw cosine (see ``_fuse_lanes``), the
    hybrid path's only absolute relevance signal. Like ``lane_ranks`` it is
    optional and may be None: the legacy branches have no lane to attribute a
    score to, and the visual and MCP producers build their hit dicts inline
    without either key. Every consumer must therefore use ``.get()``.
    """
    return {
        "score": score,
        "lane_ranks": lane_ranks,
        "dense_score": dense_score,
        "source": payload.get("file_path", payload.get("slug", "")),
        "excerpt": payload.get("text", ""),
        "type": "text",
        "doc_type": payload.get("doc_type", ""),
        "page": payload.get("page") or payload.get("page_num"),
        "section_heading": payload.get("section_heading", ""),
        "text_source": _text_source(payload),
    }


class QueryEmbeddingError(RuntimeError):
    """The search query (or its HyDE hypothetical) could not be embedded: the
    embedding backend is down or misconfigured. A RuntimeError, so callers that catch
    RuntimeError keep working; the MCP tool tells it apart from a Qdrant failure (#79)."""


def _embed_query_or_raise(query: str, cfg: dict, collections: list[str],
                          timeout: float | None = None) -> list[float] | None:
    """Embed the text query ONCE, before any per-collection loop.

    Returns the query vector, or None when there are no text collections to search
    (visual-only). A failure raises an actionable RuntimeError rather than being
    swallowed by the per-collection handler as a missing collection — otherwise a
    dead/misconfigured Ollama backend is reported as "no results / nothing
    embedded", sending the user to re-embed a healthy corpus (#79).

    ``timeout`` is an optional per-request budget from a caller on a latency-critical
    path (issue #106). When None the kwarg is omitted entirely rather than forwarded
    as None — requests treats ``timeout=None`` as "wait forever", so passing it
    through would silently REMOVE get_embedding's 60s ceiling instead of keeping it.
    """
    if not any(not c.endswith("_visual") for c in collections):
        return None
    ollama_url = query_ollama_url(cfg)
    model = cfg["embed"]["ollama_model"]
    kwargs = {"ollama_url": ollama_url, "model": model, "prefix": "search_query: "}
    if timeout is not None:
        kwargs["timeout"] = timeout
    try:
        return get_embedding(query, **kwargs)
    except Exception as e:
        raise QueryEmbeddingError(
            f"Could not embed the query — is Ollama running at {ollama_url} and the "
            f"'{model}' model pulled? Run: carta doctor\n(Detail: {e})"
        ) from e
