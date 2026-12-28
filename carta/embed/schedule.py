"""When a project was last embedded, and whether it is time to do it again (#194).

``run_embed`` stamps every completed full run here, so three things can ask how old the
index is: ``carta embed --if-due`` (for launchd, systemd or cron), ``carta status``
and the SessionStart brief. A scheduled check that finds nothing to embed counts as
a run: the index was confirmed current.

The stamp is machine-level state, one small file per checkout under
``<carta home>/embed-runs/``: when *this machine* last embedded a checkout does not
belong in the repository. Only a stamp makes a run "not due". ``.carta/embed-status.json``
is not evidence of one: visual drains, imports, changed-only runs and runs in which
every file timed out write the same "done". A project with no stamp yet shows the
age of its newest embedded document instead.

Stdlib only at import time: ``--if-due`` answers "not yet" without loading the
embed pipeline.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

DEFAULT_INTERVAL_HOURS = 20
DEFAULT_STALE_DAYS = 14

_INDEXED_AT = re.compile(r"""^indexed_at:\s*['"]?([^'"\n]+)""", re.M)


def _number(cfg: dict | None, key: str, default: float) -> float:
    embed = (cfg or {}).get("embed")
    raw = embed.get(key, default) if isinstance(embed, dict) else default
    try:
        return max(float(raw), 0.0)
    except (TypeError, ValueError):
        return float(default)


def stamp_path(repo_root: Path | str) -> Path:
    from carta.registry import carta_home
    key = os.path.realpath(repo_root)
    return carta_home() / "embed-runs" / (hashlib.sha256(key.encode()).hexdigest()[:24] + ".json")


