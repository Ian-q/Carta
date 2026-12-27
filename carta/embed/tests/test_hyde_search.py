"""run_search(..., hypothetical=) — HyDE on the CLI/hybrid path.

By default only the dense lane sees the hypothetical: BM25 keeps the raw query unless
the opt-in search.hyde.sparse is on (#162), and with no hypothetical nothing may change.
Spec: docs/archive/superpowers/specs/2026-09-21-hyde-hypothetical-query-design.md
"""
import math

import pytest

import carta.search.search
import carta.search.hyde as hyde

Q_VEC = [1.0, 0.0]
H_VEC = [0.0, 1.0]
BLEND = [1 / math.sqrt(2), 1 / math.sqrt(2)]


@pytest.fixture
def rig(monkeypatch):
    calls = {"lane": [], "hyp": []}
    monkeypatch.setattr("carta.search.search.find_config", lambda: "/fake/.carta/config.yaml")
    import carta.search.scoped as scoped_mod
    monkeypatch.setattr(scoped_mod, "get_search_collections", lambda cfg, scope: ["p_doc"])
    monkeypatch.setattr("carta.search.search._embed_query_or_raise", lambda q, cfg, colls, timeout=None: list(Q_VEC))
    monkeypatch.setattr("carta.search.search.collection_is_hybrid", lambda c, n: True)

    class FakeClient:
        def __init__(self, *a, **k):
            pass

    monkeypatch.setattr("carta.search.search.make_client", FakeClient)

    def fake_hybrid(client, coll_name, query, dense_vec, top_n, **kw):
        calls["lane"].append((query, list(dense_vec)))
        return []

    monkeypatch.setattr("carta.search.search._hybrid_query_collection", fake_hybrid)

    def fake_embed_hyp(text, ollama_url, model, timeout=None):
        calls["hyp"].append((text, timeout))
        return list(H_VEC)

    monkeypatch.setattr(hyde, "embed_hypothetical", fake_embed_hyp)
    cfg = {"project_name": "p", "qdrant_url": "http://q",
           "embed": {"ollama_url": "http://o", "ollama_model": "m", "colpali_enabled": False},
           "search": {"top_n": 5, "hybrid": {"enabled": True}}}
    return calls, cfg


def test_hypothetical_blends_dense_lane_and_leaves_bm25_raw(rig):
    calls, cfg = rig
    carta.search.search.run_search("why are prices stale", cfg, hypothetical="CDN copies expire only after their TTL.")
    (query, dense), = calls["lane"]
    assert query == "why are prices stale"         # BM25 lane: raw query
    assert dense == pytest.approx(BLEND)            # dense lane: blended
    assert calls["hyp"][0][0] == "CDN copies expire only after their TTL."


def test_no_hypothetical_leaves_dense_vector_untouched(rig):
    calls, cfg = rig
    carta.search.search.run_search("why are prices stale", cfg)
    assert calls["lane"][0][1] == Q_VEC
    assert calls["hyp"] == []


def test_blank_hypothetical_is_ignored(rig):
    calls, cfg = rig
    carta.search.search.run_search("why are prices stale", cfg, hypothetical="   ")
    assert calls["lane"][0][1] == Q_VEC
    assert calls["hyp"] == []


def test_hypothetical_embed_gets_the_wall_clock_budget(rig):
    calls, cfg = rig
    carta.search.search.run_search("q", cfg, timeout_s=5, hypothetical="h")
    budget = calls["hyp"][0][1]
    assert budget is not None and 0 < budget <= 5


def test_hypothetical_embed_failure_is_surfaced_not_swallowed(rig, monkeypatch):
    calls, cfg = rig

    def boom(*a, **k):
        raise ConnectionError("ollama down")

    monkeypatch.setattr(hyde, "embed_hypothetical", boom)
    with pytest.raises(RuntimeError, match="hypothetical"):
        carta.search.search.run_search("q", cfg, hypothetical="h")


def test_dense_only_path_also_receives_the_blend(rig, monkeypatch):
    """Hybrid disabled / legacy unnamed collection: query_points gets the dense vector
    directly, so it must be the blended one too."""
    calls, cfg = rig
    cfg["search"]["hybrid"]["enabled"] = False
    sent = []

    class Resp:
        points = []

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def query_points(self, **kw):
            sent.append(kw["query"])
            return Resp()

    monkeypatch.setattr("carta.search.search.make_client", FakeClient)
    carta.search.search.run_search("why are prices stale", cfg, hypothetical="h")
    assert sent and sent[0] == pytest.approx(BLEND)


def test_visual_only_search_never_embeds_the_hypothetical(rig, monkeypatch):
    """No text collection -> no text query vector -> nothing to blend (ColPali keeps the raw query)."""
    calls, cfg = rig
    import carta.search.scoped as scoped_mod
    monkeypatch.setattr(scoped_mod, "get_search_collections", lambda cfg, scope: ["p_visual"])
    monkeypatch.setattr("carta.search.search._embed_query_or_raise", lambda q, cfg, colls, timeout=None: None)
    carta.search.search.run_search("why are prices stale", cfg, hypothetical="h")
    assert calls["hyp"] == []


