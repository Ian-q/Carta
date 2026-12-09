"""Local cross-encoder relevance scoring via fastembed TextCrossEncoder.

Lazy-loaded, cached. Used twice: to rerank fused search candidates (`rerank_hits`),
and by the proactive-recall hook's judge (`score_pairs`), which asks the same
question — does this passage answer this query — on a prompt-blocking path.

No API key, CPU/ONNX. Models are cached under ~/.carta/models/fastembed, NOT in
fastembed's default location ($TMPDIR/fastembed_cache): the OS reaps temp files, and
a reaped cache means re-downloading ~80MB inside a hook that blocks prompt submission.

Models fastembed does not ship (#158): a name in `KNOWN_CUSTOM_CROSS_ENCODERS`, or any
HF repo given together with a `model_file`, is registered with
`TextCrossEncoder.add_custom_model` (fastembed >= 0.7) before it is loaded. Built-in
names are never registered, so the defaults load exactly as before.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

DEFAULT_RERANK_MODEL = "BAAI/bge-reranker-base"

# Indirection so tests can substitute the classes without touching fastembed's import.
_TextCrossEncoder = None
_ModelSource = None


@dataclass(frozen=True)
class CustomCrossEncoder:
    """What fastembed needs to register a cross-encoder it does not ship."""
    hf_repo: str
    model_file: str          # ONNX path inside the HF repo
    max_length: int | None   # documentation only: fastembed reads the real limit
                             # from the repo's tokenizer_config.json
    license: str
    size_in_gb: float        # approximate (fp32 parameters x 4 bytes)
    description: str


# The ettin cross-encoders (#158): ModernBERT-style, Apache-2.0. Candidates for the recall
# judge (17m) and the rerank stage (32m / 68m). NOT yet verified against the HF repos —
# the repo listing could not be fetched when this table was written, so `model_file` is
# fastembed's conventional "onnx/model.onnx" and `max_length` is the Ettin encoders'
# 8K context, unchecked against these repos (fastembed truncates to whatever the repo's
# tokenizer_config.json says, not to this field). If the ONNX export lives elsewhere in the repo, override it with
# `proactive_recall.judge_model_file` / `search.rerank.model_file` (no code change).
KNOWN_CUSTOM_CROSS_ENCODERS: dict[str, CustomCrossEncoder] = {
    "cross-encoder/ettin-reranker-17m-v1": CustomCrossEncoder(
        hf_repo="cross-encoder/ettin-reranker-17m-v1", model_file="onnx/model.onnx",
        max_length=8192, license="apache-2.0", size_in_gb=0.07,
        description="Ettin 17M cross-encoder reranker"),
    "cross-encoder/ettin-reranker-32m-v1": CustomCrossEncoder(
        hf_repo="cross-encoder/ettin-reranker-32m-v1", model_file="onnx/model.onnx",
        max_length=8192, license="apache-2.0", size_in_gb=0.13,
        description="Ettin 32M cross-encoder reranker"),
    "cross-encoder/ettin-reranker-68m-v1": CustomCrossEncoder(
        hf_repo="cross-encoder/ettin-reranker-68m-v1", model_file="onnx/model.onnx",
        max_length=8192, license="apache-2.0", size_in_gb=0.27,
        description="Ettin 68M cross-encoder reranker"),
}


def known_custom_model(model_name: str) -> CustomCrossEncoder | None:
    """The table entry for *model_name* (case-insensitive, as fastembed matches names)."""
    key = model_name.lower()
    for name, spec in KNOWN_CUSTOM_CROSS_ENCODERS.items():
        if name.lower() == key:
            return spec
    return None


def model_cache_dir() -> Path:
    """Durable cache for fastembed models (machine-level, like ~/.carta/traces)."""
    return Path.home() / ".carta" / "models" / "fastembed"


def _load_fastembed() -> None:
    global _TextCrossEncoder, _ModelSource
    if _TextCrossEncoder is None:
        from fastembed.rerank.cross_encoder import TextCrossEncoder
        _TextCrossEncoder = TextCrossEncoder
    if _ModelSource is None:
        try:
            from fastembed.common.model_description import ModelSource
        except ImportError:   # fastembed < 0.7: no custom cross-encoders; see _register
            ModelSource = None
        _ModelSource = ModelSource


def _register_if_custom(model_name: str, model_file: str | None) -> None:
    """Register *model_name* with fastembed when it is not a model fastembed ships.

    No-op for a name that is neither in `KNOWN_CUSTOM_CROSS_ENCODERS` nor given a
    `model_file`: fastembed then raises its own "not supported" error, exactly as
    before #158. No-op too for a name fastembed already lists — its built-ins (the
    defaults) and anything registered earlier in this process — so a `model_file`
    override never shadows a built-in. Raises when registration is needed but the
    installed fastembed cannot do it; every caller already fails open on a raise.
    """
    spec = known_custom_model(model_name)
    if spec is None and not model_file:
        return
    listed = {m["model"].lower() for m in _TextCrossEncoder.list_supported_models()}
    if model_name.lower() in listed:
        return
    add = getattr(_TextCrossEncoder, "add_custom_model", None)
    if add is None or _ModelSource is None:
        raise RuntimeError(
            f"cross-encoder {model_name!r} is not built into fastembed and registering it "
            "needs fastembed >= 0.7 (TextCrossEncoder.add_custom_model); upgrade fastembed "
            "or use a built-in model")
    add(
        model=model_name,
        sources=_ModelSource(hf=spec.hf_repo if spec else model_name),
        model_file=model_file or spec.model_file,
        description=spec.description if spec else "",
        license=spec.license if spec else "",
        size_in_gb=spec.size_in_gb if spec else 0.0,
    )


@lru_cache(maxsize=2)
def _model(model_name: str, model_file: str | None = None):
    _load_fastembed()
    _register_if_custom(model_name, model_file)
    cache = model_cache_dir()
    cache.mkdir(parents=True, exist_ok=True)
    return _TextCrossEncoder(model_name=model_name, cache_dir=str(cache))


def _scores(query: str, texts: list[str], model_name: str,
            model_file: str | None = None) -> list[float]:
    return [float(s) for s in _model(model_name, model_file).rerank(query, texts)]


def score_pairs(query: str, texts: list[str], model_name: str,
                model_file: str | None = None) -> list[float]:
    """Cross-encoder relevance score for each text against *query* (higher is better).

    Raw model logits, unbounded and model-specific: compare them to each other or to a
    threshold calibrated for that model, never across models. *model_file* is the ONNX
    path inside the HF repo, used only for a model fastembed does not ship (#158).
    """
    return _scores(query, texts, model_name, model_file)


def rerank_hits(query: str, hits: list[dict], model_name: str, top_n: int,
                model_file: str | None = None) -> list[dict]:
    """Score, sort, and truncate *hits* by cross-encoder relevance to *query*.

    Mutates each dict in *hits* by stamping a ``rerank_score`` key, then sorts
    the list in-place (highest score first) and returns the leading *top_n*
    entries.  The caller is responsible for stripping ``rerank_score`` if a
    stable output shape is required.  ``_model`` is lazy-loaded and cached; it
    may raise (e.g. ``ImportError`` or a download error) on the first call if
    the fastembed model cannot be loaded.
    """
    if not hits:
        return hits
    texts = [h.get("text", "") for h in hits]
    scores = _scores(query, texts, model_name, model_file)
    for h, s in zip(hits, scores):
        h["rerank_score"] = s
    hits.sort(key=lambda h: h["rerank_score"], reverse=True)
    return hits[:top_n]


def rerank_dispatch(query: str, hits: list[dict], *, rr_cfg: dict, ollama_url: str,
                    top_n: int) -> list[dict]:
    """Route reranking to the configured backend. Defaults to cross-encoder.

    rr_cfg is cfg["search"]["rerank"]. backend="llm" uses the listwise Ollama
    reranker; anything else (incl. unset) uses the fastembed cross-encoder.
    """
    if rr_cfg.get("backend", "cross-encoder") == "llm":
        from carta.search.llm_rerank import llm_rerank_hits
        return llm_rerank_hits(
            query, hits,
            model=rr_cfg.get("llm_model", "qwen3.5:0.8b"),
            ollama_url=ollama_url,
            top_n=top_n,
            timeout_s=rr_cfg.get("llm_timeout_s", 20),
        )
    return rerank_hits(query, hits, model_name=rr_cfg.get("model", DEFAULT_RERANK_MODEL),
                       top_n=top_n, model_file=rr_cfg.get("model_file"))
