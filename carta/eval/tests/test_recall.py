"""`carta eval recall`: loading, matching, scoring and the CLI, against mocked search."""
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from carta.eval.recall import (Expectation, RecallQuery, format_report, load_recall_queries,
                               path_matches, run_recall_eval, score_query, text_contains)

EXAMPLE = Path(__file__).resolve().parents[1] / "datasets" / "recall-example.yaml"


def _doc(source, text="", score=0.5):
    return {"source": source, "text": text, "score": score}


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def test_example_file_loads():
    qs = load_recall_queries(EXAMPLE)
    assert [q.id for q in qs] == ["boil-cutoff", "element-rating", "status-frame-rate",
                                  "descale-steps", "dry-boil-session"]
    assert qs[1].expect == [Expectation("docs/hardware/heating-element.pdf", "1800 W"),
                            Expectation("docs/hardware/power-budget.xlsx", None)]
    assert qs[0].notes and qs[0].collection == "docs"
    assert qs[4].collection == "sessions"


def _write(tmp_path, text):
    p = tmp_path / "q.yaml"
    p.write_text(text)
    return p


@pytest.mark.parametrize("body, msg", [
    ("queries:\n  - query: x\n    expect: a.md\n", "missing 'id'"),
    ("queries:\n  - id: a\n    expect: a.md\n", "missing 'query'"),
    ("queries:\n  - id: a\n    query: x\n", "at least one source"),
    ("queries:\n  - id: a\n    query: x\n    expect: ['  ']\n", "no 'source'"),
    ("queries:\n  - id: a\n    query: x\n    expect: [{path: a.md}]\n", "unknown expect key"),
    ("queries:\n  - {id: a, query: x, expect: a.md}\n  - {id: a, query: y, expect: b.md}\n",
     "duplicate id"),
    ("queries:\n  - {id: a, query: x, expect: a.md, collection: code}\n", "collection"),
    ("queries:\n  - {q: x, expect: [a.md]}\n", "uses 'q'"),
    ("queries: []\n", "no queries"),
    ("- just a list\n", "'queries' list"),
])
def test_load_rejects_bad_entries(tmp_path, body, msg):
    with pytest.raises(ValueError, match=msg):
        load_recall_queries(_write(tmp_path, body))


def test_top_level_collection_is_the_default(tmp_path):
    qs = load_recall_queries(_write(
        tmp_path, "collection: sessions\nqueries:\n"
                  "  - {id: a, query: x, expect: sess-1}\n"
                  "  - {id: b, query: y, expect: d.md, collection: docs}\n"))
    assert [q.collection for q in qs] == ["sessions", "docs"]


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("expected, actual, ok", [
    ("docs/a.md", "docs/a.md", True),
    ("./docs/a.md", "docs/a.md", True),
    ("a.md", "docs/sub/a.md", True),          # suffix on a '/' boundary
    ("a.md", "docs/sub/data.md", False),      # not a bare substring
    ("docs/a.md", "docs/a.md.bak", False),
    ("docs/*.pdf", "docs/x.pdf", True),
    ("docs/*.pdf", "docs/x.md", False),
    ("*.xlsx", "docs/hw/budget.xlsx", True),
    ("docs/a.md", "", False),
])
def test_path_matches(expected, actual, ok):
    assert path_matches(expected, actual) is ok


