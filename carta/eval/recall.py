"""``carta eval recall``: per-query recall scoring against named sources.

The older substring format in :mod:`carta.eval.harness` answers "did a path containing
this word come back?". This one answers the question a regression gate or a
cross-tool comparison needs: *which* acceptable source came back, at which rank, and
did the returned chunk actually carry the answer.

A query file is YAML::

    collection: docs            # optional default for every query: docs | sessions
    queries:
      - id: bridge-baud                       # unique, stable; reports key on it
        query: "what speed does the serial link to the host run at"
        collection: docs                      # optional; overrides the default
        expect:                               # one or more acceptable sources
          - source: docs/transport.md         # repo-relative path
            contains: "460800"                # optional: must appear in the chunk
          - docs/overview.md                  # bare string = source only
        notes: "answer is in the wiring table"  # optional, free text, not scored
        slice: table-cell                     # optional name or list; scored per slice

Matching
    ``docs``: a result matches an expectation when its source path equals
    ``source``, ends with ``/<source>`` (so a bare file name works), or matches it as
    a glob when ``source`` contains ``*``, ``?`` or ``[``. ``sessions``: ``source`` is a
    session id (a unique prefix is enough) or a transcript path (equal, suffix or
    glob, as for docs). ``contains`` is case-insensitive with whitespace collapsed on
    both sides, so line breaks inside a PDF or OCR chunk don't defeat it; it is
    checked against the returned chunk text (for sessions: the matched passages,
    title, summary and first prompt). A visual (page-image) hit has no chunk text, so
    it can satisfy a source-only expectation but never a ``contains`` one.

Scores
    A query's rank is the first rank (1-based, within the top ``k``) at which ANY
    expectation is satisfied. hit@1 and hit@5 are the share of queries with a rank of
    at most 1 and 5; MRR is the mean of 1/rank (0 for a miss) over the top ``k``.
    For each expectation the report also gives ``source_rank``: where the source
    came back regardless of ``contains``. A source at rank 2 with ``rank`` empty
    means the right file was found but not the chunk that holds the answer.

A search error on a query counts as a miss and is reported; it is never skipped,
so an unreachable backend can't look like a passing run.
"""
from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import yaml

from carta.eval.compare import parse_slices

COLLECTIONS = ("docs", "sessions")
_GLOB_CHARS = set("*?[")
_WS = re.compile(r"\s+")

# search_fn(query, k) -> hits, each {"source": str, "text": str, "score": float, ...}
SearchFn = Callable[[str, int], list]


@dataclass
class Expectation:
    source: str
    contains: Optional[str] = None


@dataclass
class RecallQuery:
    id: str
    query: str
    expect: list[Expectation]
    collection: str = "docs"
    notes: str = ""
    slices: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def _expectations(raw, where: str) -> list[Expectation]:
    if isinstance(raw, (str, dict)):
        raw = [raw]
    out: list[Expectation] = []
    for item in raw or []:
        if isinstance(item, str):
            source, contains = item, None
        elif isinstance(item, dict):
            unknown = set(item) - {"source", "contains"}
            if unknown:
                raise ValueError(f"{where}: unknown expect key(s) {sorted(unknown)}; "
                                 f"use 'source' and optional 'contains'")
            source, contains = item.get("source"), item.get("contains")
        else:
            raise ValueError(f"{where}: an expect entry must be a path or "
                             f"{{source, contains}}, got {item!r}")
        source = str(source or "").strip()
        if not source:
            # A blank source would match nothing (or, as a substring, everything).
            raise ValueError(f"{where}: an expect entry has no 'source'")
        contains = str(contains).strip() if contains is not None else None
        out.append(Expectation(source=source, contains=contains or None))
    if not out:
        raise ValueError(f"{where}: 'expect' needs at least one source")
    return out


def load_recall_queries(path: Path) -> list[RecallQuery]:
    """Parse and validate a recall query file. Raises ValueError on any bad entry."""
    data = yaml.safe_load(Path(path).read_text()) or {}
    if not isinstance(data, dict) or not isinstance(data.get("queries"), list):
        raise ValueError(f"{path}: expected a mapping with a 'queries' list")
    default_coll = str(data.get("collection") or "docs").strip().lower()
    if default_coll not in COLLECTIONS:
        raise ValueError(f"{path}: collection must be one of {COLLECTIONS}, got {default_coll!r}")
    out: list[RecallQuery] = []
    seen: set[str] = set()
    for i, row in enumerate(data["queries"], start=1):
        if not isinstance(row, dict):
            raise ValueError(f"{path}: query #{i} is not a mapping")
        if "q" in row and "query" not in row:
            raise ValueError(f"{path}: query #{i} uses 'q' (the `carta eval <set>` format); "
                             f"`carta eval recall` takes id/query/expect — see "
                             f"carta/eval/datasets/recall-example.yaml")
        qid = str(row.get("id") or "").strip()
        where = f"{path}: query #{i} ({qid or 'no id'})"
        if not qid:
            raise ValueError(f"{where}: missing 'id'")
        if qid in seen:
            raise ValueError(f"{where}: duplicate id")
        seen.add(qid)
        text = str(row.get("query") or "").strip()
        if not text:
            raise ValueError(f"{where}: missing 'query'")
        coll = str(row.get("collection") or default_coll).strip().lower()
        if coll not in COLLECTIONS:
            raise ValueError(f"{where}: collection must be one of {COLLECTIONS}, got {coll!r}")
        out.append(RecallQuery(id=qid, query=text, expect=_expectations(row.get("expect"), where),
                               collection=coll, notes=str(row.get("notes") or "").strip(),
                               slices=parse_slices(row.get("slice"), where)))
    if not out:
        raise ValueError(f"{path}: no queries")
    return out


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

