from pathlib import Path
from typing import Optional
import os
import yaml


def ollama_keep_alive() -> str:
    """How long Ollama keeps a model resident after a request (its ``keep_alive``).

    Default ``"10m"`` (Ollama's own default is 5m), overridable via
    ``CARTA_OLLAMA_KEEP_ALIVE``. ``"-1"`` keeps models loaded indefinitely; ``"0"``
    unloads immediately. Applied to every carta Ollama request (embed, rerank, hook
    judge) so a model doesn't reload across idle gaps — notably the prompt-submit
    hook, whose calls can be minutes apart.
    """
    return os.environ.get("CARTA_OLLAMA_KEEP_ALIVE", "10m")

REQUIRED_FIELDS = ["project_name", "qdrant_url"]

# Curated note types — routed to {project}_notes and labeled in search output.
# Keep in sync with PROTECTED_DOC_TYPES in carta/embed/lifecycle.py (orphan-cleanup guard).
NOTE_DOC_TYPES = ("quirk", "bug-note", "helpful-note")

DEFAULTS = {
    "docs_root": "docs/",
    "stale_threshold_days": 30,
    "needs_input_at_audit_count": 3,
    "anchor_doc": "CLAUDE.md",
    "excluded_paths": [
        "node_modules/", ".venv/", "*.tmp",
        ".planning/", ".worktrees/", ".claude/worktrees/", ".carta/", ".pio/",
        "build/", "temp/",
    ],
    "contradiction_types": [
        "version numbers",
        "API endpoints",
        "configuration values",
        "environment variable names",
    ],
    "memory": {
        "quirks_dir": "docs/quirks",     # note_type: quirk
        "notes_dir": "docs/notes",       # note_type: bug-note, helpful-note
    },
    "search": {
        "top_n": 5,
        "dedupe_results": True,
        "hybrid": {
            "enabled": True,
            "bm25_model": "Qdrant/bm25",
            "prefetch_limit": 40,
            # Qdrant's server-side RRF used k=2; kept as the default so client-side
            # fusion is behaviour-identical. Flath's course and most literature use
            # 60. Changing it shifts ordering — do it against an eval, not by feel.
            "rrf_k": 2,
            # Opt-in BM25 knobs (#159), deliberately not defaults so a generated
            # config stays unchanged; either one needs a sparse re-index (re-embed):
            #   bm25_avg_len: <float>  corpus mean chunk length in BM25 tokens
            #     (fastembed assumes 256; `python -m carta.embed.sparse avg-len`)
            #   bm25_whole_identifiers: true  also index part numbers, hex, paths
            #     as whole tokens (carta/embed/sparse.py)
            # How the dense and BM25 lanes are combined inside one collection (#160):
            # rrf (default, unchanged) | weighted_rrf | dbsf | convex. Every
            # alternative normalises per lane before combining, so raw score scales
            # are never compared. Tune weights/alpha with k-fold CV on an eval set,
            # not by feel. See fusion_settings() below.
            "fusion": "rrf",
            "fusion_weights": {"dense": 1.0, "sparse": 1.0},   # weighted_rrf
            "fusion_alpha": 0.5,   # convex: weight on the dense lane (1-alpha on BM25)
        },
        "rerank": {
            "enabled": False,
            "backend": "cross-encoder",   # cross-encoder | llm
            "model": "BAAI/bge-reranker-base",   # used when backend=cross-encoder
            # A model fastembed does not ship is registered on load (#158), e.g.
            # cross-encoder/ettin-reranker-32m-v1 or -68m-v1 (fastembed >= 0.7). Optional
            # `model_file` overrides the ONNX path inside its HF repo (default
            # onnx/model.onnx); with it, any HF cross-encoder repo can be named here.
            "llm_model": "qwen3.5:0.8b",  # used when backend=llm (local Ollama)
            "llm_timeout_s": 20,
            "candidate_pool": 30,
        },
        "graph": {
            # Opt-in: undirected 1-hop related: expansion that promotes graph-adjacent
            # deep docs into the rerank pool. Measured neutral on a dense-reranker corpus
            # (a strong reranker already floats in-pool docs); may help sparser-ranking
            # corpora with rich related: graphs. Enable per-project.
            "enabled": False,
            "hops": 1,              # related: traversal depth
            "seed_count": 10,       # how many top fused hits seed the walk
            "candidate_depth": 50,  # deep-fetch size when graph expansion is enabled
        },
        "hyde": {
            # Opt-in (#162): also add the caller's hypothetical to the BM25 query,
            # query2doc-style — the query weighted `sparse_query_repeat` times plus the
            # hypothetical once. Off = BM25 sees the raw query (the measured default).
            # Turn on per project only against an eval.
            "sparse": False,
            "sparse_query_repeat": 5,
        },
        "fusion": {
            # Ceiling on the visual (_visual/ColPali) collection's share of the fused
            # candidate pool, as a fraction of pool size (cap = round(ratio * pool)).
            # RRF interleaves text and visual ~1:1 by rank, which halves text depth on
            # every query once a _visual collection exists; this bounds visual so text
            # questions keep their depth. 1.0 disables the cap (legacy behaviour). No
            # effect on pure-text corpora. Eval-swept optimum (proj-a 62q hybrid
            # 0.839->0.887, visual 14q held at 0.857, reranked neutral at 0.935) —
            # see RESULTS.md 2026-06-13.
            "visual_max_ratio": 0.2,
        },
    },
    "embed": {
        "reference_docs_path": "docs/reference/",
        "audio_path": "docs/audio/",
        # Query-time Ollama: query embeds, HyDE, LLM rerank, the recall hook's judge
        # and query extractor, the stale-scan judge. Keep it close (usually local).
        "ollama_url": "http://localhost:11434",
        # Optional `ingest_ollama_url` (deliberately not a default, so it never lands
        # in a generated config): Ollama for INGEST — document embeds, OCR, vision.
        # Unset means ollama_url, i.e. single-host. See docs/split-host.md (#116).
        "ollama_model": "nomic-embed-text:latest",
        "ollama_vision_model": "qwen3-vl:8b",  # requires Ollama >=0.12.7
        "ocr_model": "glm-ocr:latest",  # NEW: for text/table extraction
        "classification": {  # NEW: content classification thresholds
            "text_threshold": 0.70,
            "visual_threshold": 0.40,
        },
        "vision_routing": "auto",  # NEW: auto | ocr | vision | both
        "vision_text_min_chars": 150,      # below → FLATTENED
        "vision_text_max_chars": 600,      # above → captions are cross-refs, skip
        "vision_flattened_min_yield": 50,  # GLM-OCR chars below this → LLaVA fallback
        "vision_max_images_per_page": 4,   # cap LLaVA calls per page (largest first)
        "vision_image_min_area_fraction": 0.05,  # images smaller than 5% of page area are decorative
        "vision_workers": 4,               # parallel vision/OCR HTTP calls per PDF (1 = serial)
        "embedding_workers": 8,            # parallel text-embedding HTTP calls (1 = serial)
        "file_timeout_s": 600,  # seconds allowed per file; raise for large/dense PDFs
        "status_file": True,  # write .carta/embed-status.json for the status-line widget
        "chunking": {
            "max_tokens": 800,
            "overlap_fraction": 0.15,
            "preserve_tables": True,  # NEW: keep markdown tables whole
            # Prepend "{doc_title} > {section_heading}" to each chunk's EMBEDDING
            # input (not the stored excerpt) so vectors carry doc identity. Re-embed
            # required to take effect. Set false to opt out. (issue #19)
            "contextual_header": True,
            # Title-only header by default: the per-section heading added dilution
            # that cancelled the gain on the proj-a eval (recall@5 0.887 flat with
            # section vs 0.903 title-only). Set true to also include the section. (#19)
            "contextual_header_section": False,
        },
        # ColPali/ColQwen2 multimodal embedding (Issue #1)
        # Uses native transformers API (no colpali-engine) — requires transformers>=4.49
        # Checkpoints must use the HF-native variants (no PEFT adapters):
        #   ColQwen2:  vidore/colqwen2-v1.0-hf  (default, ~5GB, lower VRAM)
        #   ColPali:   vidore/colpali-v1.3-hf   (~7GB)
        # Tri-state: None = auto (search the _visual collection when it exists and
        # is non-empty, so two-pass output is visible by default); True = force on;
        # False = hard opt-out. Auto never loads ColPali unless there's something to search.
        "colpali_enabled": None,
        "colpali_model": "vidore/colqwen2-v1.0-hf",  # or vidore/colpali-v1.3-hf
        "colpali_device": "auto",  # "auto" (MPS>CUDA>CPU), "cpu", "cuda", "mps"; CARTA_COLPALI_DEVICE env overrides
        "colpali_batch_size": 1,  # pages per batch (1 for CPU)
        "colpali_sidecar_path": ".carta/visual_cache/",  # where to store page PNGs
        "colpali_scoped_paths": [],  # restrict ColPali to these repo-relative globs/dirs; [] = all PDFs
        "visual_triage_paths": [],  # repo-relative prefixes prioritized in visual drain; [] = no triage
        "vision_call_timeout_s": 300,  # seconds per Ollama vision/OCR call (was hardcoded 120)
        "vision_render_dpi": 150,  # full-page pixmap render DPI (structured/text-with-images-fallback/flattened+vector-drawing routes)
        # Ollama context window (options.num_ctx) for every OCR/vision call (#148).
        # Ollama's server default (often 4096) is smaller than one full-page image
        # at vision_render_dpi 150: qwen3-vl:8b requests measured ~6,100-8,400
        # tokens and failed with HTTP 400. 16384 holds one page plus a long answer.
        # Raise it with vision_render_dpi; 0 = send nothing (server default).
        "vision_num_ctx": 16384,
        "deep_scan": {  # NEW: vector-CAD detection thresholds (+ future tiled-render config)
            "dpi": 300,
            "tile_px": 1280,
            "tile_overlap": 0.15,
            "vector_min_paths": 50,       # >= this many page.get_drawings() paths -> candidate vector-CAD page
            "vector_text_max_chars": 1000,  # below this text_length -> vector-CAD wins over FLATTENED/PURE_TEXT
        },
        "two_pass_visual": True,    # pass-1 marks image-heavy pages; pass-2 (--visual) drains them
        "visual_timeout_s": 3600,   # generous per-file timeout for the slow visual pass (0 = unbounded)
        "enrichment": {"repo_visible": False, "suffix": ".extraction.md"},
    },
    "proactive_recall": {
        "high_threshold": 0.85,
        # Dense-cosine floor for "measurably irrelevant" (hybrid path) — CALIBRATED, see
        # agree_rank below and carta/hook/eval/calibrate.py. 0.65 sits just under the
        # weakest relevant top hit observed (0.651) and above the no-answer band
        # (0.600-0.659): it silences 9 of 10 prompts nothing answers at a cost of zero
        # relevant hits. 0.68 starts costing recall, 0.70 costs a lot of it.
        "low_threshold": 0.65,
        "max_results": 5,
        "judge_timeout_s": 3,
        "search_timeout_s": 3,      # wall-clock budget for the recall search (#106)
        # TCP connect probe to each NON-loopback backend (Qdrant, query Ollama) before
        # the hook does any work; if one does not answer in this time the prompt
        # proceeds with no recall. 0 disables the probe. (#106)
        "connect_timeout_s": 1.0,
        # Optional `hook_timeout_s`: a hard ceiling on the whole hook. Unset, it is
        # connect + search + judge budgets (+4 s for prompts over 500 chars) + 1 s.
        "ollama_model": "qwen3.5:0.8b",   # used when judge_backend == "ollama"
        # Gray-zone judge. "crossenc" (default) scores query-vs-passage with a local
        # fastembed cross-encoder: no Ollama, no reasoning model, ~10ms warm and ~0.5s
        # cold in a fresh process — which is what the hook is, once per prompt. On 229
        # labelled pairs from the 84-query eval corpus it reaches AUC 0.915 against
        # random chunks where the binary qwen3.5:2b judge reaches 0.78, and admits ~5%
        # of random chunks at the threshold below (the 0.8b judge admitted 59%).
        # "ollama" keeps the yes/no LLM judge (needs its model pulled). "auto" (default)
        # prefers the cross-encoder and falls back to the Ollama judge when fastembed is
        # not installed — it ships in the optional carta-cc[hybrid] extra, and a plain
        # install hard-defaulted to crossenc would leave the gray zone silent for good.
        "judge_backend": "auto",
        "judge_model": "Xenova/ms-marco-MiniLM-L-6-v2",
        # Raw cross-encoder logit, model-specific and NOT a probability. Calibrated with
        # carta/hook/eval/calibrate_gate.py: the point where ~5% of random chunks pass
        # while 80% of true passages do. Re-derive it if judge_model changes: with any
        # other judge_model (e.g. cross-encoder/ettin-reranker-17m-v1, #158; optional
        # `judge_model_file` = its ONNX path in the HF repo) this MiniLM value is treated
        # as unset and the judge stays silent until a threshold for that model is set.
        "judge_threshold": -10.4,
        # Measurably-low dense cosine (< low_threshold) -> silent; else top-N in
        # BOTH lanes -> inject; otherwise -> judge.
        # CALIBRATED (#118) with `python -m carta.hook.eval.calibrate gate` over an
        # 84-query eval corpus + 15 off-corpus prompts. 1 means "rank 0 in both lanes",
        # the only bypass strong enough to skip the judge: at 1, zero unrelated and one
        # plausible-but-wrong top hit inject unvetted, against six and four at the old
        # placeholder of 3 — while 12 of 40 relevant hits still bypass and the rest go to
        # a judge that now costs ~10ms (it used to be an LLM call that always timed out,
        # which is why bypassing it liberally once made sense).
        "agree_rank": 1,
        # Append one JSONL record per hook invocation to
        # ~/.carta/traces/<project>/hook-YYYY-MM.jsonl (never inside the repo).
        # The record holds the derived query, which for prompts <=500 chars is
        # the prompt verbatim — set false to switch that off.
        "trace": True,
        # Rule-based pre-gate (#166, carta/hook/prefilter.py): skip recall before any
        # embedding for prompts that ask nothing — confirmations ("yes", "go ahead",
        # "commit this"), slash commands, and mostly-pasted logs/diffs/stack traces.
        # Any "?" or wh-word keeps the prompt. Skips are traced with `"skip": <reason>`.
        # Off by default; set true to opt in.
        "skip_non_questions": False,
    },
    "hooks": {
        "stale_scan": {
            "enabled": True,
            "block_on_stale": False,
            # DEPRECATED and ignored since the RRF-scale fix (#121). It gated
            # run_search's fused RRF output — sum of 1/(k+rank), k=2 — as though it
            # were a cosine, so a hit ranked FIRST in one lane maxed at 0.5 and was
            # dropped before the judge. Left accepted-but-inert so existing configs
            # do not silently keep a mis-scaled value; use candidate_dense_threshold.
            "candidate_threshold": 0.65,
            # Relevance floor on the DENSE lane's raw cosine — an absolute measure,
            # unlike a rank statistic. 0.55 is deliberately below the recall hook's
            # 0.60 for the identical measurement: a missed supersession is invisible
            # and this feature is warn-only, so it errs toward reaching the judge.
            # Uncalibrated, like the hook's own values; max_judge_calls is the real
            # cost bound.
            "candidate_dense_threshold": 0.55,
            # Fused-result depth for the supersession search. Explicit and deeper
            # than search.top_n (5): a superseding doc fused at rank 6-29 was
            # retrieved and then truncated away before any threshold could see it,
            # so the gate could be tuned perfectly and still recover nothing.
            # Cost is unchanged — one judge call per chunk regardless of depth.
            "candidate_depth": 30,
            "judge_timeout_s": 60,
            "ollama_model": "qwen3.5:9b",
            "max_judge_calls": 30,
            "claude_md_nudge": True,
        },
    },
    "cross_project_recall": {
        "enabled": False,
        "scope": ["quirk"],
        "require_ollama_judge": True,
        "project_filter": {"mode": "all", "projects": []},
        "default_search_scope": "repo",  # "repo" | "shared" | "global"
        "global_pool": {
            "enabled": True,
            "auto_promote": False,
        },
    },
    # The graph arm (carta/graph/): deterministic doc->source edges and the
    # `carta impact` reverse lookup. Unrelated to search.graph above, which only
    # controls related: expansion inside retrieval. No model, Qdrant or Ollama
    # is involved in anything configured here.
    "graph": {
        "enabled": True,
        "doc_globs": ["**/*.md"],   # which files are docs (edge sources, and the eval's gold)
        "identifiers": {
            "enabled": True,
            "min_length": 3,
            "stoplist": [],         # extra tokens never stored as identifiers
        },
        "patterns": [],             # [{name, regex, where: all|prose|code}]
        "impact": {
            "top": 10,
            "min_score": 0.0,
            "kinds": ["mention", "cochange"],   # what docs name, and what git history shows
            "weights": {"mention": 1.0, "symbol": 0.8, "cochange": 1.0},
            "combine": "norm",      # how several kinds become one ranking: norm|rrf|sum|max
        },
        "scan": {
            "missing_paths": True,
            "ignore_docs": ["CHANGELOG*", "**/CHANGELOG*"],
            "history_limit": 5000,  # commits of history searched for deletions and renames
            "dangling_symbols": False,   # an identifier a doc names that left the code
            "ambiguous_symbols": False,  # an identifier defined in too many files to resolve
        },
        # Symbol edges (#131): identifiers resolved through an index another
        # tool wrote. Off until a provider is named; Carta never parses code.
        "symbols": {
            "provider": "none",     # none | ctags (universal-ctags, if installed) | file
            "file": "",             # repo-relative JSON-lines / TSV / ctags-JSON symbols file
            "max_definitions": 1,   # a name defined in more files than this is ambiguous
        },
        "replay": {
            "hub_share": 0.2,       # a doc in gold for more than this share of eligible commits
            "max_files": 100,       # commits touching more paths are skipped as bulk
            "popularity_window": 200,
            "min_population": 30,   # below this the replay report says "inconclusive"
        },
        # Co-change edges mined from first-parent git history (kind `cochange`).
        "cochange": {
            "enabled": True,
            "max_files": 30,        # a commit touching more paths is a bulk change: no pairs
            "min_support": 1,       # a pair is an edge once it has shared this many commits
            "min_score": 0.1,       # and its score (see measure) is at least this
            "measure": "confidence",    # confidence | lift
            "half_life": 100,       # commits after which a co-change counts half; 0 = no decay
            "pending_window": 1000,  # a pair below min_support is forgotten after this many
                                     # commits without recurring; 0 = never
            "follow_renames": True,  # a pure move (same content) keeps its history
        },
    },
    # Session memory (#137): Claude Code transcripts indexed into
    # {project}_sessions. Gated by modules.session_memory.
    "sessions": {
        # Opt-in, per project. Off: the Stop/SessionEnd hook indexes nothing and the
        # SessionStart hook prints no brief. `carta sessions index`, `carta sessions
        # brief` and `carta recall` still work when run by hand, so a project can be
        # backfilled and tried before anything runs on its own.
        "enabled": False,
        "transcripts_dir": "~/.claude/projects",
        # Where the incremental index state lives; "" = <carta home>/sessions/<project>/.
        # Machine-level, never in the repo: transcripts are per machine.
        "state_dir": "",
        # Without --backfill, `carta sessions index` looks only at transcripts
        # modified within this many days.
        "window_days": 3,
        # Count prompts a program sent through the Agent SDK as a session's prompts.
        # Off: a scripted session is not a person's session.
        "include_sdk_sessions": False,
        # The Stop hook fires after every assistant turn; it re-indexes a session at
        # most once per this many seconds. SessionEnd always indexes.
        "stop_hook_min_interval_s": 300,
        # `carta sessions brief` (the SessionStart primer): sessions shown for this
        # worktree, then for the rest of the repo; max_lines is capped at 15.
        "brief": {"worktree": 5, "repo": 5, "max_lines": 15, "width": 110},
        "limits": {
            "max_prompts": 60,
            "max_prompt_chars": 2000,
            "max_final_chars": 3000,
            "max_files": 100,
            "max_refs": 50,
            "max_commits": 50,
        },
    },
    "modules": {
        "doc_audit": True,
        "doc_embed": True,
        "doc_search": True,
        "session_memory": True,
        "proactive_recall": True,
    },
    "update_check": True,
}