def test_contains_ignores_case_and_whitespace():
    assert text_contains("cutoff at 98 °C", "The heater has a CUTOFF\n  at 98 °C here")
    assert not text_contains("1800 W", "rated 1500 W")
    assert text_contains(None, "")


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def test_score_query_ranks_and_reports_each_expectation():
    rq = RecallQuery("q", "x", [Expectation("docs/a.pdf", "1800 W"), Expectation("b.xlsx")])
    hits = [_doc("docs/z.md"), _doc("docs/a.pdf", "rated 1500 W"),
            _doc("docs/a.pdf", "draws 1800 W"), _doc("docs/hw/b.xlsx")]
    row = score_query(rq, hits, k=10)
    assert row["rank"] == 3
    assert row["expect"][0] == {"source": "docs/a.pdf", "contains": "1800 W",
                                "rank": 3, "source_rank": 2}
    assert row["expect"][1]["rank"] == 4
    assert row["hit_at_5"] and not row["hit_at_1"]
    assert row["reciprocal_rank"] == pytest.approx(1 / 3)
    assert [r["source"] for r in row["results"]] == ["docs/z.md", "docs/a.pdf", "docs/a.pdf",
                                                     "docs/hw/b.xlsx"]


def test_source_found_without_the_answer_is_a_miss():
    rq = RecallQuery("q", "x", [Expectation("docs/a.pdf", "1800 W")])
    row = score_query(rq, [_doc("docs/a.pdf", "[Visual result] Page 3 - docs/a.pdf")], k=10)
    assert row["rank"] is None
    assert row["expect"][0]["source_rank"] == 1


def test_only_top_k_counts():
    rq = RecallQuery("q", "x", [Expectation("docs/a.md")])
    hits = [_doc(f"docs/n{i}.md") for i in range(5)] + [_doc("docs/a.md")]
    assert score_query(rq, hits, k=5)["rank"] is None
    assert score_query(rq, hits, k=10)["rank"] == 6


def test_sessions_match_on_id_prefix_or_transcript_path():
    rq = RecallQuery("q", "x", [Expectation("sess-dry")], collection="sessions")
    hit = {"session_id": "sess-dryboil-1234", "transcript_path": "/t/abc.jsonl", "text": ""}
    assert score_query(rq, [hit], k=5)["rank"] == 1
    rq2 = RecallQuery("q", "x", [Expectation("abc.jsonl")], collection="sessions")
    assert score_query(rq2, [hit], k=5)["rank"] == 1
    rq3 = RecallQuery("q", "x", [Expectation("dryboil")], collection="sessions")
    assert score_query(rq3, [hit], k=5)["rank"] is None   # not a prefix


def test_example_file_end_to_end_with_mocked_backends():
    """Every query in the example hits, at the ranks the fake backend puts them."""
    docs = {
        "at what temperature does the heater switch itself off":
            [_doc("docs/firmware/thermal-control.md", "Hard cutoff at 98 °C, then hold.")],
        "how much power does the heating element draw":
            [_doc("docs/README.md"), _doc("docs/hardware/power-budget.xlsx", "element 1800")],
        "how often is the status message broadcast":
            [_doc("docs/protocol/other.md")] * 3 + [_doc("docs/protocol/messages.md",
                                                         "STATUS: every 200 ms")],
        "steps to clear limescale from the tank":
            [_doc("docs/procedures/descale.md", "Fill with Citric Acid solution")],
    }
    sessions = {"when we chased the heater turning on with an empty tank":
                [{"session_id": "x"}, {"session_id": "sess-dryboil-77", "text": ""}]}
    m = run_recall_eval(load_recall_queries(EXAMPLE),
                        {"docs": lambda q, k: docs[q], "sessions": lambda q, k: sessions[q]})
    ranks = {r["id"]: r["rank"] for r in m["queries"]}
    assert ranks == {"boil-cutoff": 1, "element-rating": 2, "status-frame-rate": 4,
                     "descale-steps": 1, "dry-boil-session": 2}
    assert m["hit_at_1"] == pytest.approx(2 / 5)
    assert m["hit_at_5"] == 1.0
    assert m["mrr"] == pytest.approx((1 + 0.5 + 0.25 + 1 + 0.5) / 5)
    assert set(m["by_collection"]) == {"docs", "sessions"}
    assert m["by_collection"]["sessions"]["n"] == 1
    json.dumps(m)


