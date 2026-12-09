"""Local BM25 sparse encoder via fastembed (ONNX, CPU, no API key).

Model is loaded lazily and cached. Document and query share the model; Qdrant
applies the IDF modifier server-side (set on the collection), so we ship raw
term frequencies here.

Two opt-in knobs (#159), both under ``search.hybrid`` in the config and both
off by default — with neither set, the vectors are exactly fastembed's own:

- ``bm25_avg_len``: the corpus mean document length (in BM25 tokens) passed to
  fastembed's ``Bm25(avg_len=...)``. fastembed assumes 256; measure yours with
  ``python -m carta.embed.sparse avg-len``. Only the document side uses it.
- ``bm25_whole_identifiers``: also emit each identifier-like string (part
  numbers, hex, dotted versions, file paths) as one whole, lowercased, unstemmed
  token, so ``XY1234-Q1`` can match as itself and not only as ``xy1234`` + ``q1``.
  The extra tokens are hashed by :func:`whole_identifier_id` on both the
  document and the query side, so they only ever meet each other.

Changing either setting changes the stored sparse vectors: re-index (re-embed)
the collections afterwards, or document and query vectors disagree.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from functools import lru_cache

DEFAULT_BM25_MODEL = "Qdrant/bm25"

# fastembed's Bm25 defaults, used to weight the whole-identifier tokens with the
# same saturation curve as the base tokens. Carta does not override k or b.
BM25_K = 1.2
BM25_B = 0.75
FASTEMBED_DEFAULT_AVG_LEN = 256.0

# A candidate is word runs joined by separator runs; the regex never starts or
# ends on a separator, so trailing sentence punctuation is not captured.
_JOINERS = "-./:#\\\\"
_CANDIDATE_RE = re.compile(rf"\w+(?:[{_JOINERS}]+\w+)*")
_JOINER_RE = re.compile(rf"[{_JOINERS}]")
_NON_HYPHEN_JOINER_RE = re.compile(r"[./:#\\]")
_PATH_SPLIT_RE = re.compile(r"[/\\]")
WHOLE_ID_MAX_LEN = 128
# Namespace for the extra tokens' hash: keeps "0x1a2b" the identifier on a
# different dimension from "0x1a2b" the ordinary (stemmed) BM25 token.
_WHOLE_ID_NAMESPACE = "carta-whole-id:"


@dataclass
class SparseVec:
    indices: list[int]
    values: list[float]


@lru_cache(maxsize=4)
def _model(model_name: str, avg_len: float | None = None):
    from fastembed import SparseTextEmbedding
    if avg_len is None:
        # Exactly the pre-#159 construction, so default vectors are unchanged.
        return SparseTextEmbedding(model_name=model_name)
    return SparseTextEmbedding(model_name=model_name, avg_len=float(avg_len))


def _to_sparsevec(emb) -> SparseVec:
    return SparseVec(indices=[int(i) for i in emb.indices],
                     values=[float(v) for v in emb.values])


# ---------------------------------------------------------------------------
# Whole-identifier tokens
# ---------------------------------------------------------------------------

def _is_identifier(tok: str) -> bool:
    """True for strings the default tokenizer would fragment or that look like a code.

    Kept: letters mixed with digits (``XY1234``, ``0x1A2B3C4D``, ``v2``), digits
    joined by separators (``10.0.0.1``, ``2026-01-02``), and anything with a
    non-hyphen separator (``frame.py``, ``pkg.mod``, ``a/b``). Skipped: plain
    words, plain numbers and hyphenated plain words (``real-time``) — the base
    BM25 tokens already cover those.
    """
    has_digit = any(c.isdigit() for c in tok)
    has_alpha = any(c.isalpha() for c in tok)
    if has_digit and (has_alpha or _JOINER_RE.search(tok)):
        return True
    return bool(_NON_HYPHEN_JOINER_RE.search(tok))


def whole_identifier_tokens(text: str) -> list[str]:
    """Identifier-like strings in ``text``, lowercased and unstemmed, in order.

    A path also yields its last segment (``src/parser/frame.py`` →
    ``src/parser/frame.py`` and ``frame.py``) so a bare filename query matches
    a document that names the full path.
    """
    out: list[str] = []
    for m in _CANDIDATE_RE.finditer(text):
        cand = m.group(0).lower()
        if len(cand) > WHOLE_ID_MAX_LEN or not _is_identifier(cand):
            continue
        out.append(cand)
        if _PATH_SPLIT_RE.search(cand):
            base = _PATH_SPLIT_RE.split(cand)[-1]
            if base and base != cand and _is_identifier(base):
                out.append(base)
    return out


def whole_identifier_id(token: str) -> int:
    """Stable 31-bit index for a whole-identifier token (same at index and query time).

    Uses blake2b rather than Python's ``hash`` (salted per process) or fastembed's
    mmh3 (a transitive dependency we do not declare).
    """
    digest = hashlib.blake2b((_WHOLE_ID_NAMESPACE + token).encode("utf-8"),
                             digest_size=4).digest()
    return int.from_bytes(digest, "big") & 0x7FFFFFFF


def _merge(base: SparseVec, extra: dict[int, float]) -> SparseVec:
    """Append ``extra`` to ``base``; an index collision adds the values."""
    if not extra:
        return base
    values = dict(zip(base.indices, base.values))
    for idx, val in extra.items():
        values[idx] = values.get(idx, 0.0) + val
    return SparseVec(indices=list(values.keys()), values=list(values.values()))


def _whole_id_doc_weights(text: str, avg_len: float | None) -> dict[int, float]:
    """BM25 term-frequency weights for the whole-identifier tokens of a document.

    Same formula fastembed applies to base tokens, with |d| approximated as the
    document's ``\\w+`` token count (fastembed also drops stopwords first).
    """
    toks = whole_identifier_tokens(text)
    if not toks:
        return {}
    counts: dict[str, int] = {}
    for t in toks:
        counts[t] = counts.get(t, 0) + 1
    doc_len = len(re.findall(r"\w+", text))
    avg = float(avg_len) if avg_len is not None else FASTEMBED_DEFAULT_AVG_LEN
    norm = BM25_K * (1 - BM25_B + BM25_B * doc_len / avg)
    weights: dict[int, float] = {}
    for tok in sorted(counts):
        f = counts[tok]
        idx = whole_identifier_id(tok)
        weights[idx] = weights.get(idx, 0.0) + f * (BM25_K + 1) / (f + norm)
    return weights


# ---------------------------------------------------------------------------
# Public encoders
# ---------------------------------------------------------------------------

def embed_sparse_document(text: str, model_name: str = DEFAULT_BM25_MODEL,
                          avg_len: float | None = None,
                          whole_identifiers: bool = False) -> SparseVec:
    base = _to_sparsevec(next(iter(_model(model_name, avg_len).embed([text]))))
    if not whole_identifiers:
        return base
    return _merge(base, _whole_id_doc_weights(text, avg_len))


def embed_sparse_query(text: str, model_name: str = DEFAULT_BM25_MODEL,
                       whole_identifiers: bool = False) -> SparseVec:
    # avg_len only shapes document weights; the query side is unaffected by it.
    base = _to_sparsevec(next(iter(_model(model_name).query_embed([text]))))
    if not whole_identifiers:
        return base
    # Like fastembed's query side: each distinct token weighs 1.0.
    return _merge(base, {whole_identifier_id(t): 1.0
                         for t in sorted(set(whole_identifier_tokens(text)))})


def document_kwargs(cfg: dict) -> dict:
    """Keyword arguments for :func:`embed_sparse_document` from ``search.hybrid``.

    Only settings that are switched on are included, so a default config calls the
    encoder exactly as before #159.
    """
    hcfg = (cfg.get("search") or {}).get("hybrid") or {}
    kwargs: dict = {"model_name": hcfg.get("bm25_model", DEFAULT_BM25_MODEL)}
    if hcfg.get("bm25_avg_len") is not None:
        avg_len = float(hcfg["bm25_avg_len"])
        if avg_len <= 0:
            raise ValueError(f"search.hybrid.bm25_avg_len must be > 0, got {avg_len}")
        kwargs["avg_len"] = avg_len
    if hcfg.get("bm25_whole_identifiers"):
        kwargs["whole_identifiers"] = True
    return kwargs


def query_kwargs(hybrid_cfg: dict) -> dict:
    """Extra keyword arguments for the hybrid query path, from ``search.hybrid``.

    Empty unless ``bm25_whole_identifiers`` is on, so default call shapes are unchanged.
    """
    return {"whole_identifiers": True} if (hybrid_cfg or {}).get("bm25_whole_identifiers") else {}


# ---------------------------------------------------------------------------
# Measuring avg_len
# ---------------------------------------------------------------------------

def bm25_doc_length(text: str, model_name: str = DEFAULT_BM25_MODEL) -> int:
    """|d| as fastembed's Bm25 counts it: tokens left after stopword/length filtering.

    Reaches into fastembed's Bm25 tokenizer; falls back to a ``\\w+`` count if a
    future fastembed moves those internals.
    """
    inner = getattr(_model(model_name), "model", None)
    try:
        from fastembed.common.utils import remove_non_alphanumeric
        return len(inner._stem(inner.tokenizer.tokenize(remove_non_alphanumeric(text))))
    except (AttributeError, ImportError, TypeError):
        return len(re.findall(r"\w+", text))


def measure_avg_len(texts, model_name: str = DEFAULT_BM25_MODEL) -> float:
    """Mean BM25 document length over ``texts`` — the value for ``bm25_avg_len``."""
    lengths = [bm25_doc_length(t, model_name) for t in texts if (t or "").strip()]
    return sum(lengths) / len(lengths) if lengths else FASTEMBED_DEFAULT_AVG_LEN


def _main(argv: list[str]) -> int:
    """``python -m carta.embed.sparse avg-len [collection]``: measure a collection.

    Reads the payload ``text`` of every point. Payloads hold the raw chunk text,
    without the contextual header the vectors saw, so the figure runs a little
    low; round it up.
    """
    import sys
    if not argv or argv[0] != "avg-len":
        print("usage: python -m carta.embed.sparse avg-len [collection]", file=sys.stderr)
        return 1
    from qdrant_client import QdrantClient

    from carta.config import collection_name, find_config, load_config
    cfg = load_config(find_config())
    coll = argv[1] if len(argv) > 1 else collection_name(cfg, "doc")
    model_name = document_kwargs(cfg)["model_name"]
    client = QdrantClient(url=cfg["qdrant_url"], timeout=30)
    texts: list[str] = []
    offset = None
    while True:
        points, offset = client.scroll(collection_name=coll, limit=256, offset=offset,
                                       with_payload=["text"], with_vectors=False)
        texts.extend((p.payload or {}).get("text") or "" for p in points)
        if offset is None:
            break
    n = sum(1 for t in texts if t.strip())
    print(f"{coll}: {n} chunks, mean BM25 length {measure_avg_len(texts, model_name):.1f} "
          f"tokens (set search.hybrid.bm25_avg_len, then re-embed)")
    return 0


if __name__ == "__main__":
    import sys
    raise SystemExit(_main(sys.argv[1:]))