class ConfigError(Exception):
    pass


def sessions_auto_enabled(cfg: dict) -> bool:
    """True when this project opted in to session memory running on its own (the
    indexing hook and the session-start brief): ``modules.session_memory`` is not
    switched off AND ``sessions.enabled`` is true. ``modules.session_memory`` alone
    is not consent: every config written before #137 already carries it as true.
    """
    if not (cfg.get("modules") or {}).get("session_memory", True):
        return False
    return (cfg.get("sessions") or {}).get("enabled", False) is True


def load_config(path: Path) -> dict:
    if not path.exists():
        raise ConfigError(f"Config not found: {path}")
    with open(path, encoding="utf-8") as f:
        try:
            raw = yaml.safe_load(f) or {}
        except yaml.YAMLError as e:
            raise ConfigError(f"Invalid YAML in {path}: {e}") from e
    for field in REQUIRED_FIELDS:
        if field not in raw:
            raise ConfigError(f"Missing required field: {field}")
    for field in REQUIRED_FIELDS:
        if not isinstance(raw[field], str) or not raw[field].strip():
            raise ConfigError(f"Field '{field}' must be a non-empty string")
    for key in ("embed", "modules", "search", "graph", "sessions"):
        if key in raw and not isinstance(raw[key], dict):
            raise ConfigError(f"Field '{key}' must be a mapping, got {type(raw[key]).__name__}")
    ingest = (raw.get("embed") or {}).get("ingest_ollama_url")
    if ingest is not None and not isinstance(ingest, str):
        raise ConfigError(
            f"Field 'embed.ingest_ollama_url' must be a URL string, got {type(ingest).__name__}"
        )
    merged = _deep_merge(DEFAULTS, raw)
    fusion_settings(merged.get("search", {}).get("hybrid") or {})   # fail at load, not mid-query
    return merged