def test_search_error_is_a_reported_miss():
    rq = RecallQuery("q", "x", [Expectation("a.md")])

    def boom(q, k):
        raise ConnectionError("qdrant down")
    m = run_recall_eval([rq], {"docs": boom})
    assert m["n_errors"] == 1 and m["hit_at_5"] == 0.0
    assert "qdrant down" in m["queries"][0]["error"]
    assert "search error" in format_report(m)


def test_k_below_five_is_refused():
    with pytest.raises(ValueError, match="at least 5"):
        run_recall_eval([RecallQuery("q", "x", [Expectation("a.md")])], {"docs": lambda q, k: []},
                        k=3)


def test_report_shows_what_came_back_for_a_miss():
    rq = RecallQuery("miss-me", "x", [Expectation("docs/a.pdf", "1800 W")])
    m = run_recall_eval([rq], {"docs": lambda q, k: [_doc("docs/a.pdf", "nope"),
                                                     _doc("docs/b.md")]})
    out = format_report(m)
    assert "[MISS] miss-me" in out
    assert 'docs/a.pdf at 1 without "1800 W"' in out
    assert "got: 1 docs/a.pdf, 2 docs/b.md" in out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

CFG = {"project_name": "p", "qdrant_url": "http://localhost:6333",
       "embed": {"ollama_model": "m"},
       "search": {"top_n": 5, "rerank": {"enabled": True}}}


def _main(argv, results, monkeypatch, seen_cfgs=None):
    """Run `carta <argv>` with run_search answering from ``results[query]``."""
    from carta import cli

    def fake_run_search(query, c, verbose=False, stats=None):
        if seen_cfgs is not None:
            seen_cfgs.append(c)
        if stats is not None:
            stats["rerank_applied"] = c["search"]["rerank"]["enabled"]
        return [{"score": 1.0, "source": s, "excerpt": t, "type": "text"}
                for s, t in results.get(query, [])][: c["search"]["top_n"]]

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
     "  - {id: one, query: alpha, expect: [{source: docs/a.md, contains: answer}]}\n"
     "  - {id: two, query: beta, expect: docs/b.md}\n")
R = {"alpha": [("docs/a.md", "the answer is 4")],
     "beta": [("docs/x.md", "")] * 5 + [("docs/b.md", "")]}


def test_cli_text_report(tmp_path, monkeypatch, capsys):
    p = _write(tmp_path, Q)
    assert _main(["eval", "recall", str(p)], R, monkeypatch) == 0
    out = capsys.readouterr().out
    assert "recall eval: 2 queries  k=10  search=carta search" in out
    assert "hit@1=0.500  hit@5=0.500  hit@10=1.000  MRR=0.583" in out
    assert "[1]    one  docs/a.md" in out
    assert "[6]    two  docs/b.md" in out
    assert "rerank: applied on 2/2 docs queries" in out


def test_cli_json_to_stdout_is_pure_json(tmp_path, monkeypatch, capsys):
    p = _write(tmp_path, Q)
    assert _main(["eval", "recall", str(p), "--json"], R, monkeypatch) == 0
    m = json.loads(capsys.readouterr().out)
    assert m["hit_at_1"] == 0.5 and m["k"] == 10 and m["search"] == "carta search"
    assert m["queries"][0]["expect"][0]["rank"] == 1
    assert m["passed"] is True and m["min_hit5"] is None


def test_cli_json_to_file(tmp_path, monkeypatch, capsys):
    p = _write(tmp_path, Q)
    out_json = tmp_path / "m.json"
    assert _main(["eval", "recall", str(p), "--json", str(out_json)], R, monkeypatch) == 0
    assert json.loads(out_json.read_text())["n_queries"] == 2
    assert "metrics written to" in capsys.readouterr().out