# --- BM25 lane HyDE (#162): exercised through the real _hybrid_query_collection, so the
# sparse vector actually sent to Qdrant is what is asserted. ---

# A stand-in for fastembed's Qdrant/bm25 query encoder: each distinct word once, weight 1.
_VOCAB: dict[str, int] = {}


def _bow_sparse(text, model_name=None):
    from carta.embed.sparse import SparseVec
    ids = []
    for w in text.lower().split():
        i = _VOCAB.setdefault(w, len(_VOCAB))
        if i not in ids:
            ids.append(i)
    return SparseVec(indices=ids, values=[1.0] * len(ids))


def _weights(sv):
    inv = {i: w for w, i in _VOCAB.items()}
    return {inv[i]: v for i, v in zip(sv.indices, sv.values)}


@pytest.fixture
def lanes(monkeypatch):
    """Real hybrid path; capture what each lane sends to Qdrant."""
    sent = {"dense": [], "bm25": []}
    monkeypatch.setattr("carta.search.search.find_config", lambda: "/fake/.carta/config.yaml")
    import carta.search.scoped as scoped_mod
    monkeypatch.setattr(scoped_mod, "get_search_collections", lambda cfg, scope: ["p_doc"])
    monkeypatch.setattr("carta.search.search._embed_query_or_raise", lambda q, cfg, colls, timeout=None: list(Q_VEC))
    monkeypatch.setattr("carta.search.search.collection_is_hybrid", lambda c, n: True)
    monkeypatch.setattr("carta.search.hybrid.embed_sparse_query", _bow_sparse)
    monkeypatch.setattr(hyde, "embed_hypothetical", lambda text, url, model, timeout=None: list(H_VEC))

    class Resp:
        points = ()

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def query_points(self, **kw):
            sent[kw["using"]].append(kw["query"])
            return Resp()

    monkeypatch.setattr("carta.search.search.make_client", FakeClient)
    cfg = {"project_name": "p", "qdrant_url": "http://q",
           "embed": {"ollama_url": "http://o", "ollama_model": "m", "colpali_enabled": False},
           "search": {"top_n": 5, "hybrid": {"enabled": True}}}
    return sent, cfg


QUERY = "why are prices stale"
HYP = "edge copies expire after their ttl"


def test_sparse_hyde_off_sends_the_raw_query_to_bm25(lanes):
    sent, cfg = lanes
    carta.search.search.run_search(QUERY, cfg, hypothetical=HYP)
    (sv,) = sent["bm25"]
    assert _weights(sv) == {w: 1.0 for w in QUERY.split()}


def test_sparse_hyde_off_is_identical_to_no_hypothetical(lanes):
    sent, cfg = lanes
    carta.search.search.run_search(QUERY, cfg)
    carta.search.search.run_search(QUERY, cfg, hypothetical=HYP)
    a, b = sent["bm25"]
    assert (a.indices, a.values) == (b.indices, b.values)


def test_sparse_hyde_on_weights_query_n_times_plus_hypothetical(lanes):
    sent, cfg = lanes
    cfg["search"]["hyde"] = {"sparse": True, "sparse_query_repeat": 5}
    carta.search.search.run_search(QUERY, cfg, hypothetical=HYP)
    (sv,) = sent["bm25"]
    want = {w: 5.0 for w in QUERY.split()}
    want.update({w: 1.0 for w in HYP.split()})
    assert _weights(sv) == want


def test_sparse_hyde_cli_override_turns_it_on_with_default_repeat(lanes):
    sent, cfg = lanes
    carta.search.search.run_search(QUERY, cfg, hypothetical=HYP, hyde_sparse=True)
    w = _weights(sent["bm25"][0])
    assert w["prices"] == 1.0 and w["ttl"] == 1.0


def test_sparse_hyde_cli_override_turns_it_off(lanes):
    sent, cfg = lanes
    cfg["search"]["hyde"] = {"sparse": True}
    carta.search.search.run_search(QUERY, cfg, hypothetical=HYP, hyde_sparse=False)
    assert _weights(sent["bm25"][0]) == {w: 1.0 for w in QUERY.split()}


@pytest.mark.parametrize("hyp", [None, "", "   "])
def test_sparse_hyde_on_without_hypothetical_leaves_bm25_raw(lanes, hyp):
    sent, cfg = lanes
    cfg["search"]["hyde"] = {"sparse": True}
    carta.search.search.run_search(QUERY, cfg, hypothetical=hyp)
    assert _weights(sent["bm25"][0]) == {w: 1.0 for w in QUERY.split()}


def test_sparse_hyde_does_not_change_the_dense_lane(lanes):
    sent, cfg = lanes
    carta.search.search.run_search(QUERY, cfg, hypothetical=HYP)
    cfg["search"]["hyde"] = {"sparse": True}
    carta.search.search.run_search(QUERY, cfg, hypothetical=HYP)
    off, on = sent["dense"]
    assert off == on == pytest.approx(BLEND)
