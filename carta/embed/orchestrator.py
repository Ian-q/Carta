"""``run_embed`` and ``run_embed_file``: the embed run around the per-file embed.

Preflight, sidecar migration and healing, auto-induction, pending and
changed-file discovery, the per-file watchdog thread with its bounded cancel
grace, sidecar stamping, the summary, and the stale and visual-queue notices.
"""

import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from carta.config import collection_name, find_config
from carta.embed import schedule
from carta.embed.cancel import EmbedCancelled
from carta.embed.containment import (
    OutsideRepoError, SourceGuard, UnsafeWriteError, docs_root_problem, write_problem,
)
from carta.embed.discovery import (
    _iter_inductable_files, detect_orphaned_sidecars, discover_pending_files, is_lfs_pointer,
)
from carta.embed.embed import (
    HybridUnavailableError, dense_only_allowed, ensure_collection, UPSERT_CLIENT_TIMEOUT_S,
)
from carta.embed.file_embed import _embed_one_file
from carta.embed.induct import (
    generate_sidecar_stub, read_sidecar, safe_slug, sidecar_path, write_sidecar,
)
from carta.embed.lifecycle import needs_rehash, compute_file_hash, check_stale_alert
from carta.embed.perf import (
    _build_perf_context, _resolve_perf_log_path, _summarize_vision_strategies,
    _write_perf_log_entry,
)
from carta.embed.sidecar_io import SidecarUnreadable
from carta.embed.sidecar_updates import (
    _backfill_file_hashes, _flag_previous_generation, _heal_sidecar_current_paths,
    _migrate_sidecar_names, _reembed_lifecycle_updates, _update_sidecar, _warn_junk_sidecars,
    migrate_sidecars,
)
from carta.embed.sidecar_walk import iter_sidecar_files
from carta.embed.staleness import REPICKABLE_STATUSES, REEMBED_KINDS, scan_staleness
from carta.embed.status import StatusWriter
from carta.embed.visual_queue import queue_summary, format_summary_line
from carta.hook import down_cache
from carta.qdrant import make_client


# Maximum seconds to allow a single file's embed processing to run
FILE_TIMEOUT_S = 300


