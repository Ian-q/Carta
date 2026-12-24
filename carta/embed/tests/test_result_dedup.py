"""Result de-duplication: distinct docs in the shown top_n (spec 2026-06-17)."""
from carta.search.search import _dedupe_by_source


def test_dedupe_keeps_first_occurrence_and_order():
    results = [
        {"source": "a.md", "excerpt": "1"},
        {"source": "b.md", "excerpt": "2"},
        {"source": "a.md", "excerpt": "3"},   # dup of a.md
        {"source": "c.md", "excerpt": "4"},
        {"source": "b.md", "excerpt": "5"},   # dup of b.md
    ]
    out = _dedupe_by_source(results)
    assert [h["source"] for h in out] == ["a.md", "b.md", "c.md"]
    assert out[0]["excerpt"] == "1"  # best-ranked occurrence kept


def test_dedupe_keeps_distinct_visual_pages():
    results = [
        {"source": "ds.pdf (page 20)"},
        {"source": "ds.pdf (page 20)"},   # exact dup
        {"source": "ds.pdf (page 31)"},   # different page = distinct result
    ]
    out = _dedupe_by_source(results)
    assert [h["source"] for h in out] == ["ds.pdf (page 20)", "ds.pdf (page 31)"]


def test_dedupe_passes_through_missing_source():
    results = [{"excerpt": "x"}, {"excerpt": "y"}]  # no source key
    out = _dedupe_by_source(results)
    assert len(out) == 2


from unittest.mock import MagicMock


def _run_search_with_merge(monkeypatch, tmp_path, merged, cfg):
    """Drive run_search with _rrf_merge_collections stubbed to return `merged`."""
    import carta.search.search
    monkeypatch.setattr("carta.search.search._rrf_merge_collections", lambda *a, **k: list(merged))
    monkeypatch.setattr("carta.search.search.QdrantClient", lambda *a, **kw: MagicMock())
    monkeypatch.setattr("carta.search.search.find_config", lambda: str(tmp_path / ".carta" / "config.yaml"))
    monkeypatch.setattr("carta.search.scoped.get_search_collections", lambda cfg, scope: [])
    return carta.search.search.run_search("query", cfg)


_BASE_CFG = {
    "project_name": "proj",
    "qdrant_url": "http://localhost:6333",
    "embed": {"ollama_url": "http://localhost:11434", "ollama_model": "nomic-embed-text"},
}


def test_run_search_dedupes_results_by_source(monkeypatch, tmp_path):
    merged = [
        {"source": "design.md", "type": "text", "excerpt": "1"},
        {"source": "design.md", "type": "text", "excerpt": "2"},
        {"source": "design.md", "type": "text", "excerpt": "3"},
        {"source": "acme-control.md", "type": "text", "excerpt": "4"},
        {"source": "other.md", "type": "text", "excerpt": "5"},
    ]
    cfg = {**_BASE_CFG, "search": {"top_n": 5, "dedupe_results": True,
                                   "fusion": {"visual_max_ratio": 0.2}}}
    out = _run_search_with_merge(monkeypatch, tmp_path, merged, cfg)
    assert [h["source"] for h in out] == ["design.md", "acme-control.md", "other.md"]


def test_run_search_dedupe_off_preserves_duplicates(monkeypatch, tmp_path):
    merged = [
        {"source": "a.md", "type": "text"},
        {"source": "a.md", "type": "text"},
        {"source": "b.md", "type": "text"},
    ]
    cfg = {**_BASE_CFG, "search": {"top_n": 5, "dedupe_results": False,
                                   "fusion": {"visual_max_ratio": 0.2}}}
    out = _run_search_with_merge(monkeypatch, tmp_path, merged, cfg)
    assert [h["source"] for h in out] == ["a.md", "a.md", "b.md"]


def test_run_search_caps_visual_against_top_n_after_dedup(monkeypatch, tmp_path):
    merged = [
        {"source": "v0", "type": "visual"},
        {"source": "v1", "type": "visual"},
        {"source": "t0", "type": "text"},
        {"source": "t1", "type": "text"},
        {"source": "t2", "type": "text"},
        {"source": "t3", "type": "text"},
    ]
    cfg = {**_BASE_CFG, "search": {"top_n": 5, "dedupe_results": True,
                                   "fusion": {"visual_max_ratio": 0.2}}}  # cap = 1
    out = _run_search_with_merge(monkeypatch, tmp_path, merged, cfg)
    assert sum(1 for h in out if h["type"] == "visual") == 1
    assert len(out) == 5


# ---------------------------------------------------------------------------
# #153: a file's runner-up chunks ride along as `passages` on its one result
# ---------------------------------------------------------------------------

def test_dedupe_default_attaches_no_passages():
    results = [{"source": "a.md", "type": "text", "excerpt": "1"},
               {"source": "a.md", "type": "text", "excerpt": "2"}]
    out = _dedupe_by_source(results)
    assert len(out) == 1
    assert "passages" not in out[0]


