"""Query slices and A/B comparison of two ``carta eval`` runs.

Slices
    Any eval query (both the substring format and ``carta eval recall``) may carry
    ``slice:``, a name or a list of names such as ``vocab-mismatch``,
    ``literal-identifier``, ``table-cell``, ``two-files`` or ``reject``. Metrics are then
    also reported per slice (``by_slice`` in the JSON). A query with no slice is scored
    exactly as before and only counts toward the overall numbers.

Comparison
    ``carta eval ... --compare BASELINE.json`` pairs this run's per-query scores with a
    saved ``--json`` result of the same eval format, by query (``id`` for ``eval recall``,
    the query text for the substring format), and reports for each metric both runs'
    means with a bootstrap CI and the paired bootstrap CI on the per-query difference,
    overall and per slice (slices are taken from this run). Queries present in only one
    run are listed and left out of the pairing.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from carta.eval.stats import (
    DEFAULT_CONFIDENCE,
    DEFAULT_RESAMPLES,
    DEFAULT_SEED,
    bootstrap_mean_ci,
    paired_bootstrap_ci,
)


def parse_slices(raw, where: str = "query") -> list[str]:
    """``slice:`` as a list of names: a bare string is one slice, blanks are dropped."""
    if raw is None:
        return []
    if isinstance(raw, (str, int, float)):
        raw = [raw]
    if not isinstance(raw, list):
        raise ValueError(f"{where}: 'slice' must be a name or a list of names, got {raw!r}")
    out: list[str] = []
    for v in raw:
        if isinstance(v, (dict, list)):
            raise ValueError(f"{where}: 'slice' entries must be names, got {v!r}")
        s = str(v).strip()
        if s and s not in out:
            out.append(s)
    return out


# ---------------------------------------------------------------------------
# Per-query scores from either eval format
# ---------------------------------------------------------------------------

def eval_format(metrics: dict) -> str:
    """``recall`` (``carta eval recall``) or ``substring`` (``carta eval <set>``)."""
    if isinstance(metrics.get("queries"), list):
        return "recall"
    if isinstance(metrics.get("per_query"), list):
        return "substring"
    raise ValueError("not a `carta eval --json` result (no 'queries' or 'per_query' list)")


def metric_names(metrics: dict) -> list[str]:
    return (["hit_at_1", "hit_at_5", "mrr"] if eval_format(metrics) == "recall"
            else ["recall_at_1", "recall_at_k", "mrr"])


def per_query_scores(metrics: dict) -> list[tuple[str, list[str], dict[str, float]]]:
    """``[(key, slices, {metric: score})]`` for every query in an eval result, in order."""
    fmt = eval_format(metrics)
    out = []
    seen: dict[str, int] = {}
    if fmt == "recall":
        for row in metrics["queries"]:
            rank = row.get("rank")
            out.append((str(row["id"]), list(row.get("slices") or []), {
                "hit_at_1": float(rank is not None and rank <= 1),
                "hit_at_5": float(rank is not None and rank <= 5),
                "mrr": (1.0 / rank) if rank else 0.0,
            }))
        return out
    for row in metrics["per_query"]:
        if row.get("abstain"):      # scored by abstention_scores, never as a miss
            continue
        key = str(row["q"])
        # The substring format has no ids; a repeated query text keeps its occurrence order.
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:
            key = f"{key}#{seen[key]}"
        rank = row.get("first_hit_rank")
        out.append((key, list(row.get("slices") or []), {
            "recall_at_1": float(rank == 1),
            "recall_at_k": float(rank is not None),
            "mrr": (1.0 / rank) if rank else 0.0,
        }))
    return out


def abstention_scores(metrics: dict) -> dict[str, float]:
    """``{query: 1.0 if it came back empty}`` for the set's ``abstain`` queries."""
    return {str(row["q"]): float(row["abstained"])
            for row in metrics.get("per_query") or [] if row.get("abstain")}


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------

