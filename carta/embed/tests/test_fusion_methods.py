"""Lane-fusion alternatives (#160): weighted RRF, DBSF and a convex combination.

Small fixed lane lists with hand-computed expectations. The shipped default
(`rrf` at k=2) must stay exactly what it was.
"""
import random
from unittest.mock import MagicMock

import pytest
import yaml

from carta.config import ConfigError, DEFAULTS, fusion_settings, load_config
from carta.embed import pipeline


def _pt(pid, score=1.0):
    p = MagicMock()
    p.id = pid
    p.score = score
    p.payload = {"file_path": f"docs/{pid}.md", "text": pid}
    return p


def _ids(fused):
    return [f["point"].id for f in fused]


def _fusion(method, **hybrid):
    return fusion_settings({"fusion": method, **hybrid})


# Fixed lanes: a/b/c in dense (cosine), b/a/d in sparse (BM25 magnitudes).
DENSE = [("a", 0.90), ("b", 0.70), ("c", 0.40)]
SPARSE = [("b", 12.0), ("a", 9.0), ("d", 3.0)]


def _lanes(dense=DENSE, sparse=SPARSE):
    return [_pt(i, s) for i, s in dense], [_pt(i, s) for i, s in sparse]


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------

def test_default_is_plain_rrf():
    assert DEFAULTS["search"]["hybrid"]["fusion"] == "rrf"
    assert fusion_settings({}) == {"method": "rrf",
                                   "weights": {"dense": 1.0, "sparse": 1.0},
                                   "alpha": 0.5}


@pytest.mark.parametrize("hybrid, field", [
    ({"fusion": "rrf60"}, "search.hybrid.fusion"),
    ({"fusion_weights": {"dense": -1}}, "fusion_weights.dense"),
    ({"fusion_weights": {"sparse": "lots"}}, "fusion_weights.sparse"),
    ({"fusion_weights": [1, 1]}, "fusion_weights"),
    ({"fusion_alpha": 1.5}, "fusion_alpha"),
    ({"fusion_alpha": True}, "fusion_alpha"),
])
def test_fusion_settings_rejects_bad_values(hybrid, field):
    with pytest.raises(ConfigError, match=field):
        fusion_settings(hybrid)


def test_load_config_validates_fusion(tmp_path):
    raw = {"project_name": "demo", "qdrant_url": "http://localhost:6333",
           "search": {"hybrid": {"fusion": "convex", "fusion_alpha": 0.7}}}
    p = tmp_path / "config.yaml"
    p.write_text(yaml.dump(raw))
    cfg = load_config(p)
    assert fusion_settings(cfg["search"]["hybrid"])["alpha"] == 0.7
    # partial weights merge with the defaults
    raw["search"]["hybrid"] = {"fusion": "weighted_rrf", "fusion_weights": {"sparse": 0.5}}
    p.write_text(yaml.dump(raw))
    w = fusion_settings(load_config(p)["search"]["hybrid"])["weights"]
    assert w == {"dense": 1.0, "sparse": 0.5}
    raw["search"]["hybrid"] = {"fusion": "borda"}
    p.write_text(yaml.dump(raw))
    with pytest.raises(ConfigError, match="search.hybrid.fusion"):
        load_config(p)


# ---------------------------------------------------------------------------
# rrf: unchanged
# ---------------------------------------------------------------------------

def test_rrf_with_settings_is_identical_to_no_settings():
    """Passing the resolved default settings must not change a single float."""
    rng = random.Random(160)
    for _ in range(300):
        ids = [f"p{i}" for i in range(8)]
        dense = [_pt(i, rng.random()) for i in rng.sample(ids, rng.randint(0, 8))]
        sparse = [_pt(i, rng.random() * 20) for i in rng.sample(ids, rng.randint(0, 8))]
        for k in (2, 60):
            before = pipeline._fuse_lanes(dense, sparse, top_n=8, k=k)
            after = pipeline._fuse_lanes(dense, sparse, top_n=8, k=k, fusion=fusion_settings({}))
            assert [(e["point"].id, e["score"], e["ranks"], e["dense_score"]) for e in before] \
                == [(e["point"].id, e["score"], e["ranks"], e["dense_score"]) for e in after]


