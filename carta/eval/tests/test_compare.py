"""Bootstrap CIs, query slices and `carta eval --compare` (#157), on fixed per-query results."""
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from carta.eval.compare import (
    compare_runs,
    format_compare,
    parse_slices,
    per_query_scores,
)
from carta.eval.harness import EvalQuery, compute_metrics, load_eval_set
from carta.eval.recall import load_recall_queries, run_recall_eval
from carta.eval.stats import bootstrap_mean_ci, paired_bootstrap_ci

# Fixed per-query scores (a mix of reciprocal ranks), no search involved.
A = [1.0, 0.5, 0.0, 1.0, 0.333, 0.0, 1.0, 0.25, 0.5, 1.0, 0.0, 0.2]
B = [1.0, 1.0, 0.5, 1.0, 0.5, 0.0, 1.0, 0.5, 1.0, 1.0, 0.333, 0.25]


# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------

def test_mean_ci_brackets_the_mean():
    ci = bootstrap_mean_ci(A, n_resamples=2000, seed=3)
    assert ci["n"] == len(A)
    assert ci["mean"] == pytest.approx(sum(A) / len(A))
    assert ci["lo"] < ci["mean"] < ci["hi"]
    assert 0.0 <= ci["lo"] and ci["hi"] <= 1.0


def test_paired_ci_brackets_the_difference_and_excludes_zero():
    ci = paired_bootstrap_ci(A, B, n_resamples=2000, seed=3)
    assert ci["diff"] == pytest.approx(sum(B) / len(B) - sum(A) / len(A))
    assert ci["lo"] <= ci["diff"] <= ci["hi"]
    # B is never worse than A on any query, so the CI cannot cross zero.
    assert ci["lo"] > 0 and ci["excludes_zero"]


def test_identical_runs_give_a_zero_ci():
    ci = paired_bootstrap_ci(A, A, n_resamples=500, seed=1)
    assert (ci["diff"], ci["lo"], ci["hi"]) == (0.0, 0.0, 0.0)
    assert ci["excludes_zero"] is False


def test_deterministic_under_a_seed():
    one = paired_bootstrap_ci(A, B, n_resamples=1000, seed=42)
    assert one == paired_bootstrap_ci(A, B, n_resamples=1000, seed=42)
    assert bootstrap_mean_ci(A, seed=7) == bootstrap_mean_ci(A, seed=7)
    other = paired_bootstrap_ci(A, B, n_resamples=1000, seed=43)
    assert (one["lo"], one["hi"]) != (other["lo"], other["hi"])


def test_wider_confidence_gives_a_wider_interval():
    narrow = bootstrap_mean_ci(A, confidence=0.80, seed=0)
    wide = bootstrap_mean_ci(A, confidence=0.99, seed=0)
    assert wide["lo"] <= narrow["lo"] and wide["hi"] >= narrow["hi"]


def test_bootstrap_edge_cases():
    assert bootstrap_mean_ci([]) == {"n": 0, "mean": 0.0, "lo": None, "hi": None}
    with pytest.raises(ValueError):
        paired_bootstrap_ci([1.0], [1.0, 0.0])
    with pytest.raises(ValueError):
        bootstrap_mean_ci(A, confidence=1.5)


# ---------------------------------------------------------------------------
# Slices
# ---------------------------------------------------------------------------

def test_parse_slices():
    assert parse_slices(None) == []
    assert parse_slices("vocab-mismatch") == ["vocab-mismatch"]
    assert parse_slices(["a", " ", "b", "a"]) == ["a", "b"]
    with pytest.raises(ValueError):
        parse_slices({"name": "a"})


def test_substring_set_groups_by_slice(tmp_path):
    p = tmp_path / "set.yaml"
    p.write_text(
        "queries:\n"
        "  - q: how hot does the plate get\n"
        "    expect: [plate-spec]\n"
        "    slice: vocab-mismatch\n"
        "  - q: what does ERR_LID_OPEN mean\n"
        "    expect: [error-codes]\n"
        "    slice: [literal-identifier, vocab-mismatch]\n"
        "  - q: how long is the warranty\n"
        "    expect: [warranty]\n")
    qs = load_eval_set(p)
    assert [q.slices for q in qs] == [["vocab-mismatch"],
                                      ["literal-identifier", "vocab-mismatch"], []]
    m = compute_metrics(qs, [["docs/plate-spec.md"], ["x.md", "docs/error-codes.md"], ["y.md"]],
                        k=5)
    assert set(m["by_slice"]) == {"vocab-mismatch", "literal-identifier"}
    assert m["by_slice"]["vocab-mismatch"] == {"n": 2, "recall_at_k": 1.0, "recall_at_1": 0.5,
                                               "mrr": 0.75}
    assert m["by_slice"]["literal-identifier"]["n"] == 1
    # The overall numbers are unchanged by slicing.
    assert m["recall_at_k"] == pytest.approx(2 / 3)