FUSION_METHODS = ("rrf", "weighted_rrf", "dbsf", "convex")


def fusion_settings(hybrid_cfg: dict) -> dict:
    """Resolve and validate `search.hybrid.fusion*` into `{method, weights, alpha}` (#160).

    Unset keys fall back to DEFAULTS, so a cfg built in code (tests, MCP) without
    them resolves to plain RRF. Raises ConfigError on an unknown method, a
    negative or non-numeric weight, or an alpha outside [0, 1].
    """
    d = DEFAULTS["search"]["hybrid"]
    method = hybrid_cfg.get("fusion", d["fusion"])
    if method not in FUSION_METHODS:
        raise ConfigError(
            f"Field 'search.hybrid.fusion' must be one of {', '.join(FUSION_METHODS)}; "
            f"got {method!r}"
        )
    raw_w = hybrid_cfg.get("fusion_weights")
    if raw_w is None:
        raw_w = {}
    if not isinstance(raw_w, dict):
        raise ConfigError("Field 'search.hybrid.fusion_weights' must be a mapping "
                          "with 'dense' and/or 'sparse'")
    weights = {}
    for lane in ("dense", "sparse"):
        w = raw_w.get(lane, d["fusion_weights"][lane])
        if isinstance(w, bool) or not isinstance(w, (int, float)) or w < 0:
            raise ConfigError(
                f"Field 'search.hybrid.fusion_weights.{lane}' must be a number >= 0; got {w!r}"
            )
        weights[lane] = float(w)
    alpha = hybrid_cfg.get("fusion_alpha", d["fusion_alpha"])
    if isinstance(alpha, bool) or not isinstance(alpha, (int, float)) or not 0 <= alpha <= 1:
        raise ConfigError(
            f"Field 'search.hybrid.fusion_alpha' must be a number in [0, 1]; got {alpha!r}"
        )
    return {"method": method, "weights": weights, "alpha": float(alpha)}