# ---------------------------------------------------------------------------
# weighted_rrf
# ---------------------------------------------------------------------------

def test_weighted_rrf_equal_weights_equals_rrf():
    rng = random.Random(1600)
    for _ in range(300):
        ids = [f"p{i}" for i in range(8)]
        dense = [_pt(i, rng.random()) for i in rng.sample(ids, rng.randint(0, 8))]
        sparse = [_pt(i, rng.random() * 20) for i in rng.sample(ids, rng.randint(0, 8))]
        rrf = pipeline._fuse_lanes(dense, sparse, top_n=8, k=2)
        w = pipeline._fuse_lanes(dense, sparse, top_n=8, k=2, fusion=_fusion("weighted_rrf"))
        assert _ids(rrf) == _ids(w)
        assert [e["score"] for e in rrf] == [e["score"] for e in w]


def test_weighted_rrf_known_numbers():
    dense, sparse = _lanes()
    fused = pipeline._fuse_lanes(
        dense, sparse, top_n=4, k=2,
        fusion=_fusion("weighted_rrf", fusion_weights={"dense": 2.0, "sparse": 1.0}))
    s = {e["point"].id: e["score"] for e in fused}
    assert s["a"] == pytest.approx(2 / 2 + 1 / 3)
    assert s["b"] == pytest.approx(2 / 3 + 1 / 2)
    assert s["c"] == pytest.approx(2 / 4)
    assert s["d"] == pytest.approx(1 / 4)
    assert _ids(fused) == ["a", "b", "c", "d"]


def test_weighted_rrf_zero_weight_lane_still_admits_its_hits():
    """A zero-weighted lane contributes no score but its points are still
    candidates, with their rank recorded."""
    dense, sparse = _lanes()
    fused = pipeline._fuse_lanes(
        dense, sparse, top_n=4, k=2,
        fusion=_fusion("weighted_rrf", fusion_weights={"dense": 1.0, "sparse": 0.0}))
    assert _ids(fused) == ["a", "b", "c", "d"]
    assert fused[-1]["score"] == 0.0 and fused[-1]["ranks"] == {"dense": None, "sparse": 2}


# ---------------------------------------------------------------------------
# dbsf
# ---------------------------------------------------------------------------

def test_dbsf_lane_normalisation_known_numbers():
    # scores 1, 2, 3: mean 2, population σ = sqrt(2/3); interval 2 ± 3σ
    sigma = (2 / 3) ** 0.5
    lo, hi = 2 - 3 * sigma, 2 + 3 * sigma
    got = pipeline._lane_norm_dbsf([1.0, 2.0, 3.0])
    assert got == pytest.approx([(1 - lo) / (hi - lo), 0.5, (3 - lo) / (hi - lo)])
    assert got[0] == pytest.approx(0.5 - 1 / (6 * sigma) * 1)   # (1-lo)/6σ


def test_dbsf_clips_to_unit_interval():
    # one outlier far past mean+3σ of the rest still lands at <= 1
    scores = [1.0] * 30 + [1000.0]
    got = pipeline._lane_norm_dbsf(scores)
    assert all(0.0 <= g <= 1.0 for g in got)


def test_dbsf_degenerate_lane_scores_half():
    assert pipeline._lane_norm_dbsf([7.0]) == [0.5]
    assert pipeline._lane_norm_dbsf([3.0, 3.0]) == [0.5, 0.5]


