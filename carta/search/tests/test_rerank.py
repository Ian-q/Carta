import pytest

from carta.search.rerank import rerank_hits


def test_rerank_reorders_by_cross_encoder_score(monkeypatch):
    import carta.search.rerank as r
    # Fake cross-encoder: score = +1 if "baud" in the chunk text, else 0.
    monkeypatch.setattr(r, "_scores",
                        lambda query, texts, model_name, *_: [1.0 if "baud" in t else 0.0 for t in texts])

    hits = [
        {"text": "unrelated content", "score": 0.99, "file_path": "a.md"},
        {"text": "the bridge runs at 921600 baud", "score": 0.10, "file_path": "b.md"},
    ]
    out = rerank_hits("serial bridge baud", hits, model_name="x", top_n=2)
    assert out[0]["file_path"] == "b.md"            # promoted despite lower original score
    assert out[0]["rerank_score"] == 1.0


def test_rerank_truncates_to_top_n(monkeypatch):
    import carta.search.rerank as r
    monkeypatch.setattr(r, "_scores", lambda q, texts, m, *_: list(range(len(texts))))
    hits = [{"text": str(i), "file_path": f"{i}.md"} for i in range(5)]
    out = rerank_hits("q", hits, model_name="x", top_n=2)
    assert len(out) == 2


from unittest.mock import patch
from carta.search.rerank import rerank_dispatch


def _dispatch_hits():
    return [{"source": "a.md", "excerpt": "x", "type": "text"} for _ in range(3)]


def test_dispatch_routes_to_cross_encoder_by_default():
    rr = {"backend": "cross-encoder", "model": "BAAI/bge-reranker-base"}
    with patch("carta.search.rerank.rerank_hits", return_value=["CE"]) as ce, \
         patch("carta.search.llm_rerank.llm_rerank_hits", return_value=["LLM"]) as llm:
        out = rerank_dispatch("q", _dispatch_hits(), rr_cfg=rr, ollama_url="u", top_n=2)
    assert out == ["CE"]
    ce.assert_called_once()
    llm.assert_not_called()


def test_dispatch_routes_to_llm_when_backend_llm():
    rr = {"backend": "llm", "llm_model": "qwen3.5:0.8b", "llm_timeout_s": 9}
    with patch("carta.search.rerank.rerank_hits", return_value=["CE"]) as ce, \
         patch("carta.search.llm_rerank.llm_rerank_hits", return_value=["LLM"]) as llm:
        out = rerank_dispatch("q", _dispatch_hits(), rr_cfg=rr, ollama_url="u", top_n=2)
    assert out == ["LLM"]
    llm.assert_called_once()
    ce.assert_not_called()
    assert llm.call_args.kwargs["model"] == "qwen3.5:0.8b"
    assert llm.call_args.kwargs["timeout_s"] == 9


# ---------------------------------------------------------------------------
# Durable model cache + public scorer (the hook judge shares this model)
# ---------------------------------------------------------------------------

def test_cross_encoder_cache_dir_is_durable_not_tmp(monkeypatch, tmp_path):
    """fastembed defaults its cache to $TMPDIR/fastembed_cache, which the OS reaps — the
    hook would then re-download an ~80MB model on a prompt-blocking path."""
    import carta.search.rerank as r
    seen = {}

    class FakeEncoder:
        def __init__(self, model_name=None, cache_dir=None, **kw):
            seen["model_name"] = model_name
            seen["cache_dir"] = cache_dir

        def rerank(self, query, texts):
            return [0.0 for _ in texts]

    monkeypatch.setattr(r, "_TextCrossEncoder", FakeEncoder, raising=False)
    monkeypatch.setattr(r, "model_cache_dir", lambda: tmp_path / "models/fastembed")
    r._model.cache_clear()
    r.score_pairs("q", ["a"], "some/model")
    assert seen["cache_dir"] == str(tmp_path / "models/fastembed")
    assert "fastembed_cache" not in seen["cache_dir"]


def test_model_cache_dir_is_under_carta_home():
    from carta.search.rerank import model_cache_dir
    p = model_cache_dir()
    assert p.parts[-3:] == (".carta", "models", "fastembed")


def test_score_pairs_returns_one_score_per_text(monkeypatch):
    import carta.search.rerank as r
    monkeypatch.setattr(r, "_scores", lambda q, texts, m, *_: [float(len(t)) for t in texts])
    assert r.score_pairs("q", ["ab", "abcd"], "m") == [2.0, 4.0]


