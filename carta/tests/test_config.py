import pytest
import yaml
from pathlib import Path
from carta.config import load_config, ConfigError, DEFAULTS

MINIMAL_CONFIG = {
    "project_name": "test-project",
    "qdrant_url": "http://localhost:6333",
    "modules": {
        "doc_audit": True,
        "doc_embed": True,
        "doc_search": True,
        "session_memory": False,
        "proactive_recall": False,
    },
}

def test_load_valid_config(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.dump(MINIMAL_CONFIG))
    cfg = load_config(cfg_path)
    assert cfg["project_name"] == "test-project"
    assert cfg["modules"]["doc_audit"] is True

def test_missing_project_name_raises(tmp_path):
    bad = {k: v for k, v in MINIMAL_CONFIG.items() if k != "project_name"}
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.dump(bad))
    with pytest.raises(ConfigError, match="project_name"):
        load_config(cfg_path)

def test_missing_qdrant_url_raises(tmp_path):
    bad = {k: v for k, v in MINIMAL_CONFIG.items() if k != "qdrant_url"}
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.dump(bad))
    with pytest.raises(ConfigError, match="qdrant_url"):
        load_config(cfg_path)

def test_missing_file_raises():
    with pytest.raises(ConfigError, match="not found"):
        load_config(Path("/nonexistent/.carta/config.yaml"))

def test_defaults_applied(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.dump(MINIMAL_CONFIG))
    cfg = load_config(cfg_path)
    # stale_threshold_days should default to 30 if not specified
    assert cfg["stale_threshold_days"] == 30

def test_collection_name_helper(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.dump(MINIMAL_CONFIG))
    cfg = load_config(cfg_path)
    from carta.config import collection_name
    assert collection_name(cfg, "doc") == "test-project_doc"
    assert collection_name(cfg, "session") == "test-project_session"
    assert collection_name(cfg, "quirk") == "test-project_quirk"


def test_proactive_recall_defaults(tmp_path):
    """proactive_recall DEFAULTS must contain three-zone threshold keys, not old keys."""
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.dump(MINIMAL_CONFIG))
    cfg = load_config(cfg_path)
    pr = cfg["proactive_recall"]
    assert pr["high_threshold"] == 0.85
    assert pr["low_threshold"] == 0.65      # calibrated, #118
    assert pr["max_results"] == 5
    assert pr["judge_timeout_s"] == 3
    assert pr["ollama_model"] == "qwen3.5:0.8b"
    assert "similarity_threshold" not in pr
    assert "ollama_judge" not in pr


def test_trace_defaults_on(tmp_path):
    """Hook tracing is on by default (it is the calibration data for the gate),
    and a config predating the key inherits that default via the deep-merge
    rather than KeyErroring or silently disabling itself."""
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.dump(MINIMAL_CONFIG))
    assert load_config(cfg_path)["proactive_recall"]["trace"] is True
    from carta.config import DEFAULTS
    assert DEFAULTS["proactive_recall"]["trace"] is True


class TestVisionThresholdDefaults:
    def test_vision_text_min_chars_default(self):
        from carta.config import DEFAULTS
        assert DEFAULTS["embed"]["vision_text_min_chars"] == 150

    def test_vision_text_max_chars_default(self):
        from carta.config import DEFAULTS
        assert DEFAULTS["embed"]["vision_text_max_chars"] == 600

    def test_vision_flattened_min_yield_default(self):
        from carta.config import DEFAULTS
        assert DEFAULTS["embed"]["vision_flattened_min_yield"] == 50

    def test_vision_max_images_per_page_default(self):
        from carta.config import DEFAULTS
        assert DEFAULTS["embed"]["vision_max_images_per_page"] == 4