def test_cli_min_hit5_gate(tmp_path, monkeypatch, capsys):
    p = _write(tmp_path, Q)
    assert _main(["eval", "recall", str(p), "--min-hit5", "0.5"], R, monkeypatch) == 0
    assert "gate: hit@5 0.500 vs --min-hit5 0.500: PASS" in capsys.readouterr().out
    assert _main(["eval", "recall", str(p), "--min-hit5", "0.6"], R, monkeypatch) == 3
    assert ": FAIL" in capsys.readouterr().out
    assert _main(["eval", "recall", str(p), "--min-hit5", "0.6", "--json"], R, monkeypatch) == 3
    assert json.loads(capsys.readouterr().out)["passed"] is False
    assert _main(["eval", "recall", str(p), "--min-hit5", "80"], R, monkeypatch) == 2


def test_cli_hook_mode_uses_the_hook_search_cfg(tmp_path, monkeypatch, capsys):
    from carta.hook.hook import hook_search_cfg
    p = _write(tmp_path, Q)
    seen: list = []
    assert _main(["eval", "recall", str(p), "--hook", "-k", "5"], R, monkeypatch, seen) == 0
    assert seen and all(c["search"]["rerank"]["enabled"] is False for c in seen)
    assert all(c["embed"]["colpali_enabled"] is False for c in seen)
    expected = hook_search_cfg(CFG)
    assert {k: v for k, v in seen[0]["search"].items() if k != "top_n"} == \
        {k: v for k, v in expected["search"].items() if k != "top_n"}
    out = capsys.readouterr().out
    assert "search=hook" in out and "k=5" in out
    assert "rerank:" not in out


def test_cli_search_error_exits_1(tmp_path, monkeypatch, capsys):
    from carta import cli
    p = _write(tmp_path, Q)
    monkeypatch.setattr("sys.argv", ["carta", "eval", "recall", str(p)])
    with patch("carta.cli.find_config", return_value=Path("/fake/.carta/config.yaml")), \
         patch("carta.config.load_config", return_value=CFG), \
         patch("carta.embed.pipeline.run_search", side_effect=ConnectionError("down")):
        with pytest.raises(SystemExit) as e:
            cli.main()
    assert e.value.code == 1
    assert "failed to search" in capsys.readouterr().err


def test_cli_recall_without_a_file_and_stray_flags(tmp_path, monkeypatch, capsys):
    assert _main(["eval", "recall"], R, monkeypatch) == 2
    legacy = _write(tmp_path, "queries:\n  - q: alpha\n    expect: [a.md]\n")
    assert _main(["eval", str(legacy), "--min-hit5", "0.5"], R, monkeypatch) == 2
    assert "eval recall` only" in capsys.readouterr().err


def test_legacy_eval_json_to_stdout(tmp_path, monkeypatch, capsys):
    """`carta eval <set> --json` with no PATH: JSON on stdout, the report on stderr."""
    legacy = _write(tmp_path, "queries:\n  - q: alpha\n    expect: [a.md]\n")
    assert _main(["eval", str(legacy), "--json"], R, monkeypatch) in (0, None)
    captured = capsys.readouterr()
    assert json.loads(captured.out)["recall_at_k"] == 1.0
    assert "queries=1" in captured.err


def test_docs_search_fn_checks_contains_against_passages_too():
    """#153: an answer carried in a runner-up passage counts — the user is shown it."""
    from carta.eval.recall import docs_search_fn
    hits = [{"source": "docs/spec.md", "excerpt": "loose match", "score": 0.5,
             "passages": [{"excerpt": "cutoff at 98 C", "page": 4, "section_heading": ""}]}]
    with patch("carta.embed.pipeline.run_search", return_value=hits):
        out = docs_search_fn({"search": {}})("q", 10)
    assert "loose match" in out[0]["text"] and "cutoff at 98 C" in out[0]["text"]


def test_hook_search_cfg_turns_passages_off():
    """The hook shows one excerpt per hit, so `eval recall --hook` must not credit passages."""
    from carta.hook.hook import hook_search_cfg
    cfg = {"search": {"passages_per_result": 3}, "embed": {}}
    assert hook_search_cfg(cfg)["search"]["passages_per_result"] == 1