def run_embed_file(path: Path, cfg: dict, force: bool = False, verbose: bool = False,
                   progress=None, *, typed: bool = False) -> dict:
    """Embed a single specified file. Returns status dict.

    Args:
        path: absolute or repo-relative path to the file.
        cfg: carta config dict.
        force: if True, re-embed even if file mtime is unchanged.
        verbose: if True, print progress to stdout.
        typed: a person named this file on the command line, so it may be in
            excluded_paths or of another type. Only the CLI sets it.

    Returns:
        {"status": "ok", "chunks": int} on success.
        {"status": "skipped", "reason": str} when file is already current.

    Raises:
        FileNotFoundError: if path does not exist.
        OutsideRepoError: if path is not a source of this repository (SourceGuard).
        RuntimeError: if Qdrant is unreachable.
    """
    # Resolve repo root from find_config
    cfg_path = find_config()
    repo_root = cfg_path.parent.parent

    guard = SourceGuard(repo_root, cfg)
    why = None
    file_path = Path(path)
    if file_path.is_absolute() and ".." in file_path.parts:
        # Typed by the user: name the file the filesystem means.
        file_path = file_path.parent.resolve() / file_path.name
    if not file_path.is_absolute():
        named = repo_root / file_path
        file_path = named.resolve()
        if ".." not in named.relative_to(repo_root).parts:
            why = guard.problem(named, typed=typed)  # before the link's name is lost
        if not why and not file_path.is_relative_to(repo_root) and ".." not in Path(path).parts:
            # Below a symlinked docs folder: keep the name inside the repository.
            file_path = Path(os.path.abspath(named))

    why = why or guard.problem(file_path, typed=typed)
    if why:
        raise OutsideRepoError(f"Not embedded: {path}: {why}")

    if not file_path.exists():
        raise FileNotFoundError(f"Path does not exist: {path}")

    sc_path = sidecar_path(file_path, repo_root)

    # Generate sidecar if it doesn't exist
    if not sc_path.exists():
        stub = generate_sidecar_stub(file_path, repo_root, cfg)
        write_sidecar(file_path, stub, repo_root)

    # Read sidecar for file_info
    sidecar_data = read_sidecar(sc_path) or {}
    # The file was named by the caller, so its own path counts, not the sidecar's.
    rel = file_path.relative_to(repo_root)
    sidecar_data["current_path"] = str(rel)
    sidecar_data["slug"] = safe_slug(sidecar_data.get("slug", file_path.stem), rel)
    for key in ("doc_type", "status"):
        if not isinstance(sidecar_data.get(key), str):
            sidecar_data.pop(key, None)

    # A re-pickable status means the last attempt did not finish (#96): stamps
    # left from an EARLIER successful embed must not let the fast paths below
    # report it "already embedded". Treat it like a forced re-embed.
    repickable = sidecar_data.get("status") in REPICKABLE_STATUSES

    # Mtime fast-path: skip hash computation if mtime unchanged (unless force=True)
    if not force and not repickable and not needs_rehash(file_path, sidecar_data):
        return {"status": "skipped", "reason": "already embedded, file unchanged"}

    # Hash comparison: check if content has changed
    current_hash = compute_file_hash(file_path)
    old_hash = sidecar_data.get("file_hash")
    current_mtime = os.path.getmtime(str(file_path))

    if not force and not repickable and current_hash == old_hash and old_hash is not None:
        # Hash unchanged: just update mtime and fast-path fields
        _update_sidecar(sc_path, {
            "file_mtime": current_mtime,
            "last_hash_check_at": datetime.now(timezone.utc).isoformat(),
        })
        return {"status": "skipped", "reason": "already embedded, file hash unchanged"}

    # Hash changed: mark for re-embedding and update lifecycle fields
    now = datetime.now(timezone.utc)
    lifecycle_updates = _reembed_lifecycle_updates(
        file_path, sidecar_data, cfg, current_hash, now)
    new_generation = lifecycle_updates["generation"]

    # Stale-flagging the previous generation happens AFTER the embed step, and
    # only once replacement points exist (#96). Flagging first left every failure
    # path — an exception, extraction_failed, a missing-dependency `pending` —
    # with the old points marked stale and nothing written to replace them.

    # Proceed with re-embedding
    file_info = {
        "slug": sidecar_data["slug"],
        "doc_type": sidecar_data.get("doc_type", "unknown"),
        "sidecar_path": sc_path,
        "file_path": file_path,
        "generation": new_generation,
    }

    client = make_client(url=cfg["qdrant_url"], timeout=UPSERT_CLIENT_TIMEOUT_S)
    ensure_collection(client, collection_name(cfg, "doc"), allow_dense_only=dense_only_allowed(cfg))

    chunking = cfg.get("embed", {}).get("chunking", {})
    max_tokens = chunking.get("max_tokens", 400)
    overlap_fraction = chunking.get("overlap_fraction", 0.15)

    count, sidecar_updates = _embed_one_file(
        file_path, file_info, cfg, client, repo_root, max_tokens, overlap_fraction, verbose, progress
    )
    # A "pending" return means extraction was skipped (missing optional
    # dependency): stamp NO lifecycle fields — a hash/mtime stamp here would
    # let the mtime fast-path treat the file as already embedded and never
    # re-pick it on this surface once the dependency is installed.
    if sidecar_updates.get("status") == "pending":
        _update_sidecar(sc_path, {"status": "pending"})
        return {"status": "skipped", "reason": "extraction skipped — optional dependency missing"}
    # Replacement points now exist: flag whatever older generation survives
    # (a complete upsert already deleted it; a partial one keeps it on purpose).
    _flag_previous_generation(client, cfg, sidecar_data, count, now,
                              new_generation, file_path.name)
    # Merge lifecycle updates with embedding updates.
    # lifecycle_updates must NOT clobber the status _embed_one_file chose ("embedded"
    # or "extraction_failed") — apply lifecycle fields first, then let embed results win.
    merged = {**lifecycle_updates, **sidecar_updates}
    merged.setdefault("status", "embedded")   # belt-and-braces: _embed_one_file always sets it
    merged["stale_as_of"] = None              # re-embed completed — no longer stale
    merged.pop("_vision_events", None)        # temp key — never written to sidecar
    _update_sidecar(sc_path, merged)
    return {"status": "ok", "chunks": count}


