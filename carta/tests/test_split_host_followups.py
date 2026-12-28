"""Per-component Ollama endpoints and the recall hook's negative cache (#192)."""
import json
import time

import pytest

from carta.config import (ConfigError, load_config, rerank_ollama_url, stale_judge_ollama_url)
from carta.hook import down_cache
from carta.hook import hook as hook_mod
from carta.hook.reach import Unreachable

REMOTE_Q = "http://gpu-box.example:6333"


# --- endpoints --------------------------------------------------------------

def test_component_endpoints_fall_back_to_ollama_url(minimal_cfg):
    base = minimal_cfg["embed"]["ollama_url"]
    assert rerank_ollama_url(minimal_cfg) == stale_judge_ollama_url(minimal_cfg) == base
    minimal_cfg["search"]["rerank"] = {"llm_ollama_url": "http://a.example:11434/"}
    minimal_cfg["hooks"] = {"stale_scan": {"ollama_url": "http://b.example:11434"}}
    assert rerank_ollama_url(minimal_cfg) == "http://a.example:11434"
    assert stale_judge_ollama_url(minimal_cfg) == "http://b.example:11434"


def test_non_string_endpoint_is_a_config_error(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("project_name: demo\nqdrant_url: http://localhost:6333\n"
                 "hooks:\n  stale_scan:\n    ollama_url: 5\n")
    with pytest.raises(ConfigError, match="hooks.stale_scan.ollama_url"):
        load_config(p)


def test_stale_judge_uses_its_own_host(minimal_cfg, monkeypatch):
    from carta.hook import stale_scan
    seen = []
    monkeypatch.setattr(stale_scan, "ollama_json",
                        lambda url, *a, **k: seen.append(url) or {"conflict": False})
    minimal_cfg["hooks"] = {"stale_scan": {"ollama_url": "http://b.example:11434"}}
    stale_scan._stale_judge("text", {"source": "a.md", "excerpt": "x"}, minimal_cfg)
    assert seen == ["http://b.example:11434"]


# --- negative cache ---------------------------------------------------------

@pytest.fixture
def cfg(minimal_cfg):
    return {**minimal_cfg, "qdrant_url": REMOTE_Q}


@pytest.fixture
def probes(monkeypatch):
    """Counts probes; ``state['down']`` says whether Qdrant answers."""
    state = {"n": 0, "down": True}

    def fake(endpoints, timeout_s, **kw):
        state["n"] += 1
        return [Unreachable("Qdrant", REMOTE_Q, "timed out")] if state["down"] else []

    monkeypatch.setattr("carta.hook.reach.probe", fake)
    monkeypatch.setattr(hook_mod, "run_search", lambda *a, **k: [])
    return state


def test_second_prompt_skips_the_probe(cfg, probes):
    first = hook_mod.decide("hello", cfg)
    second = hook_mod.decide("hello", cfg)
    assert probes["n"] == 1
    assert first.backends_down and "timed out" in second.backends_down[0]
    assert not second.inject and second.search_error


def test_a_short_timeout_in_one_project_does_not_silence_another(cfg, monkeypatch):
    """The backend is healthy and takes 80 ms to connect."""
    probed = []

    def fake(endpoints, timeout_s, **kw):
        probed.append(timeout_s)
        return [Unreachable("Qdrant", REMOTE_Q, "timed out")] if timeout_s < 0.08 else []

    monkeypatch.setattr("carta.hook.reach.probe", fake)
    monkeypatch.setattr(hook_mod, "run_search", lambda *a, **k: [])
    hasty = {**cfg, "proactive_recall": {**cfg["proactive_recall"], "connect_timeout_s": 0.001}}
    assert hook_mod.decide("hello", hasty).backends_down
    assert hook_mod.decide("hello", hasty).backends_down and probed == [0.001]   # its own entry
    assert not hook_mod.decide("hello", cfg).backends_down                       # default 1 s
    assert not down_cache.cache_path().exists()                                  # it answered


def test_a_longer_probe_covers_a_shorter_one():
    down_cache.record("qdrant", REMOTE_Q, "down", 1.0)
    assert down_cache.recent("qdrant", REMOTE_Q, 60, 0.05)
    assert down_cache.recent("qdrant", REMOTE_Q, 60, 1.0)
    assert down_cache.recent("qdrant", REMOTE_Q, 60, 3.0) is None


def test_entry_expires_and_a_success_clears_it(cfg, probes):
    hook_mod.decide("hello", cfg)
    old = json.loads(down_cache.cache_path().read_text())
    old["origins"][REMOTE_Q]["at"] -= 61
    down_cache.cache_path().write_text(json.dumps(old))
    probes["down"] = False
    assert not hook_mod.decide("hello", cfg).backends_down
    assert probes["n"] == 2
    assert not down_cache.cache_path().exists()


def test_explain_probes_live(cfg, probes):
    hook_mod.decide("hello", cfg)
    probes["down"] = False
    assert not hook_mod.decide("hello", cfg, use_down_cache=False).backends_down
    assert probes["n"] == 2


def test_zero_turns_it_off_and_repo_config_cannot_make_it_long(cfg, probes):
    cfg["proactive_recall"] = {**cfg["proactive_recall"], "down_cache_s": 0}
    hook_mod.decide("hello", cfg)
    hook_mod.decide("hello", cfg)
    assert probes["n"] == 2 and not down_cache.cache_path().exists()
    assert down_cache.ttl_s({"proactive_recall": {"down_cache_s": 1e9}}) == down_cache.MAX_TTL_S
    assert down_cache.ttl_s({"proactive_recall": {"down_cache_s": "x"}}) == 60


def test_keyed_by_origin():
    down_cache.record("qdrant", "http://gpu-box.example", "down", 1)
    assert down_cache.recent("qdrant", REMOTE_Q + "/", 60, 1)           # same port by default
    assert down_cache.recent("ollama", "http://gpu-box.example", 60, 1) is None
    assert down_cache.recent("qdrant", "http://other.example:6333", 60, 1) is None


@pytest.mark.parametrize("content", ["", "[]", '{"origins": 3}', '{"origins": {"x": {"at": "y"}}}'])
def test_corrupt_cache_means_nothing_known(cfg, probes, content):
    down_cache.cache_path().parent.mkdir(parents=True, exist_ok=True)
    down_cache.cache_path().write_text(content)
    probes["down"] = False
    assert not hook_mod.decide("hello", cfg).backends_down


def test_future_timestamp_is_ignored():
    down_cache.record("qdrant", REMOTE_Q, "down", 1, now=time.time() + 1000)
    assert down_cache.recent("qdrant", REMOTE_Q, 60, 1) is None


def test_any_answer_from_the_origin_clears_it(monkeypatch):
    import requests
    from carta import backend
    down_cache.record("ollama", "http://gpu-box.example:11434", "down", 1)
    monkeypatch.setattr(requests, "get", lambda *a, **k: object())
    backend.ollama("get", "http://gpu-box.example:11434", "/api/tags")
    assert down_cache.recent("ollama", "http://gpu-box.example:11434", 60, 1) is None


def test_probe_uses_qdrants_default_port(monkeypatch):
    from carta.hook import reach
    seen = []
    monkeypatch.setattr(reach, "_connect", lambda h, p, t, out: seen.append(p) or out.update(ok=True))
    reach.probe({"Qdrant": "http://gpu-box.example"}, 1, default_ports={"Qdrant": 6333})
    assert seen == [6333]