def _norm_path(p: str) -> str:
    p = (p or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def path_matches(expected: str, actual: str) -> bool:
    """Equal, a suffix on a '/' boundary, or a glob match (when ``expected`` has glob chars)."""
    e, a = _norm_path(expected), _norm_path(actual)
    if not e or not a:
        return False
    if _GLOB_CHARS & set(e):
        return fnmatch.fnmatchcase(a, e) or fnmatch.fnmatchcase(a, "*/" + e)
    return a == e or a.endswith("/" + e)


def _squash(s: str) -> str:
    return _WS.sub(" ", s or "").strip().lower()


def text_contains(needle: Optional[str], hay: str) -> bool:
    return needle is None or _squash(needle) in _squash(hay)


def source_matches(exp: Expectation, hit: dict, collection: str) -> bool:
    if collection == "sessions":
        sid = str(hit.get("session_id") or "")
        if sid and sid.startswith(exp.source):
            return True
        return path_matches(exp.source, str(hit.get("transcript_path") or ""))
    return path_matches(exp.source, str(hit.get("source") or ""))


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def score_query(rq: RecallQuery, hits: list[dict], k: int) -> dict:
    """Score one query's ranked hits (best first). Only the top ``k`` count."""
    top = list(hits or [])[:k]
    expect_rows = []
    for exp in rq.expect:
        rank = source_rank = None
        for r, hit in enumerate(top, start=1):
            if not source_matches(exp, hit, rq.collection):
                continue
            if source_rank is None:
                source_rank = r
            if text_contains(exp.contains, str(hit.get("text") or "")):
                rank = r
                break
        expect_rows.append({"source": exp.source, "contains": exp.contains,
                            "rank": rank, "source_rank": source_rank})
    ranks = [row["rank"] for row in expect_rows if row["rank"] is not None]
    rank = min(ranks) if ranks else None
    return {
        "id": rq.id, "query": rq.query, "collection": rq.collection, "notes": rq.notes,
        "slices": list(rq.slices),
        "rank": rank,
        "hit_at_1": rank is not None and rank <= 1,
        "hit_at_5": rank is not None and rank <= 5,
        "reciprocal_rank": (1.0 / rank) if rank else 0.0,
        "expect": expect_rows,
        "results": [{"rank": r, "source": str(h.get("source") or ""),
                     "score": h.get("score")} for r, h in enumerate(top, start=1)],
        "error": None,
    }


def _aggregate(rows: list[dict], k: int) -> dict:
    n = len(rows)
    if not n:
        return {"n": 0, "hit_at_1": 0.0, "hit_at_5": 0.0, f"hit_at_{k}": 0.0, "mrr": 0.0}
    agg = {
        "n": n,
        "hit_at_1": sum(r["hit_at_1"] for r in rows) / n,
        "hit_at_5": sum(r["hit_at_5"] for r in rows) / n,
        "mrr": sum(r["reciprocal_rank"] for r in rows) / n,
    }
    agg[f"hit_at_{k}"] = sum(r["rank"] is not None for r in rows) / n
    return agg


def run_recall_eval(queries: list[RecallQuery], search_fns: dict[str, SearchFn],
                    k: int = 10) -> dict:
    """Run every query through ``search_fns[query.collection]`` and score it.

    Each search fn takes ``(query, k)`` and returns hits best-first, each a dict with
    ``source`` (docs) or ``session_id`` / ``transcript_path`` (sessions), plus ``text``
    (the chunk text ``contains`` is checked against) and ``score``.
    """
    if k < 5:
        raise ValueError("k must be at least 5 so hit@5 is measured over 5 results")
    rows = []
    for rq in queries:
        fn = search_fns.get(rq.collection)
        if fn is None:
            raise ValueError(f"no search backend for collection {rq.collection!r}")
        try:
            hits = fn(rq.query, k) or []
        except Exception as e:  # noqa: BLE001 - reported per query, counted as a miss
            row = score_query(rq, [], k)
            row["error"] = f"{type(e).__name__}: {e}"
            rows.append(row)
            continue
        rows.append(score_query(rq, hits, k))
    overall = _aggregate(rows, k)
    return {
        "n_queries": overall["n"],
        "k": k,
        "hit_at_1": overall["hit_at_1"],
        "hit_at_5": overall["hit_at_5"],
        f"hit_at_{k}": overall[f"hit_at_{k}"],
        "mrr": overall["mrr"],
        "n_errors": sum(r["error"] is not None for r in rows),
        "by_collection": {c: _aggregate([r for r in rows if r["collection"] == c], k)
                          for c in COLLECTIONS if any(r["collection"] == c for r in rows)},
        "by_slice": {s: _aggregate([r for r in rows if s in r["slices"]], k)
                     for s in sorted({s for r in rows for s in r["slices"]})},
        "queries": rows,
    }


# ---------------------------------------------------------------------------
# Backends and report
# ---------------------------------------------------------------------------

def docs_search_fn(cfg: dict, stats_sink: Optional[dict] = None) -> SearchFn:
    """The ``carta search`` path: ``run_search`` with ``search.top_n`` set to ``k``.

    ``stats_sink`` (optional) accumulates ``queries`` and ``rerank_applied`` counts.
    """
    import copy

    from carta.embed.pipeline import run_search

    search_cfg = copy.deepcopy(cfg)

    def _search(query: str, k: int) -> list[dict]:
        search_cfg.setdefault("search", {})["top_n"] = k
        stats: dict = {}
        hits = run_search(query, search_cfg, stats=stats) or []
        if stats_sink is not None:
            stats_sink["queries"] = stats_sink.get("queries", 0) + 1
            stats_sink["rerank_applied"] = (stats_sink.get("rerank_applied", 0)
                                            + bool(stats.get("rerank_applied")))
        # `contains` is checked against everything the result shows: the excerpt and
        # the file's runner-up passages (#153).
        return [{**h, "text": "\n\n".join(
                    [h.get("excerpt", "")] + [p.get("excerpt", "") for p in h.get("passages") or []])}
                for h in hits]
    return _search


def sessions_search_fn(cfg: dict) -> SearchFn:
    """The ``carta recall`` path over ``{project}_sessions``."""
    from carta.sessions.recall import recall

    client = None

    def _search(query: str, k: int) -> list[dict]:
        nonlocal client
        if client is None:
            from qdrant_client import QdrantClient
            client = QdrantClient(url=cfg["qdrant_url"], timeout=10)
        hits = recall(query, cfg, limit=k, passages=3, client=client)
        out = []
        for h in hits:
            text = "\n".join([h.get("title", ""), h.get("summary", ""), h.get("first_prompt", "")]
                             + [p.get("text", "") for p in h.get("passages", [])])
            out.append({**h, "source": f"session:{h.get('session_id', '')}", "text": text})
        return out
    return _search


def format_report(metrics: dict, *, mode: str = "carta search", shown: int = 3) -> str:
    """Human-readable report: the summary, then one line per query."""
    k = metrics["k"]
    lines = [
        f"recall eval: {metrics['n_queries']} queries  k={k}  search={mode}",
        f"hit@1={metrics['hit_at_1']:.3f}  hit@5={metrics['hit_at_5']:.3f}  "
        f"hit@{k}={metrics[f'hit_at_{k}']:.3f}  MRR={metrics['mrr']:.3f}",
    ]
    if len(metrics["by_collection"]) > 1:
        for c, a in metrics["by_collection"].items():
            lines.append(f"  {c:<9} n={a['n']:<3} hit@1={a['hit_at_1']:.3f}  "
                         f"hit@5={a['hit_at_5']:.3f}  MRR={a['mrr']:.3f}")
    for s, a in metrics.get("by_slice", {}).items():
        lines.append(f"  slice {s}: n={a['n']:<3} hit@1={a['hit_at_1']:.3f}  "
                     f"hit@5={a['hit_at_5']:.3f}  MRR={a['mrr']:.3f}")
    width = max((len(r["id"]) for r in metrics["queries"]), default=0)
    for row in metrics["queries"]:
        mark = f"[{row['rank']}]" if row["rank"] else "[MISS]"
        if row["error"]:
            lines.append(f"  {mark:<7}{row['id']:<{width}}  search error: {row['error']}")
            continue
        found = [e for e in row["expect"] if e["rank"] == row["rank"]] if row["rank"] else []
        if found:
            lines.append(f"  {mark:<7}{row['id']:<{width}}  {found[0]['source']}")
            continue
        partial = [e for e in row["expect"] if e["source_rank"] is not None]
        detail = "; ".join(f"{e['source']} at {e['source_rank']} without \"{e['contains']}\""
                           for e in partial)
        got = ", ".join(f"{r['rank']} {r['source']}" for r in row["results"][:shown]) or "nothing"
        lines.append(f"  {mark:<7}{row['id']:<{width}}  "
                     + (f"source found, chunk missed: {detail}; " if detail else "")
                     + f"got: {got}")
    return "\n".join(lines)