def test_dbsf_fusion_sums_normalised_lanes():
    dense, sparse = _lanes()
    fused = pipeline._fuse_lanes(dense, sparse, top_n=4, fusion=_fusion("dbsf"))
    nd = dict(zip("abc", pipeline._lane_norm_dbsf([0.90, 0.70, 0.40])))
    ns = dict(zip("bad", pipeline._lane_norm_dbsf([12.0, 9.0, 3.0])))
    s = {e["point"].id: e["score"] for e in fused}
    assert s["a"] == pytest.approx(nd["a"] + ns["a"])
    assert s["b"] == pytest.approx(nd["b"] + ns["b"])
    assert s["c"] == pytest.approx(nd["c"])          # dense-only: sparse adds 0
    assert s["d"] == pytest.approx(ns["d"])          # sparse-only: dense adds 0
    assert _ids(fused) == sorted(s, key=lambda i: -s[i])


# ---------------------------------------------------------------------------
# convex
# ---------------------------------------------------------------------------

def test_convex_alpha_one_is_dense_order():
    dense, sparse = _lanes()
    fused = pipeline._fuse_lanes(dense, sparse, top_n=4,
                                 fusion=_fusion("convex", fusion_alpha=1.0))
    # dense lane order, then the sparse-only hit (it scores 0, as does the dense
    # lane's last hit; the tie breaks on dense rank, so the dense hit leads)
    assert _ids(fused) == ["a", "b", "c", "d"]


def test_convex_alpha_zero_is_sparse_order():
    dense, sparse = _lanes()
    fused = pipeline._fuse_lanes(dense, sparse, top_n=4,
                                 fusion=_fusion("convex", fusion_alpha=0.0))
    assert _ids(fused) == ["b", "a", "d", "c"]


def test_convex_known_numbers():
    dense, sparse = _lanes()
    fused = pipeline._fuse_lanes(dense, sparse, top_n=4,
                                 fusion=_fusion("convex", fusion_alpha=0.25))
    s = {e["point"].id: e["score"] for e in fused}
    # dense min-max: a 1, b 0.6, c 0 ; sparse min-max: b 1, a 2/3, d 0
    assert s["a"] == pytest.approx(0.25 * 1 + 0.75 * 2 / 3)
    assert s["b"] == pytest.approx(0.25 * 0.6 + 0.75 * 1)
    assert s["c"] == pytest.approx(0.0) and s["d"] == pytest.approx(0.0)
    # alpha < 0.5: ties break on the sparse lane first, so d (sparse 2) leads c
    assert _ids(fused) == ["b", "a", "d", "c"]


def test_minmax_single_hit_lane():
    assert pipeline._lane_norm_minmax([0.3]) == [1.0]


# ---------------------------------------------------------------------------
# shared edge cases
# ---------------------------------------------------------------------------

ALL_METHODS = ["rrf", "weighted_rrf", "dbsf", "convex"]


@pytest.mark.parametrize("method", ALL_METHODS)
def test_empty_lanes(method):
    f = _fusion(method)
    assert pipeline._fuse_lanes([], [], top_n=5, fusion=f) == []
    only_dense = pipeline._fuse_lanes([_pt("a", 0.8), _pt("b", 0.3)], [], top_n=5, fusion=f)
    assert _ids(only_dense) == ["a", "b"]
    only_sparse = pipeline._fuse_lanes([], [_pt("x", 4.0), _pt("y", 1.0)], top_n=5, fusion=f)
    assert _ids(only_sparse) == ["x", "y"]
    assert only_sparse[0]["dense_score"] is None


@pytest.mark.parametrize("method", ALL_METHODS)
def test_single_lane_hits_are_admitted_with_ranks(method):
    dense, sparse = _lanes()
    fused = {e["point"].id: e for e in
             pipeline._fuse_lanes(dense, sparse, top_n=10, fusion=_fusion(method))}
    assert set(fused) == {"a", "b", "c", "d"}
    assert fused["c"]["ranks"] == {"dense": 2, "sparse": None}
    assert fused["d"]["ranks"] == {"dense": None, "sparse": 2}
    assert fused["a"]["ranks"] == {"dense": 0, "sparse": 1}
    assert fused["a"]["dense_score"] == pytest.approx(0.90)
    assert fused["b"]["dense_score"] == pytest.approx(0.70)   # never the BM25 magnitude
    assert fused["d"]["dense_score"] is None