# ---------------------------------------------------------------------------
# Custom cross-encoders fastembed does not ship (#158: the ettin rerankers)
# ---------------------------------------------------------------------------


class _FakeSource:
    def __init__(self, hf=None, url=None):
        self.hf, self.url = hf, url


def _fake_fastembed(monkeypatch, tmp_path, *, builtin=("Xenova/ms-marco-MiniLM-L-6-v2",
                                                       "BAAI/bge-reranker-base"),
                    can_register=True):
    """Stand-in for fastembed's TextCrossEncoder: no network, no model download."""
    import carta.search.rerank as r
    registered: list[dict] = []
    loaded: list[str] = []

    class FakeEncoder:
        def __init__(self, model_name=None, cache_dir=None, **kw):
            names = {m.lower() for m in builtin} | {d["model"].lower() for d in registered}
            if model_name.lower() not in names:
                raise ValueError(f"Model {model_name} is not supported in TextCrossEncoder.")
            loaded.append(model_name)

        @classmethod
        def list_supported_models(cls):
            return [{"model": m} for m in builtin] + [{"model": d["model"]} for d in registered]

        def rerank(self, query, texts):
            return [0.5 for _ in texts]

    if can_register:
        def add_custom_model(cls, model, sources, model_file="onnx/model.onnx",
                             description="", license="", size_in_gb=0.0,
                             additional_files=None):
            registered.append({"model": model, "hf": sources.hf, "model_file": model_file,
                               "license": license, "size_in_gb": size_in_gb})
        FakeEncoder.add_custom_model = classmethod(add_custom_model)

    monkeypatch.setattr(r, "_TextCrossEncoder", FakeEncoder, raising=False)
    monkeypatch.setattr(r, "_ModelSource", _FakeSource, raising=False)
    monkeypatch.setattr(r, "model_cache_dir", lambda: tmp_path / "models/fastembed")
    r._model.cache_clear()
    return registered, loaded


@pytest.fixture
def _clear_model_cache():
    import carta.search.rerank as r
    r._model.cache_clear()
    yield
    r._model.cache_clear()


def test_ettin_name_is_registered_before_loading(monkeypatch, tmp_path, _clear_model_cache):
    import carta.search.rerank as r
    registered, loaded = _fake_fastembed(monkeypatch, tmp_path)
    assert r.score_pairs("q", ["a"], "cross-encoder/ettin-reranker-17m-v1") == [0.5]
    assert [d["model"] for d in registered] == ["cross-encoder/ettin-reranker-17m-v1"]
    assert registered[0]["hf"] == "cross-encoder/ettin-reranker-17m-v1"
    assert registered[0]["model_file"] == "onnx/model.onnx"
    assert registered[0]["license"] == "apache-2.0"
    assert loaded == ["cross-encoder/ettin-reranker-17m-v1"]


@pytest.mark.parametrize("name", ["cross-encoder/ettin-reranker-32m-v1",
                                  "cross-encoder/ettin-reranker-68m-v1"])
def test_ettin_rerank_models_register_through_dispatch(monkeypatch, tmp_path, name,
                                                       _clear_model_cache):
    import carta.search.rerank as r
    registered, _ = _fake_fastembed(monkeypatch, tmp_path)
    hits = [{"text": "x", "file_path": "a.md"}, {"text": "y", "file_path": "b.md"}]
    out = r.rerank_dispatch("q", hits, rr_cfg={"backend": "cross-encoder", "model": name},
                            ollama_url="u", top_n=1)
    assert len(out) == 1 and "rerank_score" in out[0]
    assert [d["model"] for d in registered] == [name]


@pytest.mark.parametrize("name", ["Xenova/ms-marco-MiniLM-L-6-v2", "BAAI/bge-reranker-base"])
def test_builtin_defaults_are_never_registered(monkeypatch, tmp_path, name, _clear_model_cache):
    """The defaults load exactly as before #158 — even if a model_file is configured."""
    import carta.search.rerank as r
    registered, loaded = _fake_fastembed(monkeypatch, tmp_path)
    r.score_pairs("q", ["a"], name)
    r._model.cache_clear()
    r.score_pairs("q", ["a"], name, model_file="elsewhere/model.onnx")
    assert registered == []
    assert loaded == [name, name]