def load_baseline(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        raise ValueError(f"cannot read baseline {path}: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"baseline {path} is not a `carta eval --json` result")
    eval_format(data)
    return data


def _compare_metrics(base: list[dict], cand: list[dict], names: list[str], *,
                     n_resamples: int, confidence: float, seed: int) -> dict:
    out = {}
    for m in names:
        b = [row[m] for row in base]
        c = [row[m] for row in cand]
        out[m] = {
            "baseline_ci": bootstrap_mean_ci(b, n_resamples=n_resamples,
                                             confidence=confidence, seed=seed),
            "candidate_ci": bootstrap_mean_ci(c, n_resamples=n_resamples,
                                              confidence=confidence, seed=seed),
            "paired": paired_bootstrap_ci(b, c, n_resamples=n_resamples,
                                          confidence=confidence, seed=seed),
        }
    return out


def compare_runs(baseline: dict, candidate: dict, *, n_resamples: int = DEFAULT_RESAMPLES,
                 confidence: float = DEFAULT_CONFIDENCE, seed: int = DEFAULT_SEED) -> dict:
    """Pair two eval results by query and bootstrap every metric, overall and per slice."""
    fmt = eval_format(candidate)
    if eval_format(baseline) != fmt:
        raise ValueError("baseline and this run are different eval formats "
                         "(`carta eval recall` vs `carta eval <set>`)")
    if baseline.get("k") != candidate.get("k"):
        raise ValueError(f"baseline was scored at k={baseline.get('k')} and this run at "
                         f"k={candidate.get('k')}; compare runs with the same -k")
    names = metric_names(candidate)
    base_rows = {key: scores for key, _, scores in per_query_scores(baseline)}
    cand = per_query_scores(candidate)
    paired = [(key, slices, base_rows[key], scores) for key, slices, scores in cand
              if key in base_rows]
    cand_keys = {key for key, _, _ in cand}
    kw = {"n_resamples": n_resamples, "confidence": confidence, "seed": seed}
    by_slice = {}
    for s in sorted({s for _, slices, _, _ in paired for s in slices}):
        rows = [(b, c) for _, slices, b, c in paired if s in slices]
        by_slice[s] = {"n": len(rows),
                       "metrics": _compare_metrics([b for b, _ in rows], [c for _, c in rows],
                                                   names, **kw)}
    base_abs, cand_abs = abstention_scores(baseline), abstention_scores(candidate)
    both = [q for q in cand_abs if q in base_abs]
    abstention = _compare_metrics([{"abstention": base_abs[q]} for q in both],
                                  [{"abstention": cand_abs[q]} for q in both],
                                  ["abstention"], **kw)["abstention"] if both else None
    return {
        "method": "paired bootstrap (percentile)",
        "n_resamples": n_resamples, "confidence": confidence, "seed": seed,
        "k": candidate.get("k"),
        "n_paired": len(paired),
        "only_in_baseline": [k for k in base_rows if k not in cand_keys],
        "only_in_candidate": [key for key, _, _ in cand if key not in base_rows],
        "metrics": _compare_metrics([b for _, _, b, _ in paired], [c for _, _, _, c in paired],
                                    names, **kw),
        "by_slice": by_slice,
        "abstention": abstention,
    }


def _label(metric: str, k: Optional[int]) -> str:
    if metric == "recall_at_k":
        return f"recall@{k}"
    return metric.replace("_at_", "@").replace("mrr", "MRR")


def _fmt_ci(lo: Optional[float], hi: Optional[float], signed: bool = False) -> str:
    if lo is None:
        return "[n/a]"
    f = "{:+.3f}" if signed else "{:.3f}"
    return f"[{f.format(lo)}, {f.format(hi)}]"


def _metric_lines(metrics: dict, k: Optional[int], indent: str) -> list[str]:
    lines = []
    for m, r in metrics.items():
        p = r["paired"]
        mark = "  *" if p["excludes_zero"] else ""
        lines.append(
            f"{indent}{_label(m, k):<10} {p['baseline']:.3f} {_fmt_ci(r['baseline_ci']['lo'], r['baseline_ci']['hi'])}"
            f" -> {p['candidate']:.3f} {_fmt_ci(r['candidate_ci']['lo'], r['candidate_ci']['hi'])}"
            f"  diff {p['diff']:+.3f} {_fmt_ci(p['lo'], p['hi'], signed=True)}"
            f"  queries +{p['gained']}/-{p['lost']}{mark}")
    return lines


def format_compare(cmp: dict, baseline_path: str = "baseline") -> str:
    """Text block for ``--compare``: means with CIs, then the paired difference."""
    pct = round(cmp["confidence"] * 100)
    header = (f"compare vs {baseline_path}: {cmp['n_paired']} paired queries "
              f"({len(cmp['only_in_baseline'])} only in baseline, "
              f"{len(cmp['only_in_candidate'])} only in this run); paired bootstrap, "
              f"{cmp['n_resamples']} resamples, {pct}% CI, seed {cmp['seed']}")
    lines = [header]
    lines += _metric_lines(cmp["metrics"], cmp["k"], "  ")
    if cmp.get("abstention"):
        lines += _metric_lines({"abstention": cmp["abstention"]}, cmp["k"], "  ")
    for s, block in cmp["by_slice"].items():
        lines.append(f"  slice {s} (n={block['n']})")
        lines += _metric_lines(block["metrics"], cmp["k"], "    ")
    lines.append("  queries +G/-L: how many queries this run scored higher/lower on")
    lines.append("  * the CI on the difference excludes 0")
    return "\n".join(lines)