def test_no_slices_means_no_by_slice_entries():
    m = compute_metrics([EvalQuery(q="a", expect=["a"])], [["a.md"]], k=5)
    assert m["by_slice"] == {} and m["per_query"][0]["slices"] == []


def test_recall_set_groups_by_slice(tmp_path):
    p = tmp_path / "q.yaml"
    p.write_text(
        "queries:\n"
        "  - {id: one, query: alpha, expect: docs/a.md, slice: table-cell}\n"
        "  - {id: two, query: beta, expect: docs/b.md, slice: [table-cell, two-files]}\n"
        "  - {id: three, query: gamma, expect: docs/c.md}\n")
    qs = load_recall_queries(p)
    hits = {"alpha": [{"source": "docs/a.md"}], "beta": [{"source": "x.md"}] * 5,
            "gamma": [{"source": "docs/c.md"}]}
    m = run_recall_eval(qs, {"docs": lambda q, k: hits[q]}, k=10)
    assert m["by_slice"]["table-cell"]["n"] == 2
    assert m["by_slice"]["table-cell"]["hit_at_1"] == 0.5
    assert m["by_slice"]["two-files"]["hit_at_5"] == 0.0
    assert m["hit_at_1"] == pytest.approx(2 / 3)


# ---------------------------------------------------------------------------
# compare_runs
# ---------------------------------------------------------------------------

def _recall_result(ranks, slices=None, k=10):
    rows = [{"id": f"q{i}", "rank": r, "slices": (slices or {}).get(i, [])}
            for i, r in enumerate(ranks)]
    return {"k": k, "queries": rows}


def test_compare_identical_runs_is_zero_everywhere():
    run = _recall_result([1, 2, None, 4, 1], {0: ["s"], 1: ["s"]})
    cmp = compare_runs(run, run, n_resamples=200)
    assert cmp["n_paired"] == 5
    for r in cmp["metrics"].values():
        assert (r["paired"]["diff"], r["paired"]["lo"], r["paired"]["hi"]) == (0.0, 0.0, 0.0)
    assert cmp["by_slice"]["s"]["n"] == 2


def _hits(hit_ids, n=20):
    """Ranks for queries 1..n: rank 1 for the 1-based ids in ``hit_ids``, a miss otherwise."""
    return [1 if i + 1 in hit_ids else None for i in range(n)]


def test_same_means_different_uncertainty_and_a_slice_reversal():
    # Synthetic case from the #157 discussion (fictional queries). Baseline A hits
    # queries 1-8 of 20. Run B1 hits 1-11 (gains 3, loses none); run B2 hits 6-16
    # (gains 8, loses 5). Both go 0.40 -> 0.55, but B2's paired CI must be wider and
    # cross zero, and on queries 1-10 alone B2 goes from 8 hits to 5.
    head = {i: ["first-ten"] for i in range(10)}
    base = _recall_result(_hits(range(1, 9)), head)
    b1 = _recall_result(_hits(range(1, 12)), head)
    b2 = _recall_result(_hits(range(6, 17)), head)
    one = compare_runs(base, b1)["metrics"]["hit_at_1"]["paired"]
    two_cmp = compare_runs(base, b2)
    two = two_cmp["metrics"]["hit_at_1"]["paired"]
    for p in (one, two):
        assert (p["baseline"], p["candidate"]) == pytest.approx((0.40, 0.55))
        assert p["diff"] == pytest.approx(0.15)
    assert (one["gained"], one["lost"]) == (3, 0)
    assert (two["gained"], two["lost"]) == (8, 5)
    # Never worse on any query: the CI sits at or above zero. Mixed flips: it crosses 0.
    assert one["lo"] >= 0.0
    assert two["lo"] < 0.0 < two["hi"]
    assert (two["hi"] - two["lo"]) > (one["hi"] - one["lo"])
    head_slice = two_cmp["by_slice"]["first-ten"]["metrics"]["hit_at_1"]["paired"]
    assert (head_slice["baseline"], head_slice["candidate"]) == pytest.approx((0.8, 0.5))
    assert head_slice["diff"] < 0 and (head_slice["gained"], head_slice["lost"]) == (2, 5)
    text = format_compare(two_cmp, "base.json")
    assert "+8/-5" in text and "+2/-5" in text


def test_paired_ci_counts_flips_both_ways():
    ci = paired_bootstrap_ci([1, 0, 1, 0.5], [0, 1, 1, 1], n_resamples=100)
    assert (ci["gained"], ci["lost"]) == (2, 1)
    assert paired_bootstrap_ci([], [])["gained"] == 0


