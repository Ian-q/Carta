"""Bootstrap confidence intervals for eval metrics (stdlib only, seeded).

Every eval metric here is a mean of per-query scores (a hit is 1 or 0, MRR is a mean of
1/rank), so one resampling scheme covers all of them:

* :func:`bootstrap_mean_ci` — percentile CI on one run's mean.
* :func:`paired_bootstrap_ci` — percentile CI on the mean per-query difference between two
  runs over the same queries. Pairing matters: two runs on 30 queries can differ by 0.05
  MRR with an unpaired CI of ±0.15, while the same queries scored twice move together, so
  the paired CI is far narrower and is the honest answer to "did B beat A?".

Both are deterministic for a given ``seed``. No numpy: it is not a core dependency.
"""
from __future__ import annotations

import random
from typing import Optional, Sequence

DEFAULT_RESAMPLES = 10_000
DEFAULT_CONFIDENCE = 0.95
DEFAULT_SEED = 0


def _percentile(sorted_vals: Sequence[float], q: float) -> float:
    """Linear-interpolated percentile, ``q`` in [0, 1], of an already-sorted sequence."""
    pos = q * (len(sorted_vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


def _check(n_resamples: int, confidence: float) -> None:
    if n_resamples < 1:
        raise ValueError("n_resamples must be at least 1")
    if not 0.0 < confidence < 1.0:
        raise ValueError("confidence must be between 0 and 1")


def _bootstrap(values: list[float], n_resamples: int, confidence: float,
               seed: int) -> tuple[float, Optional[float], Optional[float]]:
    n = len(values)
    if not n:
        return 0.0, None, None
    mean = sum(values) / n
    if all(v == values[0] for v in values):
        # Every resample has this mean; skip the loop (and any float noise).
        return mean, mean, mean
    rng = random.Random(seed)
    means = sorted(sum(rng.choices(values, k=n)) / n for _ in range(n_resamples))
    alpha = (1.0 - confidence) / 2.0
    return mean, _percentile(means, alpha), _percentile(means, 1.0 - alpha)


def bootstrap_mean_ci(values: Sequence[float], *, n_resamples: int = DEFAULT_RESAMPLES,
                      confidence: float = DEFAULT_CONFIDENCE,
                      seed: int = DEFAULT_SEED) -> dict:
    """Percentile bootstrap CI on the mean of ``values``.

    Returns ``{"n", "mean", "lo", "hi"}``; ``lo``/``hi`` are None when ``values`` is empty.
    """
    _check(n_resamples, confidence)
    vals = [float(v) for v in values]
    mean, lo, hi = _bootstrap(vals, n_resamples, confidence, seed)
    return {"n": len(vals), "mean": mean, "lo": lo, "hi": hi}


def paired_bootstrap_ci(baseline: Sequence[float], candidate: Sequence[float], *,
                        n_resamples: int = DEFAULT_RESAMPLES,
                        confidence: float = DEFAULT_CONFIDENCE,
                        seed: int = DEFAULT_SEED) -> dict:
    """Paired bootstrap CI on ``mean(candidate - baseline)``; position ``i`` is one query.

    Returns ``{"n", "baseline", "candidate", "diff", "lo", "hi", "excludes_zero", "gained",
    "lost"}`` where ``baseline``/``candidate`` are the two means, ``diff`` their difference,
    and ``gained``/``lost`` count the queries the candidate scored higher/lower on. The flip
    counts show what a mean hides: +3/-0 and +8/-5 can give the same diff.
    Identical runs give a diff and CI of exactly 0.
    """
    _check(n_resamples, confidence)
    if len(baseline) != len(candidate):
        raise ValueError(f"paired runs differ in length ({len(baseline)} vs {len(candidate)})")
    b = [float(v) for v in baseline]
    c = [float(v) for v in candidate]
    diffs = [y - x for x, y in zip(b, c)]
    diff, lo, hi = _bootstrap(diffs, n_resamples, confidence, seed)
    n = len(diffs)
    return {
        "n": n,
        "baseline": sum(b) / n if n else 0.0,
        "candidate": sum(c) / n if n else 0.0,
        "diff": diff, "lo": lo, "hi": hi,
        "excludes_zero": lo is not None and (lo > 0 or hi < 0),
        "gained": sum(d > 0 for d in diffs),
        "lost": sum(d < 0 for d in diffs),
    }