# ---------------------------------------------------------------------------
# Ollama endpoints: query vs ingest (#116)
# ---------------------------------------------------------------------------

DEFAULT_OLLAMA_URL = "http://localhost:11434"


def query_ollama_url(cfg: dict) -> str:
    """Ollama for the QUERY path: `embed.ollama_url`.

    Used by everything that runs while someone waits: the query embed (and HyDE) in
    `carta search`, the MCP tools and the recall hook; the LLM reranker; the recall
    hook's judge and long-prompt query extractor; the stale-scan judge; doctor's
    recall checks. Single-host configs only ever set this key.
    """
    embed = cfg.get("embed") or {}
    url = embed.get("ollama_url") or DEFAULT_OLLAMA_URL
    return str(url).strip().rstrip("/")


def ingest_ollama_url(cfg: dict) -> str:
    """Ollama for the INGEST path: `embed.ingest_ollama_url`, else `embed.ollama_url`.

    Used by `carta embed` and everything under it: document chunk embeds, OCR and
    vision descriptions. These are the slow, batch calls that want a GPU host; the
    query path must not follow them there (#116). Unset or blank means "same as
    ollama_url", which is exactly the pre-#116 behaviour.
    """
    embed = cfg.get("embed") or {}
    url = embed.get("ingest_ollama_url")
    if isinstance(url, str) and url.strip():
        return url.strip().rstrip("/")
    return query_ollama_url(cfg)


