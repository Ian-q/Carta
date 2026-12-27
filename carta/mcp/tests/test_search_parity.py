"""MCP carta_search is the CLI's run_search, not a separate dense-only path (#179).

Every test here runs against fakes: no Qdrant, no Ollama, no network.
"""
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from carta.mcp.tests.fakes import HybridLaneFakeQdrant


def _server():
    # Same isolation as test_server.py: other test modules replace `mcp` with a
    # MagicMock, which would turn the decorated tools into mocks.
    for mod in [k for k in sys.modules if k.startswith("carta.mcp") and "tests" not in k] + \
               [m for m in ("mcp", "mcp.server", "mcp.server.fastmcp") if m in sys.modules]:
        del sys.modules[mod]
    from carta.mcp import server
    return server


def _pt(pid: int, path: str, chunk: int = 0):
    p = MagicMock()
    p.id = pid
    p.score = 0.5
    p.payload = {"file_path": path, "text": f"{path} chunk {chunk}",
                 "section_heading": f"S{chunk}"}
    return p


A0, A1 = _pt(1, "docs/alpha.md", 0), _pt(2, "docs/alpha.md", 1)
B0, C0, D0 = _pt(3, "docs/beta.md"), _pt(4, "docs/gamma.md"), _pt(5, "docs/delta.md")

# Dense ranks alpha first and twice; BM25 ranks delta (which dense never returns)
# first. The hybrid fusion and a dense-only search give different orders.
LANES = {"p_doc": {"dense": [A0, B0, A1, C0], "bm25": [D0, C0, B0]}}


def _cfg(top_n=5):
    return {
        "project_name": "p",
        "qdrant_url": "http://qdrant.invalid:6333",
        "embed": {"ollama_url": "http://ollama.invalid:11434",
                  "ollama_model": "nomic-embed-text:latest", "colpali_enabled": False},
        "search": {"top_n": top_n, "dedupe_results": True, "passages_per_result": 1,
                   "hybrid": {"enabled": True, "bm25_model": "Qdrant/bm25",
                              "prefetch_limit": 40, "rrf_k": 2},
                   "rerank": {"enabled": False}, "graph": {"enabled": False},
                   "fusion": {"visual_max_ratio": 1.0}},
        "cross_project_recall": {"enabled": False},
    }


@pytest.fixture
def backend(tmp_path, monkeypatch):
    """Wire the fake into the pipeline (and, defensively, into the server module,
    so an implementation with its own Qdrant/Ollama calls still cannot reach out)."""
    from carta.search import hybrid, search
    (tmp_path / ".carta").mkdir()
    cfg_path = tmp_path / ".carta" / "config.yaml"
    cfg_path.write_text("project_name: p\n")
    fake = HybridLaneFakeQdrant(LANES)
    embed = lambda *a, **k: [1.0, 0.0]
    monkeypatch.setattr("carta.search.search.make_client", lambda **kw: fake)
    monkeypatch.setattr("carta.search.hybrid.get_embedding", embed)
    monkeypatch.setattr("carta.search.search.find_config", lambda *a, **k: cfg_path)
    monkeypatch.setattr("carta.search.hybrid.embed_sparse_query",
                        lambda q, model_name=None: SimpleNamespace(indices=[1], values=[1.0]))
    server = _server()
    monkeypatch.setattr(server, "QdrantClient", lambda **kw: fake, raising=False)
    monkeypatch.setattr(server, "get_embedding", embed, raising=False)
    monkeypatch.setattr(server, "_repo_root_from_cfg", lambda: tmp_path)
    return SimpleNamespace(server=server, search=search, hybrid=hybrid, fake=fake, root=tmp_path)


@pytest.mark.parametrize("top_k", [2, 4, 5])
def test_mcp_search_ranks_exactly_like_run_search(backend, monkeypatch, top_k):
    monkeypatch.setattr(backend.server, "_load_cfg", lambda: _cfg())
    expected = backend.search.run_search("why", _cfg(top_n=top_k))
    got = backend.server.carta_search("why", top_k=top_k)

    assert isinstance(got, list), got
    assert [r["source"] for r in got] == [r["source"] for r in expected]
    assert [r["section_heading"] for r in got] == [r["section_heading"] for r in expected]
    assert len(got) == min(top_k, 4)


def test_mcp_search_uses_the_bm25_lane(backend, monkeypatch):
    """delta.md is found only by BM25; a dense-only search can never return it."""
    monkeypatch.setattr(backend.server, "_load_cfg", lambda: _cfg())
    got = backend.server.carta_search("why", top_k=5)
    assert "docs/delta.md" in [r["source"] for r in got]
    assert len({r["source"] for r in got}) == len(got), "one result per file, like the CLI"


def test_mcp_search_writes_nothing_to_stdout(backend, monkeypatch, capsys):
    monkeypatch.setattr(backend.server, "_load_cfg", lambda: _cfg())
    backend.server.carta_search("why", top_k=3)
    assert capsys.readouterr().out == ""


# ---------------------------------------------------------------------------
# Wiring: what carta_search hands run_search, and how it maps failures
# ---------------------------------------------------------------------------