def test_defaults_are_unchanged():
    from carta.config import DEFAULTS
    from carta.search.rerank import DEFAULT_RERANK_MODEL
    assert DEFAULT_RERANK_MODEL == "BAAI/bge-reranker-base"
    assert DEFAULTS["search"]["rerank"]["model"] == "BAAI/bge-reranker-base"
    assert DEFAULTS["proactive_recall"]["judge_model"] == "Xenova/ms-marco-MiniLM-L-6-v2"
    assert "model_file" not in DEFAULTS["search"]["rerank"]
    assert "judge_model_file" not in DEFAULTS["proactive_recall"]


def test_default_dispatch_passes_no_model_file(monkeypatch):
    import carta.search.rerank as r
    seen = {}
    monkeypatch.setattr(r, "_scores", lambda q, texts, m, mf=None: seen.update(m=m, mf=mf)
                        or [0.0] * len(texts))
    r.rerank_dispatch("q", [{"text": "x"}], rr_cfg={}, ollama_url="u", top_n=1)
    assert seen == {"m": "BAAI/bge-reranker-base", "mf": None}


def test_model_file_override_reaches_registration(monkeypatch, tmp_path, _clear_model_cache):
    import carta.search.rerank as r
    registered, _ = _fake_fastembed(monkeypatch, tmp_path)
    r.rerank_dispatch("q", [{"text": "x"}],
                      rr_cfg={"model": "cross-encoder/ettin-reranker-32m-v1",
                              "model_file": "onnx/model_quint8_avx2.onnx"},
                      ollama_url="u", top_n=1)
    assert registered[0]["model_file"] == "onnx/model_quint8_avx2.onnx"


def test_unlisted_repo_registers_only_with_a_model_file(monkeypatch, tmp_path,
                                                        _clear_model_cache):
    import carta.search.rerank as r
    registered, _ = _fake_fastembed(monkeypatch, tmp_path)
    # No model_file: left to fastembed, which raises its own "not supported" as before.
    with pytest.raises(ValueError, match="not supported"):
        r.score_pairs("q", ["a"], "example-org/tiny-reranker")
    assert registered == []
    r._model.cache_clear()
    assert r.score_pairs("q", ["a"], "example-org/tiny-reranker",
                         model_file="model.onnx") == [0.5]
    assert registered[0]["hf"] == "example-org/tiny-reranker"
    assert registered[0]["model_file"] == "model.onnx"


def test_registration_is_once_per_process(monkeypatch, tmp_path, _clear_model_cache):
    """A second load (e.g. after the lru cache evicts) must not re-register — fastembed
    raises on a duplicate name."""
    import carta.search.rerank as r
    registered, _ = _fake_fastembed(monkeypatch, tmp_path)
    r.score_pairs("q", ["a"], "cross-encoder/ettin-reranker-17m-v1")
    r._model.cache_clear()
    r.score_pairs("q", ["a"], "Cross-Encoder/Ettin-Reranker-17M-v1")
    assert len(registered) == 1


def test_old_fastembed_without_add_custom_model_raises_clearly(monkeypatch, tmp_path,
                                                               _clear_model_cache):
    """fastembed < 0.7 cannot register; the error names the fix, and callers fail open."""
    import carta.search.rerank as r
    _fake_fastembed(monkeypatch, tmp_path, can_register=False)
    with pytest.raises(RuntimeError, match="fastembed >= 0.7"):
        r.score_pairs("q", ["a"], "cross-encoder/ettin-reranker-17m-v1")


def test_known_custom_table_describes_each_ettin_model():
    from carta.search.rerank import KNOWN_CUSTOM_CROSS_ENCODERS, known_custom_model
    assert set(KNOWN_CUSTOM_CROSS_ENCODERS) == {
        f"cross-encoder/ettin-reranker-{s}-v1" for s in ("17m", "32m", "68m")}
    for name, spec in KNOWN_CUSTOM_CROSS_ENCODERS.items():
        assert spec.hf_repo == name and spec.model_file.endswith(".onnx")
        assert spec.license == "apache-2.0" and spec.size_in_gb > 0
    assert known_custom_model("CROSS-ENCODER/ETTIN-RERANKER-68M-V1") is not None
    assert known_custom_model("BAAI/bge-reranker-base") is None