class TestDeepScanDefaults:
    """embed.deep_scan (vector-CAD detection thresholds + future tiled-render
    config) and embed.vision_render_dpi (Task 5)."""

    def test_vision_render_dpi_default(self):
        from carta.config import DEFAULTS
        assert DEFAULTS["embed"]["vision_render_dpi"] == 150

    def test_deep_scan_defaults_present(self):
        from carta.config import DEFAULTS
        deep = DEFAULTS["embed"]["deep_scan"]
        assert deep["dpi"] == 300
        assert deep["tile_px"] == 1280
        assert deep["tile_overlap"] == 0.15
        assert deep["vector_min_paths"] == 50
        assert deep["vector_text_max_chars"] == 1000

    def test_deep_scan_merges_into_loaded_config(self, tmp_path):
        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text(yaml.dump(MINIMAL_CONFIG))
        cfg = load_config(cfg_path)
        assert cfg["embed"]["deep_scan"]["vector_min_paths"] == 50
        assert cfg["embed"]["vision_render_dpi"] == 150


def test_judge_model_default_is_qwen35():
    assert DEFAULTS["proactive_recall"]["ollama_model"] == "qwen3.5:0.8b"


def test_update_check_defaults_to_true(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.dump(MINIMAL_CONFIG))
    cfg = load_config(cfg_path)
    assert cfg["update_check"] is True


def test_update_check_can_be_disabled(tmp_path):
    config = {**MINIMAL_CONFIG, "update_check": False}
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.dump(config))
    cfg = load_config(cfg_path)
    assert cfg["update_check"] is False


def test_two_pass_visual_defaults():
    from carta.config import DEFAULTS
    e = DEFAULTS["embed"]
    assert e["two_pass_visual"] is True
    assert e["visual_timeout_s"] == 900


def test_status_file_default_enabled():
    from carta.config import DEFAULTS
    assert DEFAULTS["embed"]["status_file"] is True


def test_rerank_backend_defaults():
    from carta.config import DEFAULTS
    rr = DEFAULTS["search"]["rerank"]
    assert rr["backend"] == "cross-encoder"
    assert rr["llm_model"] == "qwen3.5:0.8b"
    assert rr["llm_timeout_s"] == 20


def test_graph_defaults_present():
    from carta.config import DEFAULTS
    graph = DEFAULTS["search"]["graph"]
    assert graph["enabled"] is False   # opt-in (measured neutral on a dense-reranker corpus)
    assert graph["hops"] == 1
    assert graph["seed_count"] == 10
    assert graph["candidate_depth"] == 50


def test_fusion_defaults_present():
    from carta.config import DEFAULTS
    fusion = DEFAULTS["search"]["fusion"]
    # Eval-swept optimum: maximizes proj-a 62q text recall (0.839->0.887) while
    # holding the 14q visual eval flat at 0.857 (see RESULTS.md 2026-06-13).
    assert fusion["visual_max_ratio"] == 0.2


def test_hyde_sparse_defaults_off():
    """BM25 HyDE is opt-in (#162): default search must send the raw query to BM25."""
    from carta.config import DEFAULTS
    assert DEFAULTS["search"]["hyde"] == {"sparse": False, "sparse_query_repeat": 1}


def test_bare_hyde_key_means_defaults(tmp_path):
    """`hyde:` with its keys commented out parses as null; it must not break every command."""
    from carta.config import DEFAULTS
    p = tmp_path / "config.yaml"
    p.write_text("project_name: demo\nqdrant_url: http://localhost:6333\n"
                 "search:\n  hyde:\n    # sparse: true\n")
    cfg = load_config(p)
    assert cfg["search"]["hyde"] == DEFAULTS["search"]["hyde"]
    assert cfg["search"]["hyde"] is not DEFAULTS["search"]["hyde"]


@pytest.mark.parametrize("hyde, field", [
    (True, "search.hyde"),
    ({"sparse": "yes"}, "search.hyde.sparse"),
    ({"sparse_query_repeat": 0}, "sparse_query_repeat"),
    ({"sparse_query_repeat": "lots"}, "sparse_query_repeat"),
    ({"sparse_query_repeat": True}, "sparse_query_repeat"),
])
def test_hyde_settings_are_validated_at_load(tmp_path, hyde, field):
    """A bad value fails at load with the key's name, not mid-query."""
    p = tmp_path / "config.yaml"
    p.write_text(yaml.dump({"project_name": "demo", "qdrant_url": "http://localhost:6333",
                            "search": {"hyde": hyde}}))
    with pytest.raises(ConfigError, match=field):
        load_config(p)