def vision_num_ctx(cfg: dict) -> int:
    """`embed.vision_num_ctx` as an int (#148); 0 when unset-to-zero or invalid.

    Sent as Ollama's ``options.num_ctx`` on every OCR/vision call. 0 means the
    request carries no context size and runs at the Ollama server's default.
    """
    embed = cfg.get("embed") or {}
    raw = embed.get("vision_num_ctx", DEFAULTS["embed"]["vision_num_ctx"])
    try:
        n = int(raw or 0)
    except (TypeError, ValueError):
        return 0
    return max(n, 0)


def is_split_ollama(cfg: dict) -> bool:
    """True when ingest and query use different Ollama endpoints."""
    return ingest_ollama_url(cfg) != query_ollama_url(cfg)


def is_loopback_url(url: str) -> bool:
    """True when `url`'s host is this machine (localhost, 127.0.0.0/8, ::1).

    A loopback service that is down refuses a connection instantly, so only a
    non-loopback endpoint can stall a caller for its full timeout.
    """
    import ipaddress
    from urllib.parse import urlparse

    try:
        host = urlparse(url if "//" in url else f"//{url}").hostname or ""
    except ValueError:
        return False
    host = host.lower()
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def collection_name(cfg: dict, type_: str) -> str:
    return f"{cfg['project_name']}_{type_}"


