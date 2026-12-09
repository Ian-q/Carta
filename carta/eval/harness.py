"""Offline retrieval-quality eval for Carta.

An eval set is a YAML file:

    queries:
      - q: "what baud rate is the serial bridge"
        expect: ["serial-bridge", "CLAUDE.md"]   # case-insensitive substrings of result file_path

A query "hits" if ANY expected substring is found in the file_path of a returned
result within the top-k. Metrics: recall@k (share of queries with >=1 hit) and
MRR (mean reciprocal rank of the first hit), plus recall at the shallower
cutoffs 1 and 3 — recall@k saturates long before ranking stops improving.

Two optional per-query fields:

      - q: "what is the maximum sense voltage of the newer current monitor"
        expect: ["current-monitor-rev-b"]
        reject: ["current-monitor-rev-a"]   # plausible-but-wrong docs (a sibling part, a stale plan)
        tags: [pdf-deep, hard-negative] # free-form labels; metrics are broken down per tag
        slice: vocab-mismatch           # a name or list of names; metrics per slice (by_slice)

A reject VIOLATION is a reject doc ranked above the first expect hit within the
top-k (or present in the top-k when no expect doc is). A path that matches an
expect substring is never counted as a reject.

``slice`` names the kind of query (see :mod:`carta.eval.compare`); ``by_slice`` gives
recall and MRR per slice. A query without one is scored exactly as before.

A set may declare what it searches with a top-level ``target``: ``docs`` (the
default) or ``sessions``, the past-session collection ``carta recall`` reads. For
sessions, ``expect`` and ``reject`` substrings are matched against
``session:<id> | <date> | <worktree> | <branch> | <title>`` (see
``carta.sessions.recall.session_key``); a session id, or a unique prefix of one, is
the most robust expectation. Example: ``carta/eval/datasets/sessions-example.yaml``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import yaml

from carta.eval.compare import parse_slices


@dataclass
class EvalQuery:
    q: str
    expect: list[str]
    reject: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    slices: list[str] = field(default_factory=list)


def _clean(values) -> list[str]:
    """Stringify and drop blanks — a blank substring matches every path.

    YAML's scalar form (`reject: foo`) is one entry: iterating a bare str would split it into
    characters, and a one-letter substring matches nearly every path.
    """
    if isinstance(values, (str, int, float)):
        values = [values]
    return [s for v in (values or []) if (s := str(v).strip())]


EVAL_TARGETS = ("docs", "sessions")


def load_eval_target(path: Path) -> str:
    """The set's top-level ``target`` (``docs`` when absent)."""
    data = yaml.safe_load(Path(path).read_text()) or {}
    target = str(data.get("target") or "docs").strip().lower()
    if target not in EVAL_TARGETS:
        raise ValueError(f"eval set {path}: target must be one of {EVAL_TARGETS}, "
                         f"got {target!r}")
    return target


def load_eval_set(path: Path) -> list[EvalQuery]:
    data = yaml.safe_load(Path(path).read_text()) or {}
    out: list[EvalQuery] = []
    for i, row in enumerate(data.get("queries", [])):
        # Drop blank expectations: an empty string is a substring of every file_path
        # (guaranteed HIT) and an empty list is a guaranteed MISS — both silently
        # corrupt recall/MRR (audit CA-26). A query with no usable expectation can
        # never be scored meaningfully, so fail loudly rather than fake a number.
        expect = _clean(row.get("expect"))
        if not expect:
            raise ValueError(
                f"eval query #{i + 1} ({row.get('q', '?')!r}) has no usable 'expect' "
                f"entries after dropping blanks — it can never be scored meaningfully."
            )
        q = str(row.get("q") or "").strip()
        if not q:
            raise ValueError(f"eval query #{i + 1} has no 'q' text")
        out.append(EvalQuery(q=q, expect=expect,
                             reject=_clean(row.get("reject")), tags=_clean(row.get("tags")),
                             slices=parse_slices(row.get("slice"), f"eval query #{i + 1}")))
    return out


def _first_hit_rank(expect: list[str], file_paths: list[str], k: int) -> Optional[int]:
    needles = [e.lower() for e in expect]
    for rank, fp in enumerate(file_paths[:k], start=1):
        hay = (fp or "").lower()
        if any(n in hay for n in needles):
            return rank
    return None