def test_ollama_keep_alive_default_and_env_override(monkeypatch):
    """keep_alive defaults to 10m (Ollama's own default is 5m) and is overridable
    via CARTA_OLLAMA_KEEP_ALIVE (e.g. '-1' = keep resident indefinitely)."""
    from carta.config import ollama_keep_alive
    monkeypatch.delenv("CARTA_OLLAMA_KEEP_ALIVE", raising=False)
    assert ollama_keep_alive() == "10m"
    monkeypatch.setenv("CARTA_OLLAMA_KEEP_ALIVE", "-1")
    assert ollama_keep_alive() == "-1"


def test_search_dedupe_results_default_on():
    assert DEFAULTS["search"]["dedupe_results"] is True


def test_defaults_have_graph_section_and_search_graph_is_untouched():
    """The graph arm has its own top-level section; search.graph keeps its four keys."""
    from carta.config import DEFAULTS
    assert DEFAULTS["graph"]["enabled"] is True
    assert DEFAULTS["graph"]["doc_globs"] == ["**/*.md"]
    assert DEFAULTS["graph"]["impact"]["kinds"] == ["mention", "cochange"]
    assert set(DEFAULTS["search"]["graph"]) == {"enabled", "hops", "seed_count", "candidate_depth"}


def test_load_config_rejects_non_mapping_graph(tmp_path):
    import pytest
    from carta.config import ConfigError, load_config
    cfg = tmp_path / "config.yaml"
    cfg.write_text("project_name: demo\nqdrant_url: http://localhost:6333\ngraph: nope\n")
    with pytest.raises(ConfigError, match="graph"):
        load_config(cfg)


def test_search_passages_per_result_default():
    """#153: each result carries up to 2 extra chunks of its file (3 chunks in all)."""
    assert DEFAULTS["search"]["passages_per_result"] == 3


def test_search_rerank_before_dedupe_default_on():
    assert DEFAULTS["search"]["rerank"]["before_dedupe"] is True


# ---------------------------------------------------------------------------
# #190: retired keys out of DEFAULTS, read-but-undeclared keys in
# ---------------------------------------------------------------------------

def test_retired_keys_absent_from_defaults():
    embed = DEFAULTS["embed"]
    assert "classification" not in embed
    assert "preserve_tables" not in embed["chunking"]
    cpr = DEFAULTS["cross_project_recall"]
    assert set(cpr) == {"enabled", "project_filter"}


def test_read_keys_declared_in_defaults_with_effective_values():
    # The values the readers already fell back to (pipeline.py, scanner.py).
    assert DEFAULTS["embed"]["max_generations"] == 2
    assert DEFAULTS["embed"]["stale_alert_threshold"] == 0.30
    assert DEFAULTS["anchor_docs"] == []


def test_old_config_with_retired_keys_still_loads(tmp_path):
    old = dict(MINIMAL_CONFIG)
    old["embed"] = {"classification": {"text_threshold": 0.7, "visual_threshold": 0.4},
                    "chunking": {"preserve_tables": True}}
    old["cross_project_recall"] = {"enabled": False, "scope": ["quirk"],
                                   "require_ollama_judge": True,
                                   "default_search_scope": "repo",
                                   "global_pool": {"enabled": True, "auto_promote": False}}
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.dump(old))
    cfg = load_config(cfg_path)
    assert cfg["embed"]["chunking"]["max_tokens"] == DEFAULTS["embed"]["chunking"]["max_tokens"]


def test_retired_config_keys_lists_only_those_present():
    from carta.config import retired_config_keys
    assert retired_config_keys({"embed": {"chunking": {"max_tokens": 800}}}) == []
    cfg = {"embed": {"classification": {"text_threshold": 0.7},
                     "chunking": {"preserve_tables": True}},
           "cross_project_recall": {"enabled": False, "global_pool": {"enabled": True},
                                    "default_search_scope": "repo"}}
    assert retired_config_keys(cfg) == [
        "embed.classification",
        "embed.chunking.preserve_tables",
        "cross_project_recall.default_search_scope",
        "cross_project_recall.global_pool",
    ]
    # Non-mapping values never raise.
    assert retired_config_keys({"embed": None, "cross_project_recall": "x"}) == []