def _embed_worker(holder: dict, *args) -> None:
    """Thread body for one file: run ``_embed_one_file(*args)`` into ``holder``.

    ``holder`` is this file's own dict, bound when the thread is created. A
    cancel (``EmbedCancelled``) is recorded as ``"cancelled"``, apart from
    real errors, so a cancelled file is never reported as an error.
    """
    try:
        holder["value"] = _embed_one_file(*args)
    except EmbedCancelled:
        holder["cancelled"] = True
    except BaseException as exc:
        holder["error"] = exc


# Added to UPSERT_CLIENT_TIMEOUT_S for the floor on the cancel grace: room for
# the backoff sleep and thread scheduling around one in-flight request.
CANCEL_GRACE_MARGIN_S = 5.0


def _cancel_grace_s(cfg: dict) -> float:
    """Seconds to wait, after the last timeout, for abandoned workers to stop.

    Once a worker's cancel event is set it sends no new Qdrant request: every
    upsert, delete (each retry attempt included) and collection create checks
    the event first. The only write that can still land is a request whose
    check passed just before the watchdog fired, and that request is bounded
    by the client timeout ``UPSERT_CLIENT_TIMEOUT_S``. So the grace is never
    less than that plus ``CANCEL_GRACE_MARGIN_S``; ``embed.cancel_grace_s`` can
    only lengthen it. Default: twice the client timeout. A worker still inside
    an Ollama/vision call is not writing; its next cancel check stops it.
    """
    floor = UPSERT_CLIENT_TIMEOUT_S + CANCEL_GRACE_MARGIN_S
    grace = cfg.get("embed", {}).get("cancel_grace_s")
    if grace is None:
        grace = 2.0 * UPSERT_CLIENT_TIMEOUT_S
    return max(floor, float(grace))


def _join_abandoned_workers(abandoned: list, grace_s: float) -> list[str]:
    """Wait, up to one shared deadline, for every timed-out worker to stop.

    ``abandoned`` holds ``(thread, name, cancelled_at)``. The deadline is
    ``grace_s`` after the LAST cancel, so each worker gets at least the grace
    from its own cancel and the whole wait is bounded (#181). Returns the names
    of workers still alive at the deadline: they are cancelled, so they make no
    new Qdrant or sidecar write, but they may still be blocked in a call.
    """
    if not abandoned:
        return []
    deadline = max(cancelled_at for _, _, cancelled_at in abandoned) + grace_s
    still_running: list[str] = []
    for worker, name, _ in abandoned:
        if worker.is_alive():
            print(f"  waiting for timed-out embed of {name} to stop...",
                  file=sys.stderr, flush=True)
        worker.join(timeout=max(0.0, deadline - time.monotonic()))
        if worker.is_alive():
            still_running.append(name)
            print(f"  WARNING: timed-out embed of {name} is still running after "
                  f"{grace_s:.0f}s; it is cancelled and will make no further writes",
                  file=sys.stderr, flush=True)
    return still_running


