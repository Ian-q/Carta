from dataclasses import dataclass
from pathlib import Path
from typing import Optional
import os
import re
import unicodedata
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
NOTE_DOC_TYPES = ("quirk", "bug-note", "helpful-note")

DEFAULTS = {
    "docs_root": "docs/",
    "stale_threshold_days": 30,
    "needs_input_at_audit_count": 3,
    "anchor_doc": "CLAUDE.md",
    # More anchor docs, beside anchor_doc: the scanner does not flag them as
    # homeless markdown outside docs_root. Paths or basenames.
    "anchor_docs": [],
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
        # Chunks of one file a result may show: the best as `excerpt`, the next ones
        # as `passages` on the same result (#153). 1 = the best chunk only.
        "passages_per_result": 3,
        "hybrid": {
            "enabled": True,
            "bm25_model": "Qdrant/bm25",
            "prefetch_limit": 40,
            # Qdrant's server-side RRF used k=2; kept as the default so client-side
            # fusion is behaviour-identical. Flath's course and most literature use
            # 60. Changing it shifts ordering — do it against an eval, not by feel.
            "rrf_k": 2,
        },
        "rerank": {
            "enabled": False,
            "backend": "cross-encoder",   # cross-encoder | llm
            "model": "BAAI/bge-reranker-base",   # used when backend=cross-encoder
            "llm_model": "qwen3.5:0.8b",  # used when backend=llm (local Ollama)
            "llm_timeout_s": 20,
            "llm_ollama_url": "",         # Ollama for backend=llm; "" = embed.ollama_url (#192)
            "candidate_pool": 30,
            # Rerank chunks, then collapse to one result per file (#153). False =
            # collapse first, so the reranker sees each file's fusion-best chunk only.
            # With this on, candidate_pool counts chunks, not files.
            "before_dedupe": True,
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
        "hyde": {
            # Opt-in (#162): also add the caller's hypothetical to the BM25 query, the
            # query counted `sparse_query_repeat` times to its once. No effect on a
            # search without a hypothetical. See carta/search/hyde.py.
            "sparse": False,
            "sparse_query_repeat": 1,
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
        "ollama_vision_model": "qwen3-vl:8b-instruct",  # the plain 8b tag always thinks (#240)
        "ocr_model": "glm-ocr:latest",  # NEW: for text/table extraction
        "vision_routing": "auto",  # auto | ocr | vision | off
        "vision_text_min_chars": 150,      # below → FLATTENED
        "vision_text_max_chars": 600,      # above → captions are cross-refs, skip
        "vision_flattened_min_yield": 50,  # GLM-OCR chars below this → LLaVA fallback
        "vision_max_images_per_page": 4,   # cap LLaVA calls per page (largest first)
        "vision_image_min_area_fraction": 0.05,  # images smaller than 5% of page area are decorative
        "vision_workers": 4,               # parallel vision/OCR HTTP calls per PDF (1 = serial)
        "embedding_workers": 8,            # parallel text-embedding HTTP calls (1 = serial)
        "file_timeout_s": 600,  # seconds allowed per file; raise for large/dense PDFs
        "status_file": True,  # write .carta/embed-status.json for the status-line widget
        # Generations kept in a sidecar's version_history when a changed file is
        # re-embedded; older entries are dropped.
        "max_generations": 2,
        # After `carta embed`, warn when this fraction of the files it saw is still
        # stale (changed since embedded, but not re-embedded this run).
        "stale_alert_threshold": 0.30,
        # `carta embed --if-due` does nothing while the last run is newer than this
        # many hours. Under 24 on purpose: with 24, a daily job whose last run ended
        # a few minutes past the hour would skip every other day. (#194)
        "if_due_interval_hours": 20,
        # `carta status` and the SessionStart brief flag a project whose last embed is
        # older than this many days. 0 = never. (#194)
        "index_stale_days": 14,
        "chunking": {
            "max_tokens": 800,
            "overlap_fraction": 0.15,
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
        "vision_call_max_s": 600,  # total seconds per OCR/vision call; the text so far is kept and the page marked for a retry (0 = no limit) (#229)
        "vision_max_tokens": 8192,  # output cap per OCR/vision call (options.num_predict), a thinking model's hidden thinking included; 0 = send none (#229)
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
        "visual_timeout_s": 900,    # --visual drain: a page with no progress (no finished model call / step) for this long is cancelled, failed and left pending (0 = unbounded) (#183)
        "visual_batch_calls": 120,  # --visual drain: model calls per batch; each model loads once per batch, and an interrupted run repeats at most one batch (1 = one page at a time) (#238)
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
        # After a failed probe, prompts skip recall at once for this many seconds
        # (machine-wide, per origin; at most 300) instead of probing again. 0 = off. (#192)
        "down_cache_s": 60,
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
        # not installed — a core dependency since #180, but a broken or --no-deps install
        # hard-defaulted to crossenc would leave the gray zone silent for good.
        "judge_backend": "auto",
        "judge_model": "Xenova/ms-marco-MiniLM-L-6-v2",
        # Raw cross-encoder logit, model-specific and NOT a probability. Calibrated with
        # carta/hook/eval/calibrate_gate.py: the point where ~5% of random chunks pass
        # while 80% of true passages do. Re-derive it if judge_model changes.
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
        # embedding for prompts that ask nothing: Claude Code's own "background command
        # finished" notices, bare slash commands, confirmations ("yes", "go ahead").
        # On 402 traced prompts it skipped 10%; every injection it dropped was noise.
        # Skips are traced with `"skip": <reason>`. Set false to search every prompt.
        "skip_non_questions": True,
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
            "ollama_url": "",       # Ollama for this judge; "" = embed.ollama_url (#192)
            "max_judge_calls": 30,
            "claude_md_nudge": True,
        },
    },
    # MCP carta_search(scope="shared"): also search other projects' collections.
    "cross_project_recall": {
        "enabled": False,
        "project_filter": {"mode": "all", "projects": []},  # mode: all | include | exclude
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
        # backfilled and tried before anything runs on its own. On is not enough on
        # its own: this file is usually committed, so the hooks also need this
        # machine's approval for the current endpoints (`carta sessions approve`,
        # carta/sessions/consent.py).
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
        # A session that crashed or was killed never fires SessionEnd. On SessionStart
        # a detached catch-up indexes this project's transcripts changed since their
        # last indexed record (#193), at most once per this many seconds.
        "catchup_min_interval_s": 3600,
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


# Characters a project name cannot have: those Qdrant does not allow in a collection
# name, and `#` and percent escapes, which older qdrant-client versions put into the
# request path as is (so `other_doc#` would address another project's collection).
NAME_FORBIDDEN_RE = re.compile(r"""[<>"/\\|?*#]|%[0-9A-Fa-f]{2}""")
_MAX_NAME_BYTES = 255                       # Qdrant's limit for a collection name


def name_problem(name) -> Optional[str]:
    """Why ``name`` cannot be a project or collection name, or ``None``. The one rule,
    used by ``carta.trust`` (so before any request) and ``carta.share``: every accepted name
    reaches Qdrant exactly as written, so no two of them address one collection. A
    project name is usually a directory name; inner spaces, dots and non-ASCII letters
    are fine."""
    if not isinstance(name, str) or not name:
        return "it must be a non-empty string"
    if name != name.strip():
        return "it starts or ends with a space or line break"
    if not name.isprintable():
        return "it has a tab, line break or invisible character"
    if name in (".", ".."):
        return "it is a path, not a name"
    if NAME_FORBIDDEN_RE.search(name):
        return 'it has one of < > " / \\ | ? * # or a %-escape'
    if len(name.encode("utf-8", "replace")) > _MAX_NAME_BYTES:
        return f"it is longer than {_MAX_NAME_BYTES} bytes"
    return None


def name_in_path(cfg: dict) -> str:
    """``project_name`` for use as one folder or file name; ``ValueError`` when it could
    lead somewhere else (``load_config`` accepts any)."""
    problem = name_problem(cfg["project_name"])
    if problem:
        raise ValueError(f"project_name {ascii(cfg['project_name'])[:80]} cannot be used: {problem}")
    return cfg["project_name"]


def same_name_key(name: str) -> str:
    """Names with equal keys are treated as one project when deciding whose it is.
    Qdrant tells ``Alpha`` from ``alpha``, but on a disk that ignores letter case or
    Unicode form their collections share a folder."""
    return unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", name).casefold())


@dataclass(frozen=True)
class ConfigSource:
    """What ``carta.trust`` must know about the config a server URL came from."""
    root: str                                   # directory holding .carta/
    project_name: str
    servers: tuple[tuple[str, str, str], ...]   # (service, config key, URL), all of them
    shared: bool = False                        # may read other projects' collections


class Endpoint(str):
    """A server URL that remembers the config it was read from (``source``).

    ``load_config`` returns these for every server a config names, so ``carta.backend``
    and ``carta.qdrant`` can check the very config whose URL they were handed, with no
    second read of the file, and without each caller passing the config along.
    ``source`` is ``None`` for a URL a person typed. A URL rebuilt some other way (an
    f-string) is a plain ``str``, and is never sent a saved key.
    """
    source: Optional[ConfigSource]

    def __new__(cls, url: str, source: Optional[ConfigSource] = None):
        self = super().__new__(cls, url)
        self.source = source
        return self

    def __str__(self) -> str:
        return self

    def strip(self, *args) -> "Endpoint":
        return Endpoint(super().strip(*args), self.source)

    def rstrip(self, *args) -> "Endpoint":
        return Endpoint(super().rstrip(*args), self.source)


def sessions_auto_enabled(cfg: dict) -> bool:
    """True when this project opted in to session memory running on its own (the
    indexing hook and the session-start brief): ``modules.session_memory`` is not
    switched off AND ``sessions.enabled`` is true. ``modules.session_memory`` alone
    is not consent: every config written before #137 already carries it as true.
    """
    if not (cfg.get("modules") or {}).get("session_memory", True):
        return False
    return (cfg.get("sessions") or {}).get("enabled", False) is True


# Keys Carta once defined but never read (#190). Old configs still carry them;
# load_config keeps accepting them, and `carta doctor` names them so they can go.
RETIRED_CONFIG_KEYS = (
    ("embed", "classification"),
    ("embed", "chunking", "preserve_tables"),
    ("cross_project_recall", "scope"),
    ("cross_project_recall", "require_ollama_judge"),
    ("cross_project_recall", "default_search_scope"),
    ("cross_project_recall", "global_pool"),
)


def retired_config_keys(cfg: dict) -> list[str]:
    """Dotted names of the RETIRED_CONFIG_KEYS present in *cfg*, in that order."""
    found = []
    for path in RETIRED_CONFIG_KEYS:
        node = cfg
        for part in path[:-1]:
            node = node.get(part) if isinstance(node, dict) else None
        if isinstance(node, dict) and path[-1] in node:
            found.append(".".join(path))
    return found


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
    root = path.absolute().parent.parent
    for path in (_RERANK_URL_KEY, _STALE_JUDGE_URL_KEY):
        url = _nested(merged, path)
        if url is not None and not isinstance(url, str):
            raise ConfigError(
                f"Field '{'.'.join(path)}' must be a URL string, got {type(url).__name__}")
    if merged["search"]["hyde"] is None:  # a bare `hyde:` with its keys commented out
        merged["search"]["hyde"] = dict(DEFAULTS["search"]["hyde"])
    hyde = merged["search"]["hyde"]
    if not isinstance(hyde, dict):
        raise ConfigError(f"Field 'search.hyde' must be a mapping, got {type(hyde).__name__}")
    if not isinstance(hyde["sparse"], bool):
        raise ConfigError(f"Field 'search.hyde.sparse' must be true or false, got {hyde['sparse']!r}")
    repeat = hyde["sparse_query_repeat"]
    if isinstance(repeat, bool) or not isinstance(repeat, int) or repeat < 1:
        raise ConfigError(
            f"Field 'search.hyde.sparse_query_repeat' must be an integer >= 1, got {repeat!r}"
        )
    _bind_servers(merged, root)
    return merged


def _represent_endpoint(dumper, url: Endpoint):
    return dumper.represent_str("".join(url))


yaml.add_representer(Endpoint, _represent_endpoint)
yaml.add_representer(Endpoint, _represent_endpoint, Dumper=yaml.SafeDumper)


# Every config key that names a server, with the service behind it. A new key that
# holds a server URL must be added here (carta/tests/test_trust.py checks DEFAULTS).
SERVER_KEYS = (
    ("qdrant", ("qdrant_url",)),
    ("ollama", ("embed", "ollama_url")),
    ("ollama", ("embed", "ingest_ollama_url")),
    ("ollama", ("search", "rerank", "llm_ollama_url")),
    ("ollama", ("hooks", "stale_scan", "ollama_url")),
)


_NO_SCHEME_RE = re.compile(r"[A-Za-z0-9._-]+(?::[0-9]+)?(?=/|$)")


def with_scheme(service: str, url: str) -> str:
    """``host:6333`` as ``http://host:6333`` for Qdrant, whose client reads it that way."""
    url = url.strip()
    return f"http://{url}" if service == "qdrant" and _NO_SCHEME_RE.match(url) else url


def _bind_servers(cfg: dict, root: Path) -> None:
    """Replace every server URL in ``cfg`` by an ``Endpoint`` carrying its source."""
    found = []
    for service, path in SERVER_KEYS:
        url = _nested(cfg, path)
        if isinstance(url, str) and url.strip():
            found.append((service, path, with_scheme(service, url)))
    shared = cfg.get("cross_project_recall")
    source = ConfigSource(
        root=str(root), project_name=cfg["project_name"],
        servers=tuple((service, ".".join(path), url) for service, path, url in found),
        shared=isinstance(shared, dict) and bool(shared.get("enabled")))
    for _service, path, url in found:
        node = cfg
        for part in path[:-1]:
            node = node[part]
        node[path[-1]] = Endpoint(url, source)


# ---------------------------------------------------------------------------
# Ollama endpoints: query vs ingest (#116)
# ---------------------------------------------------------------------------

DEFAULT_OLLAMA_URL = "http://localhost:11434"


def query_ollama_url(cfg: dict) -> str:
    """Ollama for the QUERY path: `embed.ollama_url`.

    Used by everything that runs while someone waits: the query embed (and HyDE) in
    `carta search`, the MCP tools and the recall hook; the recall hook's judge and
    long-prompt query extractor; doctor's recall checks. The LLM reranker and the
    stale-scan judge use it too unless they name their own (`rerank_ollama_url`,
    `stale_judge_ollama_url`). Single-host configs only ever set this key.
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


_RERANK_URL_KEY = ("search", "rerank", "llm_ollama_url")
_STALE_JUDGE_URL_KEY = ("hooks", "stale_scan", "ollama_url")


def _nested(cfg: dict, path: tuple[str, ...]):
    node = cfg
    for part in path:
        node = node.get(part) if isinstance(node, dict) else None
    return node


def _component_ollama_url(cfg: dict, path: tuple[str, ...]) -> str:
    url = _nested(cfg, path)
    if isinstance(url, str) and url.strip():
        return url.strip().rstrip("/")
    return query_ollama_url(cfg)


def rerank_ollama_url(cfg: dict) -> str:
    """Ollama for the LLM reranker: `search.rerank.llm_ollama_url`, else
    `embed.ollama_url` (#192)."""
    return _component_ollama_url(cfg, _RERANK_URL_KEY)


def stale_judge_ollama_url(cfg: dict) -> str:
    """Ollama for the stale-scan / claude-md supersession judge:
    `hooks.stale_scan.ollama_url`, else `embed.ollama_url` (#192). That judge is a
    large model run before a push, so it can live on a GPU host while the
    prompt-blocking calls stay local."""
    return _component_ollama_url(cfg, _STALE_JUDGE_URL_KEY)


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


def vision_call_limits(cfg: dict) -> tuple[int, float]:
    """``(vision_max_tokens, vision_call_max_s)`` for one OCR/vision call (#229).

    0 means no limit; a missing or invalid value falls back to the default.
    """
    embed = cfg.get("embed") or {}
    out = []
    for key in ("vision_max_tokens", "vision_call_max_s"):
        default = DEFAULTS["embed"][key]
        try:
            out.append(max(0, int(embed.get(key, default))))
        except (TypeError, ValueError):
            out.append(default)
    return out[0], float(out[1])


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