def _first_reject_rank(eq: EvalQuery, file_paths: list[str], k: int) -> Optional[int]:
    """Rank of the first reject doc in the top-k, skipping any path that matches expect."""
    if not eq.reject:
        return None
    rejects = [r.lower() for r in eq.reject]
    for rank, fp in enumerate(file_paths[:k], start=1):
        if _first_hit_rank(eq.expect, [fp], 1) is not None:
            continue
        if any(r in (fp or "").lower() for r in rejects):
            return rank
    return None


def _summarise(ranks: list[Optional[int]]) -> tuple[float, float]:
    """(recall, MRR) over a list of first-hit ranks (None = miss)."""
    n = len(ranks)
    if not n:
        return 0.0, 0.0
    return (sum(r is not None for r in ranks) / n,
            sum(1.0 / r for r in ranks if r is not None) / n)


def compute_metrics(eval_queries: list[EvalQuery],
                    results_per_query: list[list[str]],
                    k: int) -> dict:
    if len(eval_queries) != len(results_per_query):
        raise ValueError(
            f"eval_queries ({len(eval_queries)}) and results_per_query "
            f"({len(results_per_query)}) must have the same length"
        )
    per_query = []
    for eq, results in zip(eval_queries, results_per_query):
        rank = _first_hit_rank(eq.expect, results, k)
        reject_rank = _first_reject_rank(eq, results, k)
        violation = reject_rank is not None and (rank is None or reject_rank < rank)
        per_query.append({"q": eq.q, "first_hit_rank": rank,
                          "first_reject_rank": reject_rank, "reject_violation": violation,
                          "tags": list(eq.tags), "slices": list(eq.slices)})
    ranks = [row["first_hit_rank"] for row in per_query]
    recall, mrr = _summarise(ranks)
    by_tag: dict[str, dict] = {}
    for tag in sorted({t for eq in eval_queries for t in eq.tags}):
        tag_ranks = [row["first_hit_rank"] for row in per_query if tag in row["tags"]]
        t_recall, t_mrr = _summarise(tag_ranks)
        by_tag[tag] = {"n": len(tag_ranks), "recall_at_k": t_recall, "mrr": t_mrr}
    by_slice: dict[str, dict] = {}
    for name in sorted({s for eq in eval_queries for s in eq.slices}):
        s_ranks = [row["first_hit_rank"] for row in per_query if name in row["slices"]]
        s_recall, s_mrr = _summarise(s_ranks)
        by_slice[name] = {"n": len(s_ranks), "recall_at_k": s_recall,
                          "recall_at_1": _summarise([r if r == 1 else None for r in s_ranks])[0],
                          "mrr": s_mrr}
    n = len(eval_queries)
    return {
        "n_queries": n,
        "k": k,
        "recall_at_k": recall,
        "recall_at": {c: _summarise([r if r is not None and r <= c else None for r in ranks])[0]
                      for c in sorted({1, 3, k}) if c <= k},
        "mrr": mrr,
        "n_with_reject": sum(bool(eq.reject) for eq in eval_queries),
        "reject_violations": sum(row["reject_violation"] for row in per_query),
        "by_tag": by_tag,
        "by_slice": by_slice,
        "per_query": per_query,
    }


def format_slices(metrics: dict) -> list[str]:
    """Report lines for ``by_slice`` (none when no query has a slice)."""
    k = metrics["k"]
    if not metrics.get("by_slice"):
        return []
    return ["by slice:"] + [
        f"  {name:<16} n={t['n']:<3}  recall@1={t['recall_at_1']:.3f}  "
        f"recall@{k}={t['recall_at_k']:.3f}  MRR={t['mrr']:.3f}"
        for name, t in metrics["by_slice"].items()]


def run_eval(eval_path: Path,
             search_fn: Callable[[str, int], list[dict]],
             k: int = 5) -> dict:
    """Run an eval set through `search_fn(query, k) -> [{file_path, score, ...}]`."""
    eval_queries = load_eval_set(eval_path)
    results_per_query: list[list[str]] = []
    for eq in eval_queries:
        hits = search_fn(eq.q, k) or []
        results_per_query.append([h.get("file_path", "") for h in hits])
    return compute_metrics(eval_queries, results_per_query, k)