def test_dedupe_attaches_runner_up_chunks_as_passages():
    results = [
        {"source": "a.md", "type": "text", "excerpt": "a-best", "page": 1,
         "section_heading": "Intro"},
        {"source": "b.md", "type": "text", "excerpt": "b-best"},
        {"source": "a.md", "type": "text", "excerpt": "a-second", "page": 4,
         "section_heading": "Cutoff"},
        {"source": "a.md", "type": "text", "excerpt": "a-third"},
        {"source": "a.md", "type": "text", "excerpt": "a-fourth"},  # beyond the limit
    ]
    out = _dedupe_by_source(results, passages_per_result=3)
    assert [h["source"] for h in out] == ["a.md", "b.md"]  # one result per file, order kept
    assert out[0]["excerpt"] == "a-best"                   # best chunk stays the excerpt
    assert [p["excerpt"] for p in out[0]["passages"]] == ["a-second", "a-third"]
    assert out[0]["passages"][0] == {"excerpt": "a-second", "page": 4,
                                     "section_heading": "Cutoff"}
    assert "passages" not in out[1]                        # no runner-up, no key


def test_dedupe_passages_skip_visual_and_empty_chunks():
    results = [
        {"source": "a.md", "type": "text", "excerpt": "best"},
        {"source": "a.md", "type": "visual", "excerpt": "[Visual result] Page 2"},
        {"source": "a.md", "type": "text", "excerpt": ""},
        {"source": "a.md", "type": "text", "excerpt": "second"},
    ]
    out = _dedupe_by_source(results, passages_per_result=2)
    assert [p["excerpt"] for p in out[0]["passages"]] == ["second"]


def test_dedupe_passages_not_attached_to_visual_result():
    results = [{"source": "ds.pdf (page 3)", "type": "visual", "excerpt": "[Visual result]"},
               {"source": "ds.pdf (page 3)", "type": "visual", "excerpt": "[Visual result]"}]
    out = _dedupe_by_source(results, passages_per_result=3)
    assert len(out) == 1 and "passages" not in out[0]


def test_run_search_attaches_passages_from_config(monkeypatch, tmp_path):
    merged = [
        {"source": "spec.md", "type": "text", "excerpt": "loose match"},
        {"source": "other.md", "type": "text", "excerpt": "o"},
        {"source": "spec.md", "type": "text", "excerpt": "the answer"},
    ]
    cfg = {**_BASE_CFG, "search": {"top_n": 5, "dedupe_results": True,
                                   "passages_per_result": 2,
                                   "fusion": {"visual_max_ratio": 0.2}}}
    out = _run_search_with_merge(monkeypatch, tmp_path, merged, cfg)
    assert [h["source"] for h in out] == ["spec.md", "other.md"]
    assert [p["excerpt"] for p in out[0]["passages"]] == ["the answer"]


def test_run_search_passages_per_result_one_matches_old_behaviour(monkeypatch, tmp_path):
    merged = [{"source": "spec.md", "type": "text", "excerpt": "1"},
              {"source": "spec.md", "type": "text", "excerpt": "2"}]
    cfg = {**_BASE_CFG, "search": {"top_n": 5, "dedupe_results": True,
                                   "passages_per_result": 1,
                                   "fusion": {"visual_max_ratio": 0.2}}}
    out = _run_search_with_merge(monkeypatch, tmp_path, merged, cfg)
    assert len(out) == 1 and "passages" not in out[0]


# ---------------------------------------------------------------------------
# #153: with a reranker on, rerank the chunks first, then collapse by file
# ---------------------------------------------------------------------------

def _prefer_answer_reranker(monkeypatch, seen=None):
    """Cross-encoder stand-in: ranks a chunk by how answer-like its text is."""
    import carta.search.rerank as rerank_mod
    order = {"the answer": 3, "b-chunk": 2, "loose match": 1}

    def fake(query, pool, *, rr_cfg, ollama_url, top_n):
        if seen is not None:
            seen.append([h["source"] for h in pool])
        for h in pool:
            h["rerank_score"] = order.get(h.get("text", ""), 0)
        return sorted(pool, key=lambda h: h["rerank_score"], reverse=True)[:top_n]
    monkeypatch.setattr(rerank_mod, "rerank_dispatch", fake)


_RERANK_MERGED = [
    {"source": "spec.md", "type": "text", "excerpt": "loose match"},
    {"source": "b.md", "type": "text", "excerpt": "b-chunk"},
    {"source": "spec.md", "type": "text", "excerpt": "the answer"},
]


def test_rerank_scores_chunks_before_dedup_by_default(monkeypatch, tmp_path):
    seen: list = []
    _prefer_answer_reranker(monkeypatch, seen)
    cfg = {**_BASE_CFG, "search": {"top_n": 5, "dedupe_results": True,
                                   "rerank": {"enabled": True, "candidate_pool": 30}}}
    out = _run_search_with_merge(monkeypatch, tmp_path, _RERANK_MERGED, cfg)
    assert seen == [["spec.md", "b.md", "spec.md"]]        # every chunk reached the reranker
    assert [h["source"] for h in out] == ["spec.md", "b.md"]
    assert out[0]["excerpt"] == "the answer"               # the reranker's best chunk shown


