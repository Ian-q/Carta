"""Optional per-file JSONL performance log for ``carta embed`` (``CARTA_PERF_LOG``)."""

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from carta import __version__ as _CARTA_VERSION


# Env var that, when set, points run_embed at a JSONL log it appends one row
# to per processed file. Useful for profiling long batch runs.
_PERF_LOG_ENV = "CARTA_PERF_LOG"


def _resolve_perf_log_path(repo_root: Path) -> Optional[Path]:
    """Resolve CARTA_PERF_LOG to an absolute path, or None if unset.

    Also touches the file so `tail -f` can attach before the first row lands.
    """
    raw = os.environ.get(_PERF_LOG_ENV)
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = repo_root / path
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)
    except Exception as exc:
        print(f"Warning: cannot create perf log file {path}: {exc}",
              file=sys.stderr, flush=True)
        return None
    return path


def _build_perf_context(cfg: dict) -> dict:
    """Static fields included on every perf-log row for a single embed session."""
    embed_cfg = cfg.get("embed", {}) or {}
    return {
        "carta_version": _CARTA_VERSION,
        "models": {
            "embedding": embed_cfg.get("ollama_model"),
            "vision":    embed_cfg.get("ollama_vision_model"),
            "ocr":       embed_cfg.get("ocr_model"),
        },
        "workers": {
            "vision":    int(embed_cfg.get("vision_workers", 4)),
            "embedding": int(embed_cfg.get("embedding_workers", 8)),
        },
    }


def _summarize_vision_strategies(events: list[dict]) -> dict[str, int]:
    """Count vision-router events by model_used (e.g. {'glm-ocr': 30, 'llava': 5})."""
    counts: dict[str, int] = {}
    for e in events or []:
        m = e.get("model_used", "unknown")
        counts[m] = counts.get(m, 0) + 1
    return counts


def _write_perf_log_entry(path: Optional[Path], entry: dict) -> None:
    """Append one JSONL row. Logging failures must never abort the embed."""
    if path is None:
        return
    entry = {"ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"), **entry}
    try:
        with path.open("a") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception as exc:
        print(f"Warning: perf log write failed: {exc}", file=sys.stderr, flush=True)
