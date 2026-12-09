"""HyDE blend + hypothetical embed (spec: docs/superpowers/specs/2026-09-21-hyde-hypothetical-query-design.md)."""
import math

import pytest

from carta.embed.sparse import SparseVec
from carta.search import hyde


def _norm(v):
    return math.sqrt(sum(x * x for x in v))


def test_blend_is_unit_norm_equal_weight_mean():
    out = hyde.blend([3.0, 0.0], [0.0, 5.0])
    assert out == pytest.approx([1 / math.sqrt(2), 1 / math.sqrt(2)])
    assert _norm(out) == pytest.approx(1.0)


def test_blend_normalises_inputs_first():
    """Vector magnitude must not decide the mix — only direction."""
    assert hyde.blend([100.0, 0.0], [0.0, 1.0]) == pytest.approx(hyde.blend([1.0, 0.0], [0.0, 1.0]))


def test_blend_identical_directions_returns_that_direction():
    assert hyde.blend([0.0, 2.0], [0.0, 7.0]) == pytest.approx([0.0, 1.0])


def test_usable():
    assert hyde.usable("a passage")
    assert not hyde.usable(None)
    assert not hyde.usable("")
    assert not hyde.usable("   ")


def test_embed_hypothetical_uses_document_prefix(monkeypatch):
    """A hypothetical is shaped like a document, so it is embedded as one."""
    seen = {}

    def fake(text, **kw):
        seen.update(kw, text=text)
        return [1.0, 0.0]

    monkeypatch.setattr(hyde, "get_embedding", fake)
    hyde.embed_hypothetical("cache entries expire after their TTL", "http://o", "m", timeout=2.0)
    assert seen["prefix"] == "search_document: "
    assert seen["text"] == "cache entries expire after their TTL"
    assert seen["timeout"] == 2.0
    assert seen["model"] == "m" and seen["ollama_url"] == "http://o"


def test_embed_hypothetical_omits_timeout_when_none(monkeypatch):
    """requests treats timeout=None as 'wait forever' — never forward it (#106)."""
    seen = {}
    monkeypatch.setattr(hyde, "get_embedding", lambda text, **kw: seen.update(kw) or [1.0])
    hyde.embed_hypothetical("x", "http://o", "m")
    assert "timeout" not in seen


# --- BM25 lane (#162): query2doc-style "query x n + hypothetical" on the vectors ---

def _as_dict(sv):
    return dict(zip(sv.indices, sv.values))


def test_sparse_blend_weights_query_n_times_and_hypothetical_once():
    q = SparseVec(indices=[1, 2], values=[1.0, 1.0])
    h = SparseVec(indices=[3, 4], values=[1.0, 1.0])
    assert _as_dict(hyde.sparse_blend(q, h, 5)) == {1: 5.0, 2: 5.0, 3: 1.0, 4: 1.0}


def test_sparse_blend_adds_shared_terms():
    q = SparseVec(indices=[1, 2], values=[1.0, 1.0])
    h = SparseVec(indices=[2, 3], values=[1.0, 1.0])
    assert _as_dict(hyde.sparse_blend(q, h, 5)) == {1: 5.0, 2: 6.0, 3: 1.0}


def test_sparse_blend_keeps_query_terms_first():
    q = SparseVec(indices=[9, 7], values=[1.0, 1.0])
    h = SparseVec(indices=[3, 9], values=[1.0, 1.0])
    assert hyde.sparse_blend(q, h, 2).indices == [9, 7, 3]


def test_sparse_settings_off_by_default():
    assert hyde.sparse_settings({}) is None
    assert hyde.sparse_settings({"search": {"hyde": {"sparse": False}}}) is None


def test_sparse_settings_on_uses_configured_repeat_and_default():
    assert hyde.sparse_settings({"search": {"hyde": {"sparse": True}}}) == hyde.DEFAULT_SPARSE_QUERY_REPEAT == 5
    assert hyde.sparse_settings({"search": {"hyde": {"sparse": True, "sparse_query_repeat": 3}}}) == 3


def test_sparse_settings_override_wins_both_ways():
    on = {"search": {"hyde": {"sparse": True}}}
    assert hyde.sparse_settings(on, override=False) is None
    assert hyde.sparse_settings({}, override=True) == 5


def test_sparse_settings_never_drops_the_query():
    assert hyde.sparse_settings({"search": {"hyde": {"sparse": True, "sparse_query_repeat": 0}}}) == 1