@pytest.mark.parametrize("method", ALL_METHODS)
def test_ties_are_deterministic(method):
    """Two points with mirrored lanes tie under every method; the order must
    not depend on input order or dict iteration."""
    a1, b1 = _pt("a", 0.5), _pt("b", 0.5)
    first = pipeline._fuse_lanes([a1, b1], [_pt("b", 2.0), _pt("a", 2.0)],
                                 top_n=2, fusion=_fusion(method))
    second = pipeline._fuse_lanes([a1, b1], [_pt("b", 2.0), _pt("a", 2.0)],
                                  top_n=2, fusion=_fusion(method))
    assert _ids(first) == _ids(second)
    assert first[0]["score"] == pytest.approx(first[1]["score"])


@pytest.mark.parametrize("method", ALL_METHODS)
def test_top_n_truncates(method):
    dense, sparse = _lanes()
    assert len(pipeline._fuse_lanes(dense, sparse, top_n=2, fusion=_fusion(method))) == 2


# ---------------------------------------------------------------------------
# the recall hook's gate still works whatever the fusion
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("method", ALL_METHODS)
def test_hook_gate_reads_ranks_and_dense_cosine_under_every_fusion(method):
    """The hook gates on lane RANK agreement and the dense lane's RAW cosine,
    never the fused score. Both must survive a non-RRF fusion unchanged."""
    from carta.hook.hook import _gate_zone

    def hits_for(dense, sparse):
        fused = pipeline._fuse_lanes(dense, sparse, top_n=5, k=2, fusion=_fusion(method))
        return [pipeline._text_hit(e["point"].payload, e["score"], e["ranks"], e["dense_score"])
                for e in fused]

    # top hit rank 0 in both lanes, good cosine -> inject without the judge
    hits = hits_for([_pt("a", 0.91), _pt("b", 0.70)], [_pt("a", 15.0), _pt("b", 2.0)])
    assert hits[0]["lane_ranks"] == {"dense": 0, "sparse": 0}
    assert hits[0]["dense_score"] == pytest.approx(0.91)
    assert _gate_zone(hits, agree_rank=1, low=0.65) == "inject"

    # same ranks, but the dense cosine measures irrelevance -> silent
    hits = hits_for([_pt("a", 0.40), _pt("b", 0.30)], [_pt("a", 15.0), _pt("b", 2.0)])
    assert _gate_zone(hits, agree_rank=1, low=0.65) == "silent"

    # lanes disagree -> judge
    hits = hits_for([_pt("a", 0.91), _pt("b", 0.70)], [_pt("b", 15.0), _pt("a", 2.0)])
    assert _gate_zone(hits, agree_rank=1, low=0.65) == "judge"

    # sparse-only top hit carries no cosine -> never silenced
    hits = hits_for([], [_pt("x", 15.0)])
    assert hits[0]["dense_score"] is None
    assert _gate_zone(hits, agree_rank=1, low=0.65) == "judge"


def test_hybrid_query_collection_passes_fusion_through(monkeypatch):
    dense, sparse = _lanes()
    monkeypatch.setattr(pipeline, "_lane_queries", lambda *a, **k: (dense, sparse))
    fused = pipeline._hybrid_query_collection(
        None, "c", "q", [0.0], 4, prefetch_limit=10, bm25_model="m",
        fusion=_fusion("convex", fusion_alpha=0.0))
    assert _ids(fused) == ["b", "a", "d", "c"]


def test_trace_label_names_the_method():
    from carta.search.trace import fusion_label
    assert fusion_label({}) == "dense+sparse RRF, k=2"
    assert "k=60" in fusion_label({"rrf_k": 60})
    assert "DBSF" in fusion_label({"fusion": "dbsf"})
    assert "alpha=0.7" in fusion_label({"fusion": "convex", "fusion_alpha": 0.7})
    assert "sparse 0.5" in fusion_label({"fusion": "weighted_rrf",
                                         "fusion_weights": {"dense": 1.0, "sparse": 0.5}})