@pytest.fixture
def spy(tmp_path, monkeypatch):
    server = _server()
    calls = []

    def fake_run_search(query, cfg, **kw):
        calls.append(SimpleNamespace(query=query, cfg=cfg, kw=kw))
        return [{"score": 0.0312, "source": "docs/alpha.md", "excerpt": "x" * 400,
                 "page": 3, "section_heading": "Intro", "type": "text"}]

    monkeypatch.setattr(server, "_load_cfg", lambda: _cfg())
    monkeypatch.setattr(server, "_repo_root_from_cfg", lambda: tmp_path)
    monkeypatch.setattr(server, "run_search", fake_run_search)
    return SimpleNamespace(server=server, calls=calls, root=tmp_path)


def test_forwards_top_k_scope_hypothetical_and_visual_floor(spy):
    spy.server.carta_search("q", top_k=7, scope="shared", hypothetical="A plausible answer.")
    (call,) = spy.calls
    assert call.cfg["search"]["top_n"] == 7
    assert call.kw["scope"] == "shared"
    assert call.kw["hypothetical"] == "A plausible answer."
    assert call.kw["visual_floor"] == 1


def test_does_not_mutate_the_loaded_config(spy, monkeypatch):
    cfg = _cfg()
    monkeypatch.setattr(spy.server, "_load_cfg", lambda: cfg)
    spy.server.carta_search("q", top_k=9)
    assert cfg["search"]["top_n"] == 5


def test_keeps_the_result_shape(spy):
    (item,) = spy.server.carta_search("q")
    assert item == {"score": 0.0312, "source": "docs/alpha.md", "page": 3,
                    "section_heading": "Intro", "excerpt": "x" * 300,
                    "text_source": "text_layer"}


def test_invalid_scope_is_invalid_request(spy):
    out = spy.server.carta_search("q", scope="everywhere")
    assert out["error"] == "invalid_request"
    assert spy.calls == []


@pytest.mark.parametrize("exc,code", [
    ("embed", "embedding_unavailable"),
    (RuntimeError("Cannot reach Qdrant"), "service_unavailable"),
    (KeyError("qdrant_url"), "service_unavailable"),
])
def test_failures_come_back_as_error_dicts(spy, monkeypatch, exc, code):
    if exc == "embed":
        from carta.search.hybrid import QueryEmbeddingError
        exc = QueryEmbeddingError("Could not embed the query — is Ollama running?")

    def boom(*a, **k):
        raise exc

    monkeypatch.setattr(spy.server, "run_search", boom)
    out = spy.server.carta_search("q")
    assert out["error"] == code
    assert out["detail"]


def test_visual_hit_carries_its_page_image(spy, monkeypatch):
    png = spy.root / ".carta" / "visual_cache" / "sheet" / "page_0005.png"
    png.parent.mkdir(parents=True)
    png.write_bytes(b"\x89PNG\r\n\x1a\nDATA")

    monkeypatch.setattr(spy.server, "run_search", lambda q, cfg, **kw: [
        {"score": 0.03, "source": "docs/sheet.pdf (page 5)", "excerpt": "[Visual result]",
         "type": "visual", "page": 5, "section_heading": "", "text_source": "visual",
         "png_path": ".carta/visual_cache/sheet/page_0005.png"}])
    (item,) = spy.server.carta_search("q")
    assert item["type"] == "visual"
    assert item["image_b64"] == "iVBORw0KGgpEQVRB"
    assert "png_path" not in item


# ---------------------------------------------------------------------------
# run_search additions the MCP path relies on
# ---------------------------------------------------------------------------

def test_run_search_honours_scope(backend, monkeypatch):
    seen = []
    import carta.search.scoped as scoped
    real = scoped.get_search_collections
    monkeypatch.setattr(scoped, "get_search_collections",
                        lambda cfg, scope="repo": seen.append(scope) or real(cfg, scope))
    backend.search.run_search("why", _cfg(), scope="shared")
    assert seen == ["shared"]


def test_run_search_passes_visual_floor_to_the_cap(backend, monkeypatch):
    seen = {}
    real = backend.search._apply_visual_cap

    def spy_cap(ordered, limit, visual_max_ratio=1.0, visual_floor=0, diverted=None):
        seen["floor"] = visual_floor
        return real(ordered, limit, visual_max_ratio, visual_floor, diverted)

    monkeypatch.setattr(backend.search, "_apply_visual_cap", spy_cap)
    backend.search.run_search("why", _cfg(), visual_floor=1)
    assert seen["floor"] == 1
    backend.search.run_search("why", _cfg())
    assert seen["floor"] == 0


def test_run_search_embed_failure_is_a_typed_runtime_error(backend, monkeypatch):
    from carta.search.hybrid import QueryEmbeddingError

    def down(*a, **k):
        raise ConnectionError("ollama down")

    monkeypatch.setattr(backend.hybrid, "get_embedding", down)
    with pytest.raises(QueryEmbeddingError) as ei:
        backend.search.run_search("why", _cfg())
    assert isinstance(ei.value, RuntimeError)   # the CLI's `except RuntimeError` still applies
