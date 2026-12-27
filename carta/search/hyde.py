"""HyDE — blend a caller-written hypothetical answer into the dense query vector.

A short question and a long passage sit in different regions of embedding space. A
hypothetical answer — it need not be correct — is shaped like the passage, so blending it
in pulls the dense lane toward documents that read like the answer. Measured on the
84-query proj-a set: +0.24 MRR on the dense-only MCP path with Claude-written
hypotheticals, while a local 9b writer did not help — so Carta never writes one itself;
the caller (Claude, via MCP or the /doc-search skill) does.
See docs/archive/superpowers/specs/2026-09-21-hyde-hypothetical-query-design.md.

Optionally (``search.hyde.sparse``, off by default; #162) the hypothetical also feeds the
BM25 lane, query2doc-style: the query counted ``sparse_query_repeat`` times plus the
hypothetical once, so its vocabulary widens the keyword match. See ``sparse_blend``.
"""
from __future__ import annotations

import math

from carta.embed.embed import get_embedding
from carta.embed.sparse import SparseVec

# A hypothetical is shaped like a document, so it is embedded as one.
HYPOTHETICAL_PREFIX = "search_document: "

# How many times the query counts against the hypothetical's one. query2doc repeats the
# query 5 times; on the 84-query set 1 was the best repeat >= 1, and the gain shrinks steadily
# as the repeat grows and is gone by 20 (#162). It is the edge of the allowed range, not an
# optimum: the hypothetical alone (repeat 0) scored a little higher, MRR 0.817 vs 0.787, a
# difference within noise (+0.030, 95% CI -0.016..+0.077). It is not offered because it drops
# the user's own terms from the keyword query, so an off-topic hypothetical would take the
# lane over completely.
DEFAULT_SPARSE_QUERY_REPEAT = 1


def usable(hypothetical: str | None) -> bool:
    """True when there is an actual passage to blend (None / blank means no HyDE)."""
    return bool(hypothetical and hypothetical.strip())


def _unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def blend(query_vec: list[float], hyp_vec: list[float]) -> list[float]:
    """Equal-weight mean of the two unit vectors, renormalised.

    Keeping the question in the vector bounds the downside of an off-topic hypothetical:
    with a weak (local 9b) writer this was the only blend whose effect did not go negative.
    """
    q, h = _unit(query_vec), _unit(hyp_vec)
    return _unit([a + b for a, b in zip(q, h)])


def embed_hypothetical(text: str, ollama_url: str, model: str,
                       timeout: float | None = None) -> list[float]:
    """Embed a hypothetical answer with the document prefix.

    ``timeout`` is omitted rather than forwarded as None: requests treats timeout=None as
    "wait forever", which would remove get_embedding's ceiling (issue #106).
    """
    kwargs = {"ollama_url": ollama_url, "model": model, "prefix": HYPOTHETICAL_PREFIX}
    if timeout is not None:
        kwargs["timeout"] = timeout
    return get_embedding(text, **kwargs)


def sparse_settings(cfg: dict, override: bool | None = None) -> int | None:
    """The query repeat count when the hypothetical should reach the BM25 lane, else None.

    ``override`` (the CLI's --hyde-sparse / --no-hyde-sparse) wins over
    ``search.hyde.sparse``.
    """
    hyde_cfg = (cfg.get("search") or {}).get("hyde") or {}
    enabled = hyde_cfg.get("sparse", False) if override is None else override
    if not enabled:
        return None
    return hyde_cfg.get("sparse_query_repeat", DEFAULT_SPARSE_QUERY_REPEAT)


def sparse_blend(query_sv: SparseVec, hyp_sv: SparseVec, repeat: int) -> SparseVec:
    """Weighted sum of two sparse query vectors: ``repeat`` x query + 1 x hypothetical.

    This is query2doc's "query repeated n times + pseudo-document", done on the vectors
    rather than the text. It has to be: fastembed's ``Qdrant/bm25`` query encoder keeps
    each distinct token once with weight 1.0, so repeating the query *text* would change
    nothing. Terms in both add up, so a word the question and the hypothetical share
    outweighs either's own.
    """
    weights: dict[int, float] = {}
    for i, v in zip(query_sv.indices, query_sv.values):
        weights[i] = weights.get(i, 0.0) + repeat * v
    for i, v in zip(hyp_sv.indices, hyp_sv.values):
        weights[i] = weights.get(i, 0.0) + v
    return SparseVec(indices=list(weights), values=list(weights.values()))