def test_rerank_before_dedupe_false_keeps_old_order(monkeypatch, tmp_path):
    seen: list = []
    _prefer_answer_reranker(monkeypatch, seen)
    cfg = {**_BASE_CFG, "search": {"top_n": 5, "dedupe_results": True,
                                   "rerank": {"enabled": True, "candidate_pool": 30,
                                              "before_dedupe": False}}}
    out = _run_search_with_merge(monkeypatch, tmp_path, _RERANK_MERGED, cfg)
    assert seen == [["spec.md", "b.md"]]                   # deduped before scoring
    assert [h["source"] for h in out] == ["b.md", "spec.md"]
    assert out[1]["excerpt"] == "loose match"


def test_rerank_first_still_fills_top_n_with_distinct_files(monkeypatch, tmp_path):
    """The reranker must hand back its whole pool, not top_n chunks, or dedup
    after it would leave fewer than top_n results."""
    _prefer_answer_reranker(monkeypatch)
    merged = [{"source": f"d{i % 3}.md", "type": "text", "excerpt": str(i)} for i in range(9)]
    cfg = {**_BASE_CFG, "search": {"top_n": 3, "dedupe_results": True,
                                   "rerank": {"enabled": True, "candidate_pool": 30}}}
    out = _run_search_with_merge(monkeypatch, tmp_path, merged, cfg)
    assert sorted(h["source"] for h in out) == ["d0.md", "d1.md", "d2.md"]


def test_rerank_first_pool_covers_top_n_files_when_one_file_floods_it(monkeypatch, tmp_path):
    """candidate_pool counts chunks: when one long file fills most of it, the pool
    must grow past candidate_pool until it holds top_n distinct files, or dedup
    would leave fewer than top_n results although more files were fused."""
    seen: list = []
    _prefer_answer_reranker(monkeypatch, seen=seen)
    merged = [{"source": "long.md", "type": "text", "excerpt": f"c{i}"} for i in range(28)]
    merged += [{"source": "a.md", "type": "text", "excerpt": "a"}]
    merged += [{"source": f"o{i}.md", "type": "text", "excerpt": "o"} for i in range(6)]
    cfg = {**_BASE_CFG, "search": {"top_n": 5, "dedupe_results": True,
                                   "rerank": {"enabled": True, "candidate_pool": 30}}}
    out = _run_search_with_merge(monkeypatch, tmp_path, merged, cfg)
    assert [h["source"] for h in out] == ["long.md", "a.md", "o0.md", "o1.md", "o2.md"]
    # Grown only as far as needed: 28 + a.md + o0..o2 = 32 chunks, not the whole list.
    assert len(seen[0]) == 32


def test_rerank_first_pool_not_shrunk_below_candidate_pool(monkeypatch, tmp_path):
    """Growing for coverage never trims a pool that already holds top_n files."""
    seen: list = []
    _prefer_answer_reranker(monkeypatch, seen=seen)
    merged = [{"source": f"d{i}.md", "type": "text", "excerpt": str(i)} for i in range(40)]
    cfg = {**_BASE_CFG, "search": {"top_n": 5, "dedupe_results": True,
                                   "rerank": {"enabled": True, "candidate_pool": 30}}}
    _run_search_with_merge(monkeypatch, tmp_path, merged, cfg)
    assert len(seen[0]) == 30


def test_rerank_first_trace_blames_dedup_after_rerank(monkeypatch, tmp_path):
    """With dedup after the reranker the tracer must walk the stages in that order."""
    from carta.search.trace import format_trace
    _prefer_answer_reranker(monkeypatch)
    cfg = {**_BASE_CFG, "search": {"top_n": 5, "dedupe_results": True,
                                   "rerank": {"enabled": True, "candidate_pool": 30}}}
    stages: dict = {}
    import carta.search.search
    monkeypatch.setattr("carta.search.search._rrf_merge_collections", lambda *a, **k: list(_RERANK_MERGED))
    monkeypatch.setattr("carta.search.search.QdrantClient", lambda *a, **kw: MagicMock())
    monkeypatch.setattr("carta.search.search.find_config", lambda: str(tmp_path / ".carta" / "config.yaml"))
    monkeypatch.setattr("carta.search.scoped.get_search_collections", lambda cfg, scope: [])
    results = carta.search.search.run_search("query", cfg, trace_stages=stages)
    assert list(stages["stage_order"]).index("post_rerank") < \
        list(stages["stage_order"]).index("post_dedupe")
    out = format_trace(results, "spec", "q", ["c"], stages=stages)
    assert "spec.md" in out


def test_trace_follows_recorded_stage_order_for_rerank_first():
    """A chunk cut by candidate_pool before a rerank-first pass never reaches dedup;
    walking the default order would blame dedup for it."""
    from carta.search.trace import _trace_survival
    x = {"source": "docs/x.md"}
    stages = {"fused": [x], "rerank_pool": [], "post_rerank": [], "post_dedupe": [],
              "final": [],
              "stage_order": ("retrieved", "fused", "rerank_pool", "post_rerank",
                              "post_dedupe", "final")}
    assert _trace_survival(stages, "x.md")[2] == "rerank_pool"