def run_embed(repo_root: Path, cfg: dict, verbose: bool = False, progress=None,
              stale_only: bool = False) -> dict:
    """Run the embed pipeline on all pending and changed files under repo_root.

    Pending files (re-pickable sidecars) are embedded; files whose content
    changed since they were embedded (``scan_staleness``, REEMBED_KINDS) are re-embedded
    as a new generation, the previous one stale-flagged — the same lifecycle as
    ``run_embed_file``. Hashless sidecars whose file is untouched since embed get
    their ``file_hash`` backfilled without a re-embed (#152).

    stale_only=True skips pending files (MCP ``carta_embed(scope='stale')``).

    Args:
        repo_root: root directory to scan for .embed-meta.yaml sidecars.
        cfg: carta config dict.
        verbose: if True, print progress to stdout. If False, stdout is silent.

    Returns:
        {"embedded": int, "skipped": int, "extraction_failed": int,
         "no_text_content": int, "reembedded": int, "hashes_backfilled": int,
         "failed": list[str], "partial": list[str],
         "errors": list[str], "timed_out": list[str], "still_running": list[str]}

    "still_running" names timed-out files whose worker had not stopped by the
    bounded cancel grace (``_cancel_grace_s``); they are cancelled and make no
    further writes, but may still be blocked in an Ollama/vision call.

    "failed"/"partial" hold the names of files whose chunks did not fully persist
    (transient Ollama/Qdrant errors). Their sidecars keep a re-pickable status so
    discover_pending_files retries them on the next run — they are never counted
    as "embedded".
    """
    summary: dict = {"embedded": 0, "skipped": 0, "extraction_failed": 0,
                     "no_text_content": 0, "reembedded": 0, "hashes_backfilled": 0,
                     "failed": [], "partial": [], "errors": [], "timed_out": [],
                     "still_running": []}

    # The config is usually committed, so docs_root comes from the repository: it must
    # not make this command index (and upload) files elsewhere on the machine. A
    # docs/ folder that is itself a symlink is accepted: the path is inside the repo.
    docs_root = str(cfg.get("docs_root") or "docs/")
    why = docs_root_problem(repo_root, docs_root)
    if why:
        err = f"carta embed: ERROR — {why}. Fix docs_root in .carta/config.yaml."
        print(err, file=sys.stderr, flush=True)
        summary["errors"].append(err)
        return summary

    why = write_problem(repo_root, ".carta/sidecars", cfg)
    if why:
        err = f"carta embed: ERROR — {why}. Remove the link."
        print(err, file=sys.stderr, flush=True)
        summary["errors"].append(err)
        return summary

    # Migrate any co-located sidecars from old format to .carta/sidecars/
    # (fenced: never enters worktrees, nested repos or excluded paths).
    migrate_sidecars(repo_root, verbose=verbose, cfg=cfg)
    _migrate_sidecar_names(repo_root, verbose=verbose)
    _warn_junk_sidecars(repo_root)

    # Pre-flight: check Qdrant reachability with a short timeout
    if verbose:
        print("carta embed: checking Qdrant connectivity...", flush=True)
    try:
        make_client(url=cfg["qdrant_url"], timeout=5).get_collections()
        down_cache.clear(down_cache.QDRANT, cfg["qdrant_url"])
    except Exception as e:
        err = (
            f"carta embed: ERROR — Qdrant is not reachable at {cfg['qdrant_url']}.\n"
            f"  Is Docker running? Start it and try again.\n"
            f"  Detail: {e}"
        )
        print(err, file=sys.stderr, flush=True)
        summary["errors"].append(err)
        return summary

    # Working client for the embed loop: a longer timeout than the fail-fast
    # preflight above so bulk dense+sparse upserts don't spuriously time out
    # (and silently drop a batch) when Qdrant is briefly busy under a large re-embed.
    client = make_client(url=cfg["qdrant_url"], timeout=UPSERT_CLIENT_TIMEOUT_S)

    coll_name = collection_name(cfg, "doc")
    try:
        ensure_collection(client, coll_name, allow_dense_only=dense_only_allowed(cfg))
    except HybridUnavailableError as e:
        err = f"carta embed: ERROR — {e}"
        print(err, file=sys.stderr, flush=True)
        summary["errors"].append(err)
        return summary

    # Heal sidecars missing current_path before processing
    _heal_sidecar_current_paths(repo_root, verbose=verbose)

    # Warn about sidecars whose source files no longer exist
    for orphan in detect_orphaned_sidecars(repo_root, cfg):
        orphan_data = read_sidecar(orphan) or {}
        print(
            f"Warning: orphaned sidecar (source not found): {orphan.relative_to(repo_root)}\n"
            f"  → source was: {orphan_data.get('current_path', 'unknown')}\n"
            f"  Run 'carta audit' for full orphan report.",
            file=sys.stderr, flush=True,
        )

    # Auto-induct any supported files that lack a sidecar (e.g. after sidecar deletion).
    # Extension matching is case-insensitive so uppercase .PDF is inducted like .pdf.
    docs_root_path = repo_root / os.path.normpath(docs_root)
    guard = SourceGuard(repo_root, cfg)
    if docs_root_path.is_dir():
        for file_path in _iter_inductable_files(
                docs_root_path, repo_root=repo_root,
                excluded_paths=cfg.get("excluded_paths", [])):
            sc_path = sidecar_path(file_path, repo_root)
            if not sc_path.exists() and guard.source(file_path.relative_to(repo_root)):
                stub = generate_sidecar_stub(file_path, repo_root, cfg)
                try:
                    write_sidecar(file_path, stub, repo_root)
                except UnsafeWriteError as e:
                    print(f"Warning: {file_path.relative_to(repo_root)} not embedded. {e}",
                          file=sys.stderr, flush=True)
                    continue
                if verbose:
                    print(f"  inducted: {file_path.relative_to(repo_root)}", flush=True)

    chunking = cfg.get("embed", {}).get("chunking", {})
    max_tokens = chunking.get("max_tokens", 400)
    overlap_fraction = chunking.get("overlap_fraction", 0.15)
    file_timeout_s = cfg.get("embed", {}).get("file_timeout_s", FILE_TIMEOUT_S)

    perf_log_path = _resolve_perf_log_path(repo_root)
    perf_context = _build_perf_context(cfg)

    status = StatusWriter(
        repo_root, enabled=cfg.get("embed", {}).get("status_file", True)
    )

    pending = [] if stale_only else discover_pending_files(repo_root, cfg)
    pending_sidecars = {fi["sidecar_path"] for fi in pending}

    # Changed-since-embed files (#152). One hashing walk serves both the
    # backfill and the re-embed list; pending files are never double-listed.
    staleness = scan_staleness(repo_root, cfg)
    summary["hashes_backfilled"] = _backfill_file_hashes(repo_root, staleness)
    changed = [
        {**e.data, "sidecar_path": e.sidecar_path, "file_path": e.source, "_reembed": True}
        for e in staleness
        if e.kind in REEMBED_KINDS and e.sidecar_path not in pending_sidecars
    ]
    work = pending + changed
    total = len(work)
    if progress is not None:
        progress.set_total(total)
    if verbose:
        print(f"carta embed: {len(pending)} file(s) pending, "
              f"{len(changed)} changed since embedded.", flush=True)
        if summary["hashes_backfilled"]:
            print(f"carta embed: backfilled file_hash on "
                  f"{summary['hashes_backfilled']} unchanged sidecar(s).", flush=True)
    status.start(total)
    still_stale = len(changed)
    # Workers abandoned on timeout. Python cannot kill a thread: each one stops at
    # its next cancel check. They are joined before run_embed returns, so the
    # caller's embed lock stays held while a write may still be in flight (#181)
    # — the MCP server is long-lived, so "the daemon dies at exit" does not cover
    # it. The join is bounded by one shared deadline (_cancel_grace_s): a worker
    # blocked in a hung call is reported, not waited on forever.
    abandoned: list[tuple[threading.Thread, str, float]] = []

    try:
        for idx, file_info in enumerate(work, start=1):
            file_path: Path = file_info["file_path"]
            sc_path: Path = file_info["sidecar_path"]
            rel_file = str(file_path.relative_to(repo_root)) if file_path.is_relative_to(repo_root) else str(file_path)

            status.file_start(idx, file_path.name)

            # LFS guard
            if is_lfs_pointer(file_path):
                if progress:
                    progress.file(idx, file_path.name)
                    progress.skip("LFS pointer")
                elif verbose:
                    print(f"  [{idx}/{total}] SKIP (LFS pointer): {file_path.name}", flush=True)
                summary["skipped"] += 1
                _write_perf_log_entry(perf_log_path, {
                    **perf_context, "file": rel_file, "status": "skip",
                    "skip_reason": "lfs_pointer", "chunks": 0, "elapsed_s": 0.0,
                })
                status.file_done(skipped=1)
                continue

            if progress:
                progress.file(idx, file_path.name)
            elif verbose:
                verb = "Re-embedding (changed)" if file_info.get("_reembed") else "Embedding"
                print(f"  [{idx}/{total}] {verb}: {file_path.name} ...", flush=True)
            t0 = time.monotonic()

            # Hash the content BEFORE extraction: if the file is edited while it
            # embeds, the stamped hash is the old one and the next run sees the
            # change. The batch path used to stamp no hash at all (#152).
            try:
                pre_hash = compute_file_hash(file_path)
            except OSError:
                pre_hash = None
            reembed_now = datetime.now(timezone.utc)
            lifecycle_updates: dict = {}
            if file_info.get("_reembed") and pre_hash:
                lifecycle_updates = _reembed_lifecycle_updates(
                    file_path, file_info, cfg, pre_hash, reembed_now)
                file_info = {**file_info, "generation": lifecycle_updates["generation"]}

            # Per-file watchdog: a daemon thread runs the work; main thread waits
            # up to file_timeout_s. Daemon thread dies cleanly at interpreter exit,
            # avoiding the "cannot schedule new futures after interpreter shutdown"
            # races a ThreadPoolExecutor-based watchdog left behind on timeout.
            # Per-file state is passed to the thread, never closed over: the loop
            # rebinds these names for the next file, and a worker abandoned on
            # timeout that finishes late must write only into its OWN holder.
            cancel_event = threading.Event()
            result_holder: dict = {}

            worker = threading.Thread(
                target=_embed_worker,
                args=(result_holder, file_path, file_info, cfg, client, repo_root,
                      max_tokens, overlap_fraction, verbose, progress, cancel_event),
                daemon=True, name=f"carta-embed-{file_path.name}",
            )
            worker.start()
            # file_timeout_s <= 0 means UNBOUNDED (matches visual_timeout_s "0 =
            # unbounded"). A literal join(0) returns instantly and flags every file
            # as TIMEOUT — embedding nothing while still exiting 0 (audit CA-3).
            join_timeout = file_timeout_s if (file_timeout_s and file_timeout_s > 0) else None
            worker.join(timeout=join_timeout)
            elapsed = time.monotonic() - t0

            if worker.is_alive() or "cancelled" in result_holder:
                # Timeout — signal cancel and move on to the next file. The worker
                # stops at its next cancel check (between stages, before every
                # Qdrant write); it is joined before run_embed returns.
                cancel_event.set()
                abandoned.append((worker, file_path.name, time.monotonic()))
                if progress:
                    progress.skip(f"timeout after {file_timeout_s}s")
                elif verbose:
                    print(
                        f"  [{idx}/{total}] TIMEOUT: {file_path.name} exceeded {file_timeout_s}s -- skipping",
                        flush=True,
                    )
                print(
                    f"  TIMEOUT: {file_path.name} exceeded {file_timeout_s}s",
                    file=sys.stderr, flush=True,
                )
                summary["skipped"] += 1
                summary["timed_out"].append(file_path.name)
                _write_perf_log_entry(perf_log_path, {
                    **perf_context, "file": rel_file, "status": "timeout",
                    "chunks": 0, "elapsed_s": round(elapsed, 2),
                    "timeout_s": file_timeout_s,
                })
                status.file_done(skipped=1)
            elif "error" in result_holder:
                exc = result_holder["error"]
                if progress:
                    progress.error(str(exc))
                print(
                    f"  [{idx}/{total}] ERROR: {file_path.name} ({elapsed:.1f}s): {exc}",
                    file=sys.stderr, flush=True,
                )
                summary["errors"].append(f"Error processing {file_path.name}: {exc}")
                _write_perf_log_entry(perf_log_path, {
                    **perf_context, "file": rel_file, "status": "error",
                    "chunks": 0, "elapsed_s": round(elapsed, 2),
                    "error": str(exc)[:200],
                })
                status.file_done(errors=1)
            else:
                count, sidecar_updates = result_holder["value"]
                vision_events = sidecar_updates.pop("_vision_events", [])
                # A "pending" return (missing optional dependency) stamps no
                # lifecycle fields — a fresh hash would hide the file from both
                # pending and changed discovery once the dependency is installed.
                if sidecar_updates.get("status") != "pending" and pre_hash:
                    if lifecycle_updates:
                        _flag_previous_generation(
                            client, cfg, file_info, count, reembed_now,
                            lifecycle_updates["generation"], file_path.name)
                        sidecar_updates = {**lifecycle_updates, **sidecar_updates,
                                           "stale_as_of": None}
                    else:
                        sidecar_updates = {
                            "file_hash": pre_hash,
                            "last_hash_check_at": reembed_now.isoformat(),
                            **sidecar_updates,
                        }
                try:
                    _update_sidecar(sc_path, sidecar_updates)
                except SidecarUnreadable as exc:
                    # The points are written but the sidecar cannot be stamped
                    # without wiping it (#182): report the file, count it as an
                    # error, and leave the sidecar for the operator to fix.
                    if progress:
                        progress.error(str(exc))
                    print(f"  [{idx}/{total}] ERROR: {exc}", file=sys.stderr, flush=True)
                    summary["errors"].append(str(exc))
                    _write_perf_log_entry(perf_log_path, {
                        **perf_context, "file": rel_file, "status": "error",
                        "chunks": count, "elapsed_s": round(elapsed, 2),
                        "error": str(exc)[:200],
                    })
                    status.file_done(errors=1)
                    continue
                if progress:
                    progress.done(chunks=count, elapsed=elapsed)
                    if vision_events:
                        progress.vision_done(vision_events)
                elif verbose:
                    print(f"  [{idx}/{total}] OK: {file_path.name} — {count} chunk(s) in {elapsed:.1f}s", flush=True)
                st = sidecar_updates.get("status")
                if st == "embed_failed":
                    summary["failed"].append(file_path.name)
                    perf_status = "failed"
                    status.file_done(errors=1)
                elif st == "partial":
                    summary["partial"].append(file_path.name)
                    perf_status = "partial"
                    status.file_done(errors=1)
                elif st in ("extraction_failed", "no_text_content"):
                    summary[st] += 1
                    perf_status = "ok"
                    status.file_done(embedded=1, chunks=count)
                elif st == "pending":
                    # spreadsheet skipped for a missing optional dependency —
                    # stays re-pickable, count as skipped
                    summary["skipped"] += 1
                    perf_status = "skip"
                    status.file_done(skipped=1)
                else:
                    summary["embedded"] += 1
                    if file_info.get("_reembed"):
                        summary["reembedded"] += 1
                    perf_status = "ok"
                    status.file_done(embedded=1, chunks=count)
                if file_info.get("_reembed") and st not in ("embed_failed", "partial", "pending"):
                    still_stale -= 1  # the file's current content is now indexed
                _write_perf_log_entry(perf_log_path, {
                    **perf_context, "file": rel_file, "status": perf_status,
                    "chunks": count, "elapsed_s": round(elapsed, 2),
                    "vision_strategies": _summarize_vision_strategies(vision_events),
                })
    except BaseException:
        status.finish("failed")
        raise
    finally:
        summary["still_running"] = _join_abandoned_workers(
            abandoned, _cancel_grace_s(cfg))

    # Emit stale alert after embed loop: changed files this run did not manage
    # to re-embed (timeouts, errors, partial upserts). Counted, not re-hashed.
    stale_count = still_stale
    total_count = summary["embedded"] + summary["skipped"] + stale_count
    threshold = cfg.get("embed", {}).get("stale_alert_threshold", 0.30)
    alert_msg = check_stale_alert(stale_count, total_count, threshold)
    if alert_msg:
        print(alert_msg, flush=True)

    # Emit visual-queue nudge: scan all sidecars for pending visual pages (pass-1 → pass-2)
    all_sidecar_dicts = []
    sidecars_root = repo_root / ".carta" / "sidecars"
    if sidecars_root.exists():
        for sc_path in iter_sidecar_files(repo_root):
            data = read_sidecar(sc_path)
            if data is not None:
                all_sidecar_dicts.append(data)
    vq_summary = queue_summary(all_sidecar_dicts)
    vq_line = format_summary_line(vq_summary)
    if vq_line:
        print(vq_line, flush=True)
    summary["visual_queue"] = vq_summary

    if not stale_only and schedule.completed(summary):
        schedule.record_run(repo_root)  # read by --if-due, carta status, the brief (#194)
    status.finish("done")
    return summary