def _as_time(value, now: float) -> float | None:
    """A timestamp in the past; anything else (missing, malformed, in the future
    after a clock change) is unknown."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if 0 < value <= now else None


def record_run(repo_root: Path | str, *, now: float | None = None) -> None:
    """Stamp a completed run. Best-effort: never fails the embed."""
    path = stamp_path(repo_root)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps({"path": os.path.realpath(repo_root),
                                   "at": time.time() if now is None else now}))
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def last_run(repo_root: Path | str, *, now: float | None = None) -> float | None:
    """When this checkout last completed a full embed on this machine (its stamp),
    or ``None``."""
    now = time.time() if now is None else now
    try:
        return _as_time(json.loads(stamp_path(repo_root).read_text())["at"], now)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def newest_indexed_at(repo_root: Path | str, *, now: float | None = None) -> float | None:
    """When the newest embedded document was embedded, from the sidecars. A line scan,
    not a YAML parse: the SessionStart brief may call it."""
    from carta.embed.sidecar_walk import iter_sidecar_files
    from carta.embed.staleness import _parse_ts
    now = time.time() if now is None else now
    newest = None
    for path in iter_sidecar_files(Path(repo_root)):
        try:
            m = _INDEXED_AT.search(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        t = _as_time(_parse_ts(m.group(1).strip()), now) if m else None
        if t is not None and (newest is None or t > newest):
            newest = t
    return newest


def completed(summary: dict) -> bool:
    """Whether a run counts: something got through, or nothing failed. A run in which
    every file failed (Ollama down) must not look like a fresh index."""
    through = (summary.get("embedded") or summary.get("extraction_failed")
               or summary.get("no_text_content"))
    return bool(through) or not any(
        summary.get(k) for k in ("errors", "failed", "partial", "timed_out"))


def is_due(repo_root: Path | str, cfg: dict, *, now: float | None = None) -> bool:
    """False while the last run is newer than ``embed.if_due_interval_hours``."""
    now = time.time() if now is None else now
    last = last_run(repo_root, now=now)
    hours = _number(cfg, "if_due_interval_hours", DEFAULT_INTERVAL_HOURS)
    return last is None or now - last >= hours * 3600


def has_work(repo_root: Path, cfg: dict) -> bool:
    """Whether ``carta embed`` would find anything: a pending, changed or not yet
    inducted file. Reads sidecars and file metadata only; contacts nothing."""
    from carta.embed.discovery import _iter_inductable_files, discover_pending_files
    from carta.embed.induct import sidecar_path
    from carta.embed.staleness import REEMBED_KINDS, scan_staleness
    if discover_pending_files(repo_root):
        return True
    if any(e.kind in REEMBED_KINDS for e in scan_staleness(repo_root, quick=True)):
        return True
    docs_root = Path(repo_root) / cfg.get("docs_root", "docs/")
    return docs_root.is_dir() and any(
        not sidecar_path(p, repo_root).exists()
        for p in _iter_inductable_files(docs_root, repo_root=repo_root,
                                        excluded_paths=cfg.get("excluded_paths", [])))


def index_age(repo_root: Path | str, cfg: dict | None = None, *,
              now: float | None = None) -> dict | None:
    """``{"last_embed_at", "age_s", "threshold_days", "old", "this_machine"}``, or
    ``None`` when the project was never embedded or does not embed docs.

    A linked worktree shares its main checkout's collections, so the newer of the two
    counts. ``cfg`` may be the merged config or the raw YAML (default: read it).
    With no run recorded, the newest sidecar ``indexed_at`` is used and
    ``this_machine`` is false: committed or imported sidecars may come from another one.
    """
    now = time.time() if now is None else now
    if cfg is None:
        import yaml
        try:
            cfg = yaml.safe_load((Path(repo_root) / ".carta" / "config.yaml").read_text())
        except Exception:
            cfg = None
        cfg = cfg if isinstance(cfg, dict) else {}
    modules = cfg.get("modules")
    if isinstance(modules, dict) and modules.get("doc_embed", True) is False:
        return None
    days = _number(cfg, "index_stale_days", DEFAULT_STALE_DAYS)

    def old(t: float | None) -> bool:
        return t is None or (days > 0 and now - t > days * 86400)

    roots = [repo_root]
    last = last_run(repo_root, now=now)
    if old(last):                       # only then is the git call worth it
        from carta.sessions.project import main_checkout
        main = main_checkout(repo_root)
        if os.path.realpath(main) != os.path.realpath(repo_root):
            roots.append(main)
            last = max((t for t in (last, last_run(main, now=now)) if t is not None),
                       default=None)
    stamped = last is not None
    if not stamped:
        last = max((t for t in (newest_indexed_at(r, now=now) for r in roots)
                    if t is not None), default=None)
    if last is None:
        return None
    return {"last_embed_at": last, "age_s": now - last, "threshold_days": days,
            "old": old(last), "this_machine": stamped}


def age_text(age: dict) -> str:
    """``last embed 93 days ago on this machine (threshold 14)``. Stamps are per
    machine, so another one may have embedded into a shared Qdrant since."""
    n = int(age["age_s"] // 86400)
    return (f"last embed {n} day{'s' if n != 1 else ''} ago "
            f"{'on this machine ' if age.get('this_machine') else ''}"
            f"(threshold {age['threshold_days']:g})")


def run_if_due(repo_root: Path, cfg: dict, lock_path: Path) -> int:
    """Body of ``carta embed --if-due``; returns the exit code.

    Prints nothing on stdout and exits 0 when it is not due, nothing changed, another
    embed holds the lock, this machine has not approved the config's servers
    (``carta.trust``), or the run worked. Warnings and failures go to stderr, so
    cron mails only when something needs attention. A run in which nothing got through
    is not stamped, so the next tick retries.
    """
    import contextlib
    import io
    import sys
    import warnings

    from carta import trust
    from carta.embed.lock import EmbedLockHeld, embed_lock

    if trust.problems(cfg):
        return 0        # not approved here: `carta status`, `doctor` and the hooks say so
    trust.claim(cfg)
    if not is_due(repo_root, cfg):
        return 0
    try:
        with embed_lock(lock_path):
            # Again under the lock: a run that just finished has stamped by now.
            if not is_due(repo_root, cfg):
                return 0
            if not has_work(repo_root, cfg):
                record_run(repo_root)
                return 0
            with warnings.catch_warnings():     # newer PyMuPDF warns on `import fitz`
                warnings.filterwarnings("ignore", category=FutureWarning, module="fitz")
                from carta.embed.orchestrator import run_embed
            with contextlib.redirect_stdout(io.StringIO()):
                summary = run_embed(repo_root, cfg, verbose=False)
    except EmbedLockHeld:
        return 0
    bad = {k: len(summary.get(k) or []) for k in ("errors", "failed", "partial", "timed_out")}
    if any(bad.values()):
        print("carta embed --if-due: " + ", ".join(
            f"{n} {k.replace('_', ' ')}" for k, n in bad.items() if n)
            + f" in {repo_root}; `carta embed` retries them.", file=sys.stderr, flush=True)
        return 1
    return 0