def test_compare_pairs_by_id_and_lists_unmatched():
    base = _recall_result([None, None, 3])
    base["queries"].append({"id": "gone", "rank": 1})
    cand = _recall_result([1, 1, 3, 2])
    cmp = compare_runs(base, cand, n_resamples=500, seed=0)
    assert cmp["n_paired"] == 3
    assert cmp["only_in_baseline"] == ["gone"] and cmp["only_in_candidate"] == ["q3"]
    mrr = cmp["metrics"]["mrr"]["paired"]
    assert mrr["diff"] == pytest.approx(2 / 3)
    assert mrr["lo"] <= mrr["diff"] <= mrr["hi"]
    text = format_compare(cmp, "base.json")
    assert "3 paired queries (1 only in baseline, 1 only in this run)" in text
    assert "hit@1" in text and "MRR" in text


def test_compare_substring_results_and_refuses_mismatches():
    qs = [EvalQuery(q="a", expect=["a"], slices=["s"]), EvalQuery(q="b", expect=["b"])]
    base = compute_metrics(qs, [["x"], ["b"]], k=5)
    cand = compute_metrics(qs, [["a"], ["b"]], k=5)
    assert [key for key, _, _ in per_query_scores(cand)] == ["a", "b"]
    cmp = compare_runs(base, cand, n_resamples=200)
    assert set(cmp["metrics"]) == {"recall_at_1", "recall_at_k", "mrr"}
    assert cmp["metrics"]["recall_at_k"]["paired"]["diff"] == 0.5
    assert cmp["by_slice"]["s"]["metrics"]["mrr"]["paired"]["diff"] == 1.0
    with pytest.raises(ValueError, match="different eval formats"):
        compare_runs(_recall_result([1, 1], k=5), cand)
    with pytest.raises(ValueError, match="same -k"):
        compare_runs(compute_metrics(qs, [["a"], ["b"]], k=3), cand)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

CFG = {"project_name": "p", "qdrant_url": "http://localhost:6333",
       "embed": {"ollama_model": "m"}, "search": {"top_n": 5, "rerank": {"enabled": False}}}


def _main(argv, results, monkeypatch):
    from carta import cli

    def fake_run_search(query, c, verbose=False, stats=None):
        return [{"score": 1.0, "source": s, "excerpt": "", "type": "text"}
                for s in results.get(query, [])][: c["search"]["top_n"]]

    monkeypatch.setattr("sys.argv", ["carta", *argv])
    with patch("carta.cli.find_config", return_value=Path("/fake/.carta/config.yaml")), \
         patch("carta.config.load_config", return_value=CFG), \
         patch("carta.embed.pipeline.run_search", side_effect=fake_run_search):
        try:
            cli.main()
        except SystemExit as e:
            return e.code
    return 0


Q = ("queries:\n"
     "  - {id: one, query: alpha, expect: docs/a.md, slice: vocab-mismatch}\n"
     "  - {id: two, query: beta, expect: docs/b.md}\n")


def test_cli_recall_compare(tmp_path, monkeypatch, capsys):
    p = tmp_path / "q.yaml"
    p.write_text(Q)
    base = tmp_path / "base.json"
    worse = {"alpha": ["x.md", "docs/a.md"], "beta": ["docs/b.md"]}
    assert _main(["eval", "recall", str(p), "--json", str(base)], worse, monkeypatch) == 0
    out = capsys.readouterr().out
    assert "slice vocab-mismatch" in out and "compare vs" not in out

    better = {"alpha": ["docs/a.md"], "beta": ["docs/b.md"]}
    assert _main(["eval", "recall", str(p), "--compare", str(base)], better, monkeypatch) == 0
    out = capsys.readouterr().out
    assert f"compare vs {base}: 2 paired queries" in out
    assert "slice vocab-mismatch (n=1)" in out

    assert _main(["eval", "recall", str(p), "--compare", str(base), "--json"], better,
                 monkeypatch) == 0
    m = json.loads(capsys.readouterr().out)
    assert m["compare"]["baseline_path"] == str(base)
    assert m["compare"]["metrics"]["mrr"]["paired"]["diff"] == pytest.approx(0.25)


def test_cli_substring_compare_and_bad_baseline(tmp_path, monkeypatch, capsys):
    p = tmp_path / "set.yaml"
    p.write_text("queries:\n  - q: alpha\n    expect: [a.md]\n    slice: literal-identifier\n")
    base = tmp_path / "base.json"
    assert _main(["eval", str(p), "--json", str(base)], {"alpha": ["x.md"]}, monkeypatch) \
        in (0, None)
    capsys.readouterr()
    assert _main(["eval", str(p), "--compare", str(base), "--json"], {"alpha": ["a.md"]},
                 monkeypatch) in (0, None)
    captured = capsys.readouterr()
    m = json.loads(captured.out)
    assert m["compare"]["metrics"]["recall_at_k"]["paired"]["diff"] == 1.0
    assert "by slice:" in captured.err and "compare vs" in captured.err

    assert _main(["eval", str(p), "--compare", str(tmp_path / "missing.json")],
                 {}, monkeypatch) == 2
    assert "--compare" in capsys.readouterr().err