def collection_for_doc_type(cfg: dict, doc_type: str) -> str:
    """Return the collection name for a given doc_type (Plan 999.1-02).

    Maps protected types (quirk, bug-note, helpful-note) to a dedicated _notes collection.
    Maps session type to _session collection.
    Maps all other types (including unknown) to _doc collection.

    Args:
        cfg: carta config dict (must contain project_name).
        doc_type: document type string.

    Returns:
        Collection name (e.g., "myproject_doc", "myproject_notes", "myproject_session").
    """
    if doc_type in NOTE_DOC_TYPES:
        return collection_name(cfg, "notes")
    elif doc_type == "session":
        return collection_name(cfg, "session")
    else:
        return collection_name(cfg, "doc")


def find_config(start: Path = None) -> Path:
    """Walk up from start (or cwd) looking for .carta/config.yaml.

    Args:
        start: directory to begin the search (defaults to cwd).

    Returns:
        Path to the config file.

    Raises:
        FileNotFoundError: if no .carta/config.yaml found up to filesystem root.
    """
    current = (start or Path.cwd()).resolve()
    while True:
        candidate = current / ".carta" / "config.yaml"
        if candidate.exists():
            return candidate
        parent = current.parent
        if parent == current:
            break
        current = parent
    raise FileNotFoundError(
        ".carta/config.yaml not found (searched up to filesystem root). "
        "Run `carta init` first."
    )


def _deep_merge(base: dict, override: dict) -> dict:
    import copy

    result = copy.deepcopy(base)
    for k, v in override.items():
        if k in result and isinstance(result[k], dict) and isinstance(v, dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = v
    return result


def get_search_scope(cfg: dict) -> str:
    """Get the default search scope from config.
    
    Args:
        cfg: Carta config dict
    
    Returns:
        'repo', 'shared', or 'global'
    """
    return cfg.get("cross_project_recall", {}).get("default_search_scope", "repo")
