import argparse
import atexit
import os
import shutil
import signal
import sys
from pathlib import Path
from typing import Optional

from carta import __version__
from carta.config import find_config


def _detect_ram_gb():
    """Best-effort total system RAM in GB. POSIX-only (Linux/macOS); None elsewhere."""
    try:
        if (hasattr(os, "sysconf")
                and "SC_PAGE_SIZE" in os.sysconf_names
                and "SC_PHYS_PAGES" in os.sysconf_names):
            return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / (1024 ** 3)
    except (ValueError, OSError):
        pass
    return None


def _recommend_vision_workers(ram_gb: float) -> int:
    """Heuristic: parallel qwen3-vl:8b slots that fit without thrashing.

    Reserves ~17 GB (≈8 GB OS + ≈9 GB OCR model resident) and assumes each
    additional vision-model parallel slot needs ~8 GB. Capped at 4 to keep
    the Ollama server from saturating regardless of RAM.
    """
    available = ram_gb - 17.0
    if available <= 0:
        return 1
    return max(1, min(4, int(available / 8.0)))


def _maybe_tune_workers(cfg: dict, skip: bool) -> dict:
    """Prompt to use RAM-recommended vision_workers if config differs.

    Quiet no-op when skipping, non-TTY, RAM detection fails, or already at
    the recommended value. Mutates cfg in-place for the current run only;
    does not write back to .carta/config.yaml.
    """
    if skip or os.environ.get("CARTA_NO_TUNE") == "1":
        return cfg
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return cfg
    ram_gb = _detect_ram_gb()
    if ram_gb is None:
        return cfg
    embed_cfg = cfg.setdefault("embed", {})
    current = int(embed_cfg.get("vision_workers", 4))
    recommended = _recommend_vision_workers(ram_gb)
    if current == recommended:
        return cfg

    print(
        f"\n  Detected {ram_gb:.0f} GB RAM. Recommended vision_workers={recommended} "
        f"(config has {current}).",
        flush=True,
    )
    sys.stdout.write(f"  Use {recommended} for this run? [Y/n] ")
    sys.stdout.flush()
    try:
        response = input().strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return cfg
    if response in ("", "y", "yes"):
        embed_cfg["vision_workers"] = recommended
        print(f"  → Using vision_workers={recommended}\n", flush=True)
    else:
        print(f"  → Keeping vision_workers={current}\n", flush=True)
    return cfg


# Commands that cannot do their job without a server; the others that may contact one
# carry on without it.
_NEEDS_SERVER = ("embed", "search", "focus", "audit", "eval", "remember", "export", "recall")


def _trust_gate(args) -> None:
    """Before a typed command contacts a server its config names on another machine, ask
    whether this machine trusts it (``carta.trust``). Exits when a command that needs one
    may not use it. ``carta.backend`` refuses the request whatever happens here."""
    cmd = args.command
    action = getattr(args, f"{cmd.replace('-', '_')}_action", None)
    fatal = cmd in _NEEDS_SERVER
    prompt = True
    if cmd == "embed" and getattr(args, "if_due", False):
        return                                  # a scheduler runs it: never asks
    if cmd == "import":
        if args.qdrant_url:
            return      # cmd_import asks about that server, run_import whose name it is
        fatal = True
    elif cmd == "sessions":
        if (action not in ("index", "import-claude-mem") or args.dry_run
                or getattr(args, "approved_endpoints", None)):
            return                              # approve asks itself; the rest are hooks
        fatal = True
    elif cmd == "hook":
        if action != "explain":
            return                              # `check` runs from a git hook
        fatal = True
    elif cmd == "claude-md":
        if action == "record":
            return
    elif cmd == "doctor":
        prompt = not (args.json or args.yes or args.fix)
    elif cmd not in ("scan", "status", *_NEEDS_SERVER):
        return
    from carta import trust
    from carta.config import load_config
    try:
        cfg = load_config(find_config())
    except Exception:
        return                                  # the command reports it (or needs none)
    if cmd in ("doctor", "status"):
        # Both report an untrusted server themselves; only a terminal is worth asking.
        if prompt and trust.interactive() and not getattr(args, "json", False):
            trust.gate(cfg if cmd == "doctor" or args.check else None, fatal=False)
        else:
            trust.gate(None)                    # CARTA_TRUSTED_ORIGINS only
        return
    trust.gate(cfg, fatal=fatal)


def _notify_if_update(cfg_path=None, cfg=None):
    """Call maybe_notify if we have a config context. Silently skips on error."""
    try:
        from carta.update.checker import maybe_notify
        carta_dir = cfg_path.parent if cfg_path else None
        maybe_notify(carta_dir, cfg or {})
    except Exception:
        pass


# The single-writer embed lock lives in carta.embed.lock so the CLI and the MCP
# carta_embed tool share one lock per project — exactly one writer per project so
# concurrent runs cannot delete each other's just-written points (audit CA-2/5/12).


def cmd_scan(args):
    from carta.config import load_config
    from carta.scanner.scanner import run_scan
    from carta.ui import Progress
    cfg_path = find_config()
    cfg = load_config(cfg_path)
    if not cfg["modules"].get("doc_audit"):
        print("doc_audit module is disabled in config.", file=sys.stderr)
        sys.exit(1)
    output_path = cfg_path.parent / "scan-results.json"
    with Progress() as progress:
        results = run_scan(
            cfg_path.parent.parent, cfg,
            output_path=output_path,
            verbose=False,
            progress=progress,
        )
    issue_count = len(results["issues"])
    print(f"Results at {output_path}")
    suggestions = results.get("related_suggestions") or []
    if suggestions:
        print()
        print("\U0001f4ce Suggested related: links (similarity \u2265 0.85):")
        for s in suggestions:
            print(f"  {s['doc']}: {s['suggested']} ({s['score']:.2f})")
    _notify_if_update(cfg_path, cfg)

def _cmd_embed_if_due(args):
    """``carta embed --if-due`` (#194): before the pipeline imports, so "not yet" is
    fast."""
    from carta.config import load_config
    from carta.embed.schedule import run_if_due

    if args.files or args.visual or args.repair or args.retry_failed:
        print("Error: --if-due takes no files and does not combine with --visual, "
              "--retry-failed or --repair.", file=sys.stderr)
        sys.exit(2)
    cfg_path = find_config()
    cfg = load_config(cfg_path)
    if not cfg["modules"].get("doc_embed"):
        print("doc_embed module is disabled in config.", file=sys.stderr)
        sys.exit(1)
    if args.timeout is not None:
        cfg["embed"]["file_timeout_s"] = args.timeout
    try:  # as `carta embed` does, so `carta status` lists a scheduler-only project
        from carta.registry import register_project
        register_project(cfg_path.parent.parent, cfg["project_name"], cfg.get("qdrant_url"))
    except Exception:
        pass
    sys.exit(run_if_due(cfg_path.parent.parent, cfg, cfg_path.parent / "embed.lock"))


def cmd_embed(args):
    # `is True`: rejects truthy MagicMocks in tests, as below.
    if getattr(args, "if_due", False) is True:
        _cmd_embed_if_due(args)
    from carta.config import load_config
    from carta.embed.orchestrator import run_embed, run_embed_file
    from carta.embed.lock import acquire as _acquire_embed_lock, EmbedLockHeld
    from carta.ui import Progress
    import time

    cfg_path = find_config()
    cfg = load_config(cfg_path)
    if not cfg["modules"].get("doc_embed"):
        print("doc_embed module is disabled in config.", file=sys.stderr)
        sys.exit(1)

    # Best-effort: record this project in the global registry for `carta status`.
    try:
        from carta.registry import register_project
        register_project(cfg_path.parent.parent, cfg["project_name"], cfg.get("qdrant_url"))
    except Exception:
        pass

    # --timeout overrides embed.file_timeout_s
    timeout_override = getattr(args, "timeout", None)
    if timeout_override is not None:
        cfg.setdefault("embed", {})["file_timeout_s"] = timeout_override

    # Single-writer lock for ALL mutating embed paths — full pipeline, --repair,
    # --visual, and targeted --files. Previously only the full-pipeline branch
    # locked, so a --repair / --visual / --files run (or a concurrent MCP
    # carta_embed) could race its cleanup-delete against another writer and drop
    # freshly-written points (audit CA-2/5/12).
    lock_path = cfg_path.parent / "embed.lock"
    try:
        _acquire_embed_lock(lock_path)
    except EmbedLockHeld as e:
        print(
            f"carta embed is already running (PID: {e.pid}). Wait for it to finish "
            f"or remove .carta/embed.lock if it is stale.",
            file=sys.stderr,
        )
        sys.exit(1)

    def _remove_lock():
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass

    atexit.register(_remove_lock)

    def _signal_handler(signum, frame):
        _remove_lock()
        sys.exit(128 + signum)

    for _sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(_sig, _signal_handler)

    # --repair: detect and fix corpus-integrity issues, then exit.
    # `is True` (not `if args.repair`) — rejects truthy MagicMocks in tests.
    if getattr(args, "repair", False) is True:
        from carta.embed.repair import run_repair
        repo_root = cfg_path.parent.parent
        summary = run_repair(repo_root, cfg, verbose=True)
        _notify_if_update(cfg_path, cfg)
        sys.exit(1 if summary["failed"] else 0)

    # --purge-orphans: delete the points of deleted documents (#221), after asking.
    if getattr(args, "purge_orphans", False) is True:
        from carta.embed.repair import purge_orphaned_points

        def _confirm_purge(n_files: int, n_points: int) -> bool:
            print("A checkout on another machine that shares this Qdrant may still have them.")
            if args.yes:
                return True
            if not sys.stdin.isatty():
                print("Nothing deleted: re-run with --yes to purge them.")
                return False
            return input(f"Delete {n_points} point(s) of {n_files} file(s)? [y/N] "
                         ).strip().lower() in ("y", "yes")

        asked = []
        summary = purge_orphaned_points(
            cfg_path.parent.parent, cfg,
            confirm=lambda f, p: asked.append(_confirm_purge(f, p)) or asked[-1],
            include_unverified=getattr(args, "include_unverified", False) is True)
        _notify_if_update(cfg_path, cfg)
        sys.exit(1 if summary["failed"] or asked == [False] else 0)

    # --visual: slow pass-2 drainer — OCR text + ColPali per pending page, then exit.
    # `is True` (not `if args.visual`) — rejects truthy MagicMocks in tests.
    if getattr(args, "visual", False) is True:
        from carta.embed.visual_drain import run_visual_embed
        repo_root = cfg_path.parent.parent
        retry_failed = getattr(args, "retry_failed", False) is True
        summary = run_visual_embed(repo_root, cfg, verbose=True, retry_failed=retry_failed,
                                   redo_repeated=getattr(args, "redo_repeated", False) is True,
                                   ocr_only=getattr(args, "ocr_only", False) is True)
        print(
            f"carta embed --visual: {summary['pages_embedded']} page(s) embedded, "
            f"{summary['pages_failed']} failed, across {summary['files']} file(s).",
            flush=True,
        )
        if summary.get("vectors_added"):
            print(f"  {summary['vectors_added']} page vector(s) added to pages drained "
                  f"earlier without ColPali.", flush=True)
        if summary.get("pages_left"):
            print(f"  {summary['pages_left']} page(s) that need the figure model were left "
                  f"pending; `carta embed --visual` does them.", flush=True)
        missing = summary.get("files_missing") or []
        if missing:
            print(
                f"  skipped {len(missing)} file(s) whose source is missing; "
                f"`carta doctor` lists their sidecars (its --fix quarantines them, "
                f"alongside its environment fixes).",
                flush=True,
            )
        timed_out = summary.get("pages_timed_out") or []
        if timed_out:
            print(
                f"  {len(timed_out)} page(s) timed out (embed.visual_timeout_s) and "
                f"stay pending for the next run.",
                flush=True,
            )
        n_degraded = summary.get("pages_degraded", 0)
        if n_degraded:
            print(
                f"  {n_degraded} page(s) kept text from a model call that never finished "
                f"properly; repeated endings were trimmed. `carta doctor` tells you when the "
                f"OCR model build is the cause. After fixing it, redo them with "
                f"`carta embed --visual --retry-failed`.",
                flush=True,
            )
        n_desc = summary.get("descriptions_failed", 0)
        if n_desc:
            print(
                f"  {n_desc} image description(s) failed on "
                f"{summary.get('pages_with_failed_descriptions', 0)} page(s); the pages "
                f"are recorded as visual_failed. Retry with "
                f"`carta embed --visual --retry-failed` (if the error says the request "
                f"exceeds the context size, raise embed.vision_num_ctx first).",
                flush=True,
            )
        _notify_if_update(cfg_path, cfg)
        sys.exit(1 if summary["pages_failed"] else 0)

    # Suggest a vision_workers value that fits this machine's RAM (interactive only).
    cfg = _maybe_tune_workers(cfg, skip=getattr(args, "no_tune", False))

    # Targeted embed: one or more specific files, no lock, no discovery scan.
    if getattr(args, "files", None):
        files = args.files
        embedded = 0
        errors = []

        with Progress(total=len(files)) as progress:
            for idx, file_arg in enumerate(files, start=1):
                file_path = Path(file_arg)
                progress.file(idx, file_path.name)
                t0 = time.monotonic()
                try:
                    result = run_embed_file(
                        file_path, cfg, force=True, progress=progress, typed=True)
                    elapsed = time.monotonic() - t0
                    progress.done(chunks=result.get("chunks", 0), elapsed=elapsed)
                    embedded += 1
                except FileNotFoundError as e:
                    progress.error(str(e))
                    errors.append(str(e))
                except Exception as e:
                    elapsed = time.monotonic() - t0
                    progress.error(str(e))
                    errors.append(f"{file_path.name}: {e}")

        progress.summary(embedded=embedded, skipped=0, errors=len(errors))
        _notify_if_update(cfg_path, cfg)
        sys.exit(1 if errors else 0)

    # Lock already acquired at the top of cmd_embed (covers all mutating branches).
    repo_root = cfg_path.parent.parent

    with Progress() as progress:
        summary = run_embed(repo_root, cfg, verbose=False, progress=progress)
    progress.summary(
        embedded=summary["embedded"],
        skipped=summary["skipped"],
        errors=len(summary["errors"]),
    )
    if summary.get("reembedded"):
        print(f"Re-embedded {summary['reembedded']} file(s) whose content changed "
              f"since they were last embedded.")
    if summary.get("hashes_backfilled"):
        print(f"Recorded file_hash for {summary['hashes_backfilled']} unchanged "
              f"file(s) embedded by an older carta (no re-embed needed).")
    failed_extractions = summary.get("extraction_failed", 0)
    if failed_extractions:
        print(
            f"\nWarning: {failed_extractions} file(s) yielded no extractable text "
            f"(scanned PDFs? OCR may be required) — flagged extraction_failed, "
            f"nothing embedded for them.",
            file=sys.stderr,
        )
    no_text = summary.get("no_text_content", 0)
    if no_text:
        print(
            f"\nNote: {no_text} spreadsheet file(s) contained no text-bearing cells "
            f"(numeric-only data is deliberately not indexed) — flagged no_text_content.",
            file=sys.stderr,
        )
    timed_out = summary.get("timed_out", [])
    if timed_out:
        current = cfg.get("embed", {}).get("file_timeout_s", 600)
        suggested = current * 2
        print(
            f"\nHint: {len(timed_out)} file(s) timed out at {current}s. "
            f"Re-run with --timeout {suggested} to give them more time.",
            file=sys.stderr,
        )
    failed = summary.get("failed", [])
    partial = summary.get("partial", [])
    if failed or partial:
        print(
            f"\nWarning: {len(failed)} file(s) failed to embed and {len(partial)} "
            f"only partially embedded (transient Ollama/Qdrant errors?). They were NOT "
            f"marked done — re-run `carta embed` to retry them.",
            file=sys.stderr,
        )
    _notify_if_update(cfg_path, cfg)
    # Exit non-zero on errors OR incomplete embeds so a bulk re-embed can never
    # report false-green when files silently failed/partially embedded.
    if summary["errors"] or failed or partial:
        sys.exit(1)

def cmd_search(args):
    from carta.config import load_config
    cfg_path = find_config()
    cfg = load_config(cfg_path)
    if not cfg["modules"].get("doc_search"):
        print("doc_search module is disabled in config.", file=sys.stderr)
        sys.exit(1)
    from carta.search.search import run_search
    query = " ".join(args.query)
    # Only pay for stage snapshots when --trace will actually read them.
    trace_stages = {} if getattr(args, "trace", None) else None
    try:
        results = run_search(query, cfg, verbose=True, trace_stages=trace_stages,
                             hypothetical=getattr(args, "hypothetical", None),
                             hyde_sparse=getattr(args, "hyde_sparse", None))
    except RuntimeError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    if getattr(args, "trace", None):
        from carta.search.trace import format_trace
        from carta.search.scoped import get_search_collections
        # Prefer the collections that actually answered over the ones config says
        # would be searched — a 404 or a not-ready visual collection is skipped.
        collections = (trace_stages or {}).get("collections_queried")
        if collections is None:
            collections = get_search_collections(cfg, "repo")
        print(format_trace(results, args.trace, query, collections,
                           stages=trace_stages))
        print()

    if not results:
        print(
            "No results found. If nothing is embedded yet, run `carta embed` first; "
            "otherwise try different wording."
        )
        _notify_if_update(cfg_path, cfg)
        return
    from carta.config import NOTE_DOC_TYPES
    for r in results:
        tag = f"[{r['doc_type']}] " if r.get("doc_type") in NOTE_DOC_TYPES else ""
        page = r.get("page")
        loc = f" p.{page}" if page is not None else ""
        heading = r.get("section_heading") or ""
        if heading:
            loc += f" §{heading}"
        caveat = ("  ⚠ OCR-diagram, unverified — `carta focus` for the page image"
                  if r.get("text_source") == "ocr_visual" else "")
        print(f"[{r['score']:.2f}] {tag}{r['source']}{loc} — {r['excerpt']}{caveat}")
        for p in r.get("passages") or []:
            # More of the same file (#153): the best chunk is not always the answer.
            ploc = f" p.{p['page']}" if p.get("page") is not None else ""
            if p.get("section_heading"):
                ploc += f" §{p['section_heading']}"
            print(f"    ↳{ploc} — {p.get('excerpt', '')}")

    hops = getattr(args, "hops", 0)
    if hops > 0:
        from carta.search.graph import build_related_graph, walk_hops
        repo_root = cfg_path.parent.parent
        docs_root_rel = cfg.get("docs_root", "docs/").rstrip("/")
        graph = build_related_graph(repo_root, repo_root / docs_root_rel)
        seeds = [r["source"] for r in results if r.get("source")]
        hop_results = walk_hops(seeds, graph, hops)
        if hop_results:
            print()
            print(f"\U0001f310 Related via graph ({hops}-hop expansion):")
            for h in hop_results:
                print(f"  [{h['hop']}-hop] {h['doc']}  (via {h['via']})")

    _notify_if_update(cfg_path, cfg)


def cmd_flag(args):
    from pathlib import Path as _P

    from carta.config import load_config

    cfg_path = find_config()
    cfg = load_config(cfg_path)
    repo_root = cfg_path.parent.parent
    from carta.embed.flags import clear_flag, flag_file, list_flagged

    if not args.path:
        rows = list_flagged(repo_root)
        if not rows:
            print("no flagged documents")
            return
        for sc in rows:
            state = sc.get("deep_scan", "?")
            reason = sc.get("deep_scan_reason", "")
            print(f"[{state}] {sc.get('current_path')} — {reason}")
        return

    rel = _P(args.path)

    if not args.clear and not args.reason:
        print("error: --reason is required when flagging", file=sys.stderr)
        sys.exit(1)

    # flag/clear mutate the same sidecars the drain writes to — take the
    # single-writer embed lock exactly like cmd_embed does (cli.py:160-184).
    from carta.embed.lock import acquire as _acquire_embed_lock, EmbedLockHeld

    lock_path = cfg_path.parent / "embed.lock"
    try:
        _acquire_embed_lock(lock_path)
    except EmbedLockHeld as e:
        print(
            f"carta embed is already running (PID: {e.pid}). Wait for it to finish "
            f"or remove .carta/embed.lock if it is stale.",
            file=sys.stderr,
        )
        sys.exit(1)

    def _remove_lock():
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass

    atexit.register(_remove_lock)

    def _signal_handler(signum, frame):
        _remove_lock()
        sys.exit(128 + signum)

    for _sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(_sig, _signal_handler)

    if args.clear:
        ok = clear_flag(repo_root, rel)
        print(f"cleared: {rel}" if ok else f"no sidecar for: {rel}")
        return

    try:
        flag_file(repo_root, cfg, rel, args.reason)
    except FileNotFoundError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
    print(f"flagged high-priority: {rel}")


def cmd_focus(args):
    from carta.config import load_config
    cfg_path = find_config()
    cfg = load_config(cfg_path)
    if not cfg["modules"].get("doc_search"):
        print("doc_search module is disabled in config.", file=sys.stderr)
        sys.exit(1)
    from carta.embed.containment import write_problem
    from carta.search.focus import run_focus
    repo_root = cfg_path.parent.parent
    query = " ".join(args.query) if args.query else ""
    try:
        results = run_focus(args.source, cfg, query=query, limit=args.limit)
    except RuntimeError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    if not results:
        print(f"No focus results for {args.source!r}. Is the file embedded? "
              f"Use `carta search` to find the exact source path.")
        _notify_if_update(cfg_path, cfg)
        return

    if not query:
        print(f"Outline of {args.source} ({len(results)} sections):")
        for r in results:
            page = r.get("page")
            page_s = f"p.{page}" if page is not None else "p.?"
            heading = r.get("section_heading") or "(no heading)"
            print(f"  {page_s:>6}  {heading}")
        _notify_if_update(cfg_path, cfg)
        return

    cache_dir = repo_root / ".carta" / "cache" / "focus"
    stem = Path(args.source).stem
    for r in results:
        page = r.get("page")
        page_s = f"p.{page}" if page is not None else "p.?"
        heading = r.get("section_heading") or ""
        head_s = f" §{heading}" if heading else ""
        print(f"[{r['score']:.2f}] {r['source']} {page_s}{head_s} — {r['excerpt']}")
        if r.get("image_b64"):
            import base64
            img_path = cache_dir / f"{stem}-p{page}.png"
            why = write_problem(repo_root, img_path, cfg)
            if why:
                print(f"        page image not saved: {why}", file=sys.stderr)
                continue
            cache_dir.mkdir(parents=True, exist_ok=True)
            img_path.write_bytes(base64.b64decode(r["image_b64"]))
            print(f"        ↳ page image: {img_path}")
    _notify_if_update(cfg_path, cfg)


def cmd_update(args):
    """Check for and apply carta updates."""
    from carta.update.updater import run_update, print_check
    if args.check:
        print_check()
        sys.exit(0)
    code = run_update(yes=args.yes)
    sys.exit(code)


def _platformio_carta_paths_on_path() -> list[Path]:
    found: list[Path] = []
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if not d:
            continue
        candidate = Path(d) / "carta"
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                rp = candidate.resolve()
                if "platformio" in str(rp).lower():
                    found.append(rp)
        except OSError:
            continue
    return found


def _check_path_conflict() -> None:
    """Warn when a different 'carta' binary is earlier on PATH than the one we're running."""
    carta_on_path = shutil.which("carta")
    if carta_on_path is None:
        return
    # Resolve symlinks so we compare real paths
    running = Path(sys.executable).resolve()
    on_path = Path(carta_on_path).resolve()
    # If the carta binary on PATH lives inside the same prefix as our Python interpreter,
    # there is no conflict.
    try:
        on_path.relative_to(running.parent.parent)
        pio = _platformio_carta_paths_on_path()
        if pio and "platformio" not in str(carta_on_path).lower():
            print(
                f"Note: a PlatformIO `carta` also exists on PATH ({pio[0]}). "
                "If the wrong tool runs, put pipx/venv first, e.g.: "
                'export PATH="$HOME/.local/bin:$PATH"'
            )
        return  # same prefix — no conflict
    except ValueError:
        pass
    # A different binary is shadowing ours.
    print(f"Warning: 'carta' found on PATH at {carta_on_path} does not match the running interpreter.")
    if ".platformio" in carta_on_path:
        print("  This appears to be PlatformIO's carta binary, which shadows carta-cc.")
    print("  To fix: add the following line to your ~/.zshrc or ~/.bashrc, then restart your terminal:")
    print('    export PATH="$HOME/.local/bin:$PATH"')
    print("  Then verify with: which carta")


def cmd_init(args):
    _check_path_conflict()
    from carta.install.bootstrap import run_bootstrap
    run_bootstrap(Path.cwd(), skip_skills=getattr(args, "skip_skills", False))

    # Offer to wire the embed-progress segment into the user's status line.
    try:
        from carta import statusline
        result = statusline.offer_install(interactive=sys.stdin.isatty())
        if result == "installed":
            print("✓ Wired carta embed-progress into your status line.")
        elif result == "unsupported":
            print(
                "Note: couldn't auto-wire the status line; add this before your "
                'script prints $parts:\n'
                '  seg=$(command -v carta >/dev/null && carta statusline <<<"$input" 2>/dev/null)\n'
                '  [ -n "$seg" ] && parts="$parts │ $seg"'
            )
    except Exception:
        pass  # status-line wiring is a convenience, never block init

    # Best-effort: record the freshly-initialised project for `carta status`.
    try:
        from carta.config import load_config
        from carta.registry import register_project
        cp = find_config(Path.cwd())
        c = load_config(cp)
        register_project(cp.parent.parent, c["project_name"], c.get("qdrant_url"))
    except Exception:
        c = None

    # A config that was already here can name other servers, or another project's name.
    from carta import trust
    if trust.gate(c, fatal=False) and c is not None:
        trust.claim(c)

    _notify_if_update()

def cmd_statusline(args):
    """Print the embed-progress status-line segment, or install/uninstall wiring."""
    from carta import statusline

    if getattr(args, "install", False) or getattr(args, "uninstall", False):
        settings_path = Path.home() / ".claude" / "settings.json"
        script = statusline.find_statusline_script(settings_path)
        if script is None:
            print(
                "carta statusline: no wireable status-line script found in "
                f"{settings_path}.\n"
                "Add this to your status-line script, before it prints $parts:\n"
                '  seg=$(command -v carta >/dev/null && carta statusline <<<"$input" 2>/dev/null)\n'
                '  [ -n "$seg" ] && parts="$parts │ $seg"',
                file=sys.stderr,
            )
            sys.exit(1)
        if getattr(args, "uninstall", False):
            result = statusline.uninstall_from_script(script)
            print(f"carta statusline: {result} ({script})")
            sys.exit(0)
        result = statusline.install_into_script(
            script, confirm=lambda msg: input(f"{msg} [y/N] ").strip().lower() == "y"
        )
        print(f"carta statusline: {result} ({script})")
        if result == "installed":
            print(f"  backup: {script}.bak")
        sys.exit(0)

    # Default: print the segment for the current working directory.
    statusline.print_segment()
    sys.exit(0)


def _doctor_sidecar_hygiene(repo_root: Path, fix: bool, quiet: bool) -> dict:
    """Report (and with ``fix``, quarantine) junk and orphan sidecars under .carta/sidecars/.

    Nested junk is a sidecar whose path under ``.carta/sidecars/`` has a
    ``.carta`` segment (a git worktree's sidecar tree swept in by the old
    migration); junk-name sidecars belong to ``~$*`` / ``._*`` style files.
    Every reader already ignores both. Orphan sidecars (#173) are canonical
    sidecars whose source file is gone (deleted, or not checked out on this
    branch); the visual drain skips them. Dry unless ``fix``: then all of them
    are MOVED to ``.carta/quarantine/<timestamp>/`` keeping their paths, never
    deleted. Qdrant points are not touched (`carta embed --repair` purges
    orphaned ``_visual`` points, `carta embed --purge-orphans` text ones). Returns the ``sidecar_hygiene`` JSON field.
    """
    from carta.embed.induct import iter_canonical_sidecars
    from carta.embed.sidecar_walk import find_junk_sidecars, quarantine_sidecars

    out = {"nested_junk": 0, "junk_name": 0, "samples": [],
           "orphaned": 0, "orphan_samples": [],
           "quarantine_dir": None, "quarantined": []}
    try:
        junk = find_junk_sidecars(repo_root)
        paths = junk["nested"] + junk["junk_name"]
        out["nested_junk"] = len(junk["nested"])
        out["junk_name"] = len(junk["junk_name"])
        out["samples"] = [p.relative_to(repo_root).as_posix() for p in paths[:5]]
        orphans = [(sc_path, data["current_path"])
                   for sc_path, data in iter_canonical_sidecars(repo_root)
                   if not (repo_root / data["current_path"]).exists()]
        out["orphaned"] = len(orphans)
        out["orphan_samples"] = [
            {"sidecar": sc_path.relative_to(repo_root).as_posix(), "source": src}
            for sc_path, src in orphans[:5]]
        if not quiet:
            print("\n🧹 Sidecar hygiene")
            if not paths:
                print("  ✅ no nested or junk sidecars")
        if paths and not quiet:
            if junk["nested"]:
                print(f"  ⚠️  {len(junk['nested'])} nested junk sidecar(s) — copies of "
                      f"another checkout's .carta/sidecars/ (ignored by every reader)")
            if junk["junk_name"]:
                print(f"  ⚠️  {len(junk['junk_name'])} junk-name sidecar(s) for lock/"
                      f"metadata files such as ~$*.xlsx (ignored by every reader)")
            for s in out["samples"]:
                print(f"       {s}")
            if len(paths) > len(out["samples"]):
                print(f"       … and {len(paths) - len(out['samples'])} more")
        if not quiet:
            if not orphans:
                print("  ✅ no orphan sidecars")
            else:
                print(f"  ⚠️  {len(orphans)} orphan sidecar(s) — the source file is missing "
                      f"(the visual drain skips them; their Qdrant points are left in place "
                      f"— once quarantined, `carta embed --purge-orphans` deletes them)")
                for o in out["orphan_samples"]:
                    print(f"       {o['source']}  ({o['sidecar']})")
                if len(orphans) > len(out["orphan_samples"]):
                    print(f"       … and {len(orphans) - len(out['orphan_samples'])} more")
        to_move = paths + [sc_path for sc_path, _src in orphans]
        if to_move and fix:
            dest, moved = quarantine_sidecars(repo_root, to_move)
            out["quarantine_dir"] = dest.relative_to(repo_root).as_posix()
            out["quarantined"] = [new.relative_to(repo_root).as_posix() for _old, new in moved]
            if not quiet:
                print(f"  → moved {len(moved)} sidecar(s) to {out['quarantine_dir']}/:")
                for old, _new in moved[:20]:
                    print(f"       {old.relative_to(repo_root).as_posix()}")
                if len(moved) > 20:
                    print(f"       … and {len(moved) - 20} more")
                if orphans:
                    print(f"     An orphan whose source is only absent on this branch can be "
                          f"restored: move its sidecar back from {out['quarantine_dir']}/ to "
                          f"the same path (otherwise its file is re-embedded and re-drained "
                          f"from scratch when it returns).")
        elif to_move and not quiet:
            print("  → run `carta doctor --fix` to move them to .carta/quarantine/ "
                  "(nothing is deleted)")
            if orphans:
                print("     (a source absent only because another branch is checked out "
                      "comes back without its sidecar and is fully re-embedded; leave "
                      "those, or restore them from the quarantine folder later)")
    except OSError as e:
        out["error"] = str(e)
        if not quiet:
            print(f"\n🧹 Sidecar hygiene: check skipped ({e})")
    out["legacy_names"] = _doctor_legacy_sidecar_names(repo_root, fix=fix, quiet=quiet)
    return out


def _doctor_legacy_sidecar_names(repo_root: Path, fix: bool, quiet: bool) -> dict:
    """Report (and with ``fix``, rename) legacy extension-stripped sidecar names (#89).

    ``docs/foo.embed-meta.yaml`` predates extension-preserving names
    (``docs/foo.md.embed-meta.yaml``). Readers still use it, so nothing is
    broken; the rename (also run by ``carta embed``) only tidies it. Ambiguous
    ones (no recorded source, several same-stem files) and ones whose new name
    already exists are never moved — they are listed for a person to resolve.
    """
    from carta.embed.sidecar_names import migrate_sidecar_names

    def rel(p: Path) -> str:
        return p.relative_to(repo_root).as_posix()

    out = {"to_rename": 0, "renamed": 0, "ambiguous": [], "conflicts": []}
    try:
        res = migrate_sidecar_names(repo_root, dry_run=not fix)
    except OSError as e:
        out["error"] = str(e)
        return out
    if fix:
        out["renamed"] = len(res["renamed"])
    else:
        out["to_rename"] = len(res["renamed"])
    out["ambiguous"] = [{"sidecar": rel(sc), "sources": [c.as_posix() for c in cands]}
                        for sc, cands in res["ambiguous"]]
    out["conflicts"] = [{"sidecar": rel(old), "existing": rel(new)}
                        for old, new in res["conflicts"]]
    if quiet:
        return out
    if out["renamed"]:
        print(f"  → renamed {out['renamed']} legacy sidecar(s) to extension-preserving names")
    if out["to_rename"]:
        print(f"  ⚠️  {out['to_rename']} sidecar(s) use the legacy extension-stripped name "
              f"(still read) → `carta embed` or `carta doctor --fix` renames them")
    for a in out["ambiguous"]:
        print(f"  ⚠️  ambiguous legacy sidecar {a['sidecar']}: it records no source and "
              f"could belong to {', '.join(a['sources'])} — add a current_path to it "
              f"(or rename it to <source>.embed-meta.yaml)")
    for c in out["conflicts"]:
        print(f"  ⚠️  legacy sidecar {c['sidecar']} left in place: {c['existing']} "
              f"already exists and is the one used")
    return out


def _doctor_retired_config_keys(cfg_path: Path, quiet: bool) -> list[str]:
    """Name config keys Carta no longer reads (#190) in one line; never raises.

    They are harmless: load_config accepts them. The note only says they can go.
    """
    try:
        from carta.config import load_config, retired_config_keys
        found = retired_config_keys(load_config(cfg_path))
    except Exception:
        return []
    if found and not quiet:
        print(f"\nℹ️  Config keys no longer read (safe to delete from "
              f".carta/config.yaml): {', '.join(found)}")
    return found


def _doctor_sessions(cfg_path: Path, quiet: bool) -> dict:
    """Session memory: whether the hooks may index this project automatically, i.e.
    ``sessions.enabled`` in the repo config AND a machine-local approval for the
    current endpoints (``carta.sessions.consent``). Filesystem only; never raises."""
    try:
        from carta.config import load_config, sessions_auto_enabled
        from carta.sessions import consent
        cfg = load_config(cfg_path)
        root = cfg_path.parent.parent
        enabled = sessions_auto_enabled(cfg)
        state, rec = consent.status(cfg, root)
        try:
            eps = consent.endpoints(cfg)
        except consent.EndpointError as e:
            eps = {"error": str(e)}
        info = {"enabled": enabled, "approval": state,
                "endpoints": eps,
                "approved_at": (rec or {}).get("approved") if state == consent.APPROVED
                else None}
        line = consent.describe(cfg, root)
        if "error" in eps:
            line += f" (endpoint refused: {consent.safe_text(eps['error'])})"
    except Exception as e:
        return {"error": str(e)}
    if not quiet:
        print("\n🧠 Session memory")
        if not enabled:
            print("  ℹ️  automatic indexing off (sessions.enabled is not true)"
                  + (f"; approval: {line}" if state != consent.MISSING else ""))
        elif state == consent.APPROVED:
            print(f"  ✅ hooks index automatically: {line}")
        else:
            print(f"  ⚠️  sessions.enabled is true, but the hooks index nothing: {line}")
    return info


def _doctor_quarantine_ignored(repo_root: Path, quiet: bool) -> Optional[bool]:
    """Warn when ``.carta/quarantine/`` exists but git does not ignore it (#174).

    ``carta doctor --fix`` can move thousands of sidecars there; in a project
    that commits ``.carta/sidecars/`` they would all show up as untracked.
    Returns None when there is no quarantine or git cannot answer (not a
    repository, git missing), else whether it is ignored.

    ``git check-ignore`` only asks whether an ignore rule matches. Quarantine
    files committed before the rule was added stay tracked, yet read as
    ignored here, so doctor stays silent about them.
    """
    import subprocess

    if not (repo_root / ".carta" / "quarantine").is_dir():
        return None
    try:
        proc = subprocess.run(
            ["git", "check-ignore", "-q", ".carta/quarantine/"],
            cwd=str(repo_root), capture_output=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode not in (0, 1):
        return None
    ignored = proc.returncode == 0
    if not ignored and not quiet:
        print("  ⚠️  .carta/quarantine/ is not git-ignored — its sidecars are one "
              "`git add -A` away from a commit")
        print("  → add `.carta/quarantine/` to .gitignore (`carta init` does this)")
    return ignored


def cmd_doctor(args):
    """Run diagnostic checks and optionally auto-fix issues."""
    from carta.install.preflight import PreflightChecker, PreflightResult
    from carta.install.auto_fix import AutoInstaller
    interactive = not (args.yes or args.fix)  # --yes or --fix disables prompts
    checker = PreflightChecker(interactive=interactive, verbose=args.verbose, project_root=Path.cwd(),
                               include_hooks=True,
                               probe_judges=not getattr(args, "no_probe", False))
    result = checker.run()

    # Print human-readable report (JSON deferred until after corpus-integrity merge)
    if not args.json:
        result.print_report(verbose=args.verbose)

    # Offer to fix fixable failures (always interactive, --fix just auto-confirms)
    if result.fixable_failures:
        if not args.json:
            print(f"\n🔧 Attempting to fix {len(result.fixable_failures)} issue(s)...")
        installer = AutoInstaller(interactive=interactive, verbose=args.verbose)
        if args.json:
            # The installer narrates to stdout; keep stdout a single JSON document.
            import contextlib
            with contextlib.redirect_stdout(sys.stderr):
                fixes = installer.fix_all(result)
        else:
            fixes = installer.fix_all(result)

        successful = sum(1 for success in fixes.values() if success)
        if not args.json:
            print(f"\n✅ Fixed: {successful}/{len(fixes)}")

        # Re-run checks to verify fixes
        if successful > 0 and not args.json:
            print("\n🔄 Re-running checks to verify fixes...")
            result = checker.run()
            result.print_report(verbose=args.verbose)
    elif args.fix and not args.json:
        print("\n✅ No fixable issues found.")

    # Corpus integrity (project-scoped, read-only). Never break doctor itself.
    try:
        cfg_path = find_config()
    except Exception:
        cfg_path = None
    if cfg_path is not None:
        import json as _json
        # Sidecar hygiene: filesystem only, so it runs even when Qdrant is down.
        hygiene = _doctor_sidecar_hygiene(cfg_path.parent.parent, fix=bool(args.fix),
                                          quiet=bool(args.json))
        hygiene["quarantine_ignored"] = _doctor_quarantine_ignored(
            cfg_path.parent.parent, quiet=bool(args.json))
        _doctor_retired_config_keys(cfg_path, quiet=bool(args.json))
        sessions_info = _doctor_sessions(cfg_path, quiet=bool(args.json))
        try:
            from carta.config import load_config
            from carta.embed.integrity import scan_corpus_integrity
            cfg = load_config(cfg_path)
            repo_root = cfg_path.parent.parent
            report = scan_corpus_integrity(cfg, repo_root)
            if args.json:
                doc = result.to_dict()
                doc["corpus_integrity"] = report
                doc["sidecar_hygiene"] = hygiene
                doc["sessions"] = sessions_info
                print(_json.dumps(doc, indent=2))
            else:
                print("\n📦 Corpus integrity")
                visual_mm = report.get("visual_count_mismatches", {})
                orphan_vis = report.get("orphaned_visual_files", [])
                stale_enr = report.get("stale_enrichments", [])
                orphan_enr = report.get("orphaned_enrichments", [])
                changed = report.get("changed_since_embed", [])
                orphan_text = report.get("orphaned_text_files", {})
                if (not report["affected_files"] and not report["stuck_stale"]
                        and not visual_mm and not orphan_vis and not stale_enr
                        and not orphan_enr and not changed and not orphan_text
                        and not report.get("repeated_ocr_pages")):
                    print("  ✅ no issues found")
                else:
                    for slug, files in report["slug_collisions"].items():
                        print(f"  ⚠️  slug collision '{slug}': {', '.join(files)}")
                    for fp in report["empty_files"]:
                        print(f"  ⚠️  all chunks empty: {fp}")
                    for fp, n in report["partial_empty_files"].items():
                        print(f"  ⚠️  {n} empty chunk(s): {fp}")
                    for fp, c in report["count_mismatches"].items():
                        print(f"  ⚠️  count mismatch: {fp} (sidecar {c['sidecar']} vs qdrant {c['qdrant']})")
                    if report["stuck_stale"]:
                        print(f"  ⚠️  {len(report['stuck_stale'])} sidecar(s) stuck 'stale' with unchanged files")
                    for fp, c in visual_mm.items():
                        detail = ""
                        if c.get("missing_pages"):
                            detail += f"; done but no point: pages {c['missing_pages']}"
                        if c.get("extra_pages"):
                            detail += f"; point but not queued/done: pages {c['extra_pages']}"
                        if c.get("duplicate_points"):
                            detail += (f"; {c['duplicate_points']} duplicate point(s) "
                                       f"(legacy IDs or no page_num)")
                        print(f"  ⚠️  visual count mismatch: {fp} (sidecar {c['sidecar']} vs qdrant {c['qdrant']}{detail})")
                    for fp in orphan_vis:
                        print(f"  ⚠️  orphaned visual points: {fp}")
                    # `--repair` fixes everything printed above (it re-embeds/purges
                    # affected files, requeues visual mismatches, purges orphaned
                    # visual points, and corrects stuck-stale status in place) — so
                    # the nudge belongs right after those lines, not after the
                    # enrichment buckets below, which --repair cannot fix.
                    if report["affected_files"] or report["stuck_stale"] or visual_mm or orphan_vis:
                        print("  → run `carta embed --repair` to fix")
                    for fp in stale_enr:
                        print(f"  ⚠️  enrichment stale: {fp}")
                    if stale_enr:
                        print(
                            "  → enrichment needs re-verification against the "
                            "changed source — re-author or re-embed the extraction doc"
                        )
                    for entry in orphan_enr:
                        print(
                            f"  ⚠️  orphaned enrichment: {entry['current_path']} "
                            f"(extraction doc: {entry['enrichment_path']})"
                        )
                    if orphan_enr:
                        print(
                            "  → source is missing/renamed — relocate the source "
                            "or re-point the enrichment doc (not `--repair`)"
                        )
                    if orphan_text:
                        n_pts = sum(sum(c.values()) for c in orphan_text.values())
                        print(f"  ⚠️  {len(orphan_text)} deleted file(s) still searchable "
                              f"({n_pts} text point(s), no source and no sidecar):")
                        for fp in list(orphan_text)[:10]:
                            print(f"       {fp}")
                        if len(orphan_text) > 10:
                            print(f"       … and {len(orphan_text) - 10} more")
                        print("  → run `carta embed --purge-orphans` to review and delete them")
                    if changed:
                        print(f"  ⚠️  {len(changed)} file(s) changed since they were "
                              f"embedded — the index holds an older version:")
                        for fp in changed[:10]:
                            print(f"       {fp}")
                        if len(changed) > 10:
                            print(f"       … and {len(changed) - 10} more")
                        print("  → run `carta embed` to re-embed them")
                # Informational, not failures: printed whatever the verdict above.
                kept = report.get("missing_kept_files", {})
                if kept:
                    from carta.embed.orphans import kept_lines
                    print(f"  ℹ️  {len(kept)} file(s) with points are missing here but not known "
                          f"to be deleted; left alone:")
                    for line in kept_lines(k["reason"] for k in kept.values()):
                        print(f"       {line}")
                    if any(k["unverified"] for k in kept.values()):
                        print("     → `carta embed --purge-orphans --include-unverified` deletes "
                              "those git has no record of")
                unhashed = report.get("unhashed_sidecars", [])
                if unhashed:
                    print(
                        f"  ℹ️  {len(unhashed)} sidecar(s) carry no file_hash (written by "
                        f"an older carta); `carta embed` backfills it, re-embedding only "
                        f"those touched since they were embedded"
                    )
                untracked = report.get("visual_text_untracked", {})
                if untracked:
                    print(
                        f"  ℹ️  {len(untracked)} sidecar(s) predate per-page OCR chunk "
                        f"counts; `carta embed --repair` records them (no re-embed)"
                    )
                repeated = report.get("repeated_ocr_pages", {})
                if repeated:
                    print(
                        f"  ⚠️  {sum(len(p) for p in repeated.values())} page(s) in "
                        f"{len(repeated)} file(s) have stored OCR text that repeats itself "
                        f"or holds the OCR instructions; "
                        f"redo them with `carta embed --visual --redo-repeated` "
                        f"(`carta audit` lists the pages)"
                    )
                failed_desc = report.get("visual_failed_pages", {})
                if failed_desc:
                    print(
                        f"  ℹ️  {sum(failed_desc.values())} page(s) in {len(failed_desc)} "
                        f"file(s) have failed or unfinished OCR/description calls; retry with "
                        f"`carta embed --visual --retry-failed`"
                    )
        except Exception as e:
            if args.json:
                # Still emit one valid JSON document; note the skipped check
                # instead of leaving consumers with empty stdout.
                doc = result.to_dict()
                doc["corpus_integrity"] = {"skipped": str(e)}
                doc["sidecar_hygiene"] = hygiene
                doc["sessions"] = sessions_info
                print(_json.dumps(doc, indent=2))
            else:
                print(f"\n📦 Corpus integrity: check skipped ({e})")
    elif args.json:
        # Outside a project: emit the preflight JSON with no corpus_integrity key
        print(result.to_json())

    # Exit with error code if critical failures remain
    if not result.can_proceed():
        if not args.json:
            installer = AutoInstaller(interactive=False)
            installer.print_setup_guide(result)
        _notify_if_update()
        sys.exit(1)

    _notify_if_update()
    sys.exit(0)

def cmd_audit(args):
    """Run audit to detect inconsistencies in the embed pipeline.

    Usage:
        carta audit [--output REPORT.json]

    Detects orphaned chunks, missing sidecars, stale files, and more.
    Reports to JSON for agent-assisted repair or manual review.
    """
    from carta.audit.audit import run_audit
    from carta.config import load_config
    from carta.embed.containment import inside_repo, require_writable
    import json

    cfg_path = find_config()
    cfg = load_config(cfg_path)
    repo_root = cfg_path.parent.parent

    output_path = args.output if hasattr(args, 'output') and args.output else "audit-report.json"

    try:
        result = run_audit(cfg, repo_root, verbose=True)

        # Write report to JSON
        output_file = repo_root / output_path
        if inside_repo(repo_root, output_path):
            require_writable(repo_root, output_file, cfg)
        output_file.write_text(json.dumps(result, indent=2))

        # Print summary
        summary = result["summary"]
        if summary.get("error"):
            print(f"Error: {summary['error']}", file=sys.stderr)
        print(f"\nAudit complete: {summary['total_issues']} issues found")
        if summary["total_issues"] > 0:
            for cat, count in summary["by_category"].items():
                print(f"  {cat}: {count}")

        print(f"Report saved to: {output_path}")

        sys.exit(0)

    except Exception as e:
        print(f"Error: Audit failed: {e}", file=sys.stderr)
        sys.exit(1)

EVAL_GATE_EXIT = 3  # `carta eval recall --min-hit5`: hit@5 below the floor


def _eval_baseline(args):
    """`--compare PATH`: the saved `--json` result to pair against (exit 2 if unreadable)."""
    path = getattr(args, "compare", None)
    if not path:
        return None
    from carta.eval.compare import load_baseline
    try:
        return load_baseline(Path(path))
    except ValueError as e:
        print(f"Error: --compare: {e}", file=sys.stderr)
        sys.exit(2)


def _eval_attach_compare(args, baseline, metrics):
    """Add `compare` (paired bootstrap CIs, #157) to ``metrics``; return its text block."""
    if baseline is None:
        return None
    from carta.eval.compare import compare_runs, format_compare
    try:
        metrics["compare"] = {"baseline_path": args.compare, **compare_runs(baseline, metrics)}
    except ValueError as e:
        print(f"Error: --compare: {e}", file=sys.stderr)
        sys.exit(2)
    return format_compare(metrics["compare"], args.compare)


def cmd_eval_recall(args):
    """`carta eval recall <queries.yaml>`: hit@1, hit@5, MRR and per-source ranks.

    Docs queries go through `run_search` (the `carta search` path; `--hook` applies the
    proactive-recall hook's overrides), sessions queries through `carta recall`.
    Exit codes: 0 pass, 1 a search error or a reranker failing open on every query,
    3 overall hit@5 below `--min-hit5`.
    """
    import json
    from carta.config import load_config
    from carta.eval.recall import (docs_search_fn, format_report, load_recall_queries,
                                   run_recall_eval, sessions_search_fn)

    k = args.k or 10
    min_hit5 = getattr(args, "min_hit5", None)
    if min_hit5 is not None and not 0.0 <= min_hit5 <= 1.0:
        print("Error: --min-hit5 is a fraction between 0 and 1", file=sys.stderr)
        sys.exit(2)
    queries = load_recall_queries(Path(args.recall_path))
    baseline = _eval_baseline(args)

    cfg = load_config(find_config())
    use_hook = bool(getattr(args, "hook", False))
    docs_cfg = cfg
    if use_hook:
        from carta.hook.hook import hook_search_cfg
        docs_cfg = hook_search_cfg(cfg)
    rerank_requested = bool(docs_cfg.get("search", {}).get("rerank", {}).get("enabled", False))
    stats: dict = {}
    search_fns = {"docs": docs_search_fn(docs_cfg, stats), "sessions": sessions_search_fn(cfg)}
    metrics = run_recall_eval(queries, search_fns, k=k)

    mode = "hook" if use_hook else "carta search"
    metrics["search"] = mode
    metrics["rerank"] = {"requested": rerank_requested,
                         "applied": stats.get("rerank_applied", 0),
                         "queries": stats.get("queries", 0)}
    metrics["min_hit5"] = min_hit5
    metrics["passed"] = min_hit5 is None or metrics["hit_at_5"] >= min_hit5
    compare_text = _eval_attach_compare(args, baseline, metrics)

    json_dest = getattr(args, "json", None)
    if json_dest == "-":
        print(json.dumps(metrics, indent=2))
    else:
        print(format_report(metrics, mode=mode))
        if rerank_requested:
            r = metrics["rerank"]
            print(f"rerank: applied on {r['applied']}/{r['queries']} docs queries")
        if min_hit5 is not None:
            verdict = "PASS" if metrics["passed"] else "FAIL"
            print(f"gate: hit@5 {metrics['hit_at_5']:.3f} vs --min-hit5 {min_hit5:.3f}: {verdict}")
        if compare_text:
            print(compare_text)
        if json_dest:
            Path(json_dest).write_text(json.dumps(metrics, indent=2))
            print(f"metrics written to {json_dest}")

    if metrics["n_errors"]:
        print(f"Error: {metrics['n_errors']} queries failed to search (counted as misses); "
              f"the numbers above do not measure retrieval.", file=sys.stderr)
        sys.exit(1)
    r = metrics["rerank"]
    if rerank_requested and r["queries"] and r["applied"] == 0:
        print("Error: search.rerank.enabled is true but the reranker ran on 0 queries — "
              "it is failing open; these are NOT reranked numbers.", file=sys.stderr)
        sys.exit(1)
    if not metrics["passed"]:
        sys.exit(EVAL_GATE_EXIT)


def cmd_eval(args):
    """Score retrieval quality against an eval set (recall@k, MRR).

    Eval is currently repo-scoped only. Scope-aware eval is a follow-up that
    requires run_search to accept a scope parameter.
    """
    if args.eval_path == "recall" and getattr(args, "recall_path", None):
        return cmd_eval_recall(args)
    if args.eval_path == "recall":
        print("Error: usage: carta eval recall <queries.yaml>", file=sys.stderr)
        sys.exit(2)
    if getattr(args, "recall_path", None):
        print(f"Error: unexpected argument {args.recall_path!r} "
              f"(did you mean `carta eval recall {args.recall_path}`?)", file=sys.stderr)
        sys.exit(2)
    for flag in ("min_hit5", "hook"):
        if getattr(args, flag, None):
            print(f"Error: --{flag.replace('_', '-')} applies to `carta eval recall` only",
                  file=sys.stderr)
            sys.exit(2)
    if getattr(args, "json", None) == "-":
        # JSON to stdout: the text report goes to stderr so stdout parses.
        import contextlib
        real_stdout = sys.stdout
        with contextlib.redirect_stdout(sys.stderr):
            return _cmd_eval_substring(args, json_stream=real_stdout)
    return _cmd_eval_substring(args)


def _cmd_eval_substring(args, json_stream=None):
    import copy
    import json
    from carta.config import load_config
    from carta.eval.harness import format_abstention, format_slices, row_mark, run_eval
    from carta.search.search import run_search

    cfg_path = find_config()
    cfg = load_config(cfg_path)
    k = args.k or 5
    # json_stream: the real stdout when `--json` came without a PATH (the caller has
    # redirected the text report to stderr); otherwise the JSON goes to args.json.
    json_path = None if json_stream is not None else getattr(args, "json", None)

    baseline = _eval_baseline(args)
    from carta.eval.harness import load_eval_target
    if getattr(args, "sessions", False) or load_eval_target(Path(args.eval_path)) == "sessions":
        from carta.sessions.recall import run_sessions_eval
        metrics = run_sessions_eval(Path(args.eval_path), cfg, k=k,
                                    json_path=None if baseline is not None else json_path)
        if baseline is not None:
            print(_eval_attach_compare(args, baseline, metrics))
            if json_path:
                Path(json_path).write_text(json.dumps(metrics, indent=2))
                print(f"metrics written to {json_path}")
        if json_stream is not None:
            json_stream.write(json.dumps(metrics, indent=2) + "\n")
        return

    # Deep-copy cfg once; the closure mutates top_n per call so each query
    # uses the correct top_k cutoff. run_search reads cfg["search"]["top_n"]
    # internally; results use "source" as the file path key (not "file_path"),
    # so the closure remaps to "file_path".
    eval_cfg = copy.deepcopy(cfg)
    rerank_requested = bool(eval_cfg.get("search", {}).get("rerank", {}).get("enabled", False))
    rerank_applied_count = 0
    query_count = 0

    def _search(query: str, top_k: int) -> list:
        nonlocal rerank_applied_count, query_count
        eval_cfg.setdefault("search", {})["top_n"] = top_k
        stats: dict = {}
        results = run_search(query, eval_cfg, stats=stats) or []
        query_count += 1
        if stats.get("rerank_applied"):
            rerank_applied_count += 1
        # run_search returns {"score", "source", "excerpt", "type"};
        # run_eval expects dicts with "file_path".
        return [{"file_path": r.get("source", ""), **r} for r in results]

    metrics = run_eval(Path(args.eval_path), _search, k=k)
    print(f"queries={metrics['n_queries']}  recall@{k}={metrics['recall_at_k']:.3f}  MRR={metrics['mrr']:.3f}")
    print("  ".join(f"recall@{c}={r:.3f}" for c, r in metrics["recall_at"].items()))
    if metrics["n_with_reject"]:
        print(f"hard negatives: {metrics['reject_violations']}/{metrics['n_with_reject']} queries "
              f"ranked a reject doc above the gold (or in the top-{k} when the gold missed)")
    if metrics["by_tag"]:
        print("by tag:")
        for tag, t in metrics["by_tag"].items():
            print(f"  {tag:<16} n={t['n']:<3}  recall@{k}={t['recall_at_k']:.3f}  MRR={t['mrr']:.3f}")
    for line in format_abstention(metrics) + format_slices(metrics):
        print(line)
    if rerank_requested:
        print(f"rerank: applied on {rerank_applied_count}/{query_count} queries")
        # Partial fail-open: a 0.8B reranker degrading on N/Q queries still prints a
        # mostly-reranked score that an operator may trust for a go/no-go call. Make
        # the partial case a loud stderr warning so it can't be mistaken for clean
        # (the total-fail-open case below hard-fails) — audit CA-20.
        if query_count and 0 < rerank_applied_count < query_count:
            print(
                f"Warning: reranker failed open on {query_count - rerank_applied_count}/"
                f"{query_count} queries — these are PARTIALLY reranked numbers, not a "
                f"clean reranked run; treat the score with caution.",
                file=sys.stderr,
            )
    else:
        print("rerank: not requested")
    for row in metrics["per_query"]:
        flag = f"  (reject@{row['first_reject_rank']})" if row["reject_violation"] else ""
        print(f"  [{row_mark(row)}] {row['q']}{flag}")
    compare_text = _eval_attach_compare(args, baseline, metrics)
    if compare_text:
        print(compare_text)

    # A reranker that failed open on EVERY query is indistinguishable from a
    # working one in rank metrics alone — that's how 0.8.0 shipped broken.
    # Make it impossible to mistake for a result.
    if rerank_requested and query_count and rerank_applied_count == 0:
        print(
            "Error: search.rerank.enabled is true but the reranker ran on 0 queries — "
            "it is silently failing open (check the model and search.rerank.* config). "
            "These are NOT reranked numbers.",
            file=sys.stderr,
        )
        sys.exit(1)

    if json_path or json_stream is not None:
        # Written only after the total-fail-open check above, and carrying the rerank state,
        # so an A/B script reading the file can never take a fail-open run for a reranked one.
        metrics["rerank"] = {"requested": rerank_requested, "applied": rerank_applied_count,
                             "queries": query_count}
        if json_stream is not None:
            json_stream.write(json.dumps(metrics, indent=2) + "\n")
        else:
            Path(json_path).write_text(json.dumps(metrics, indent=2))
            print(f"metrics written to {json_path}")


def cmd_remember(args):
    """Save a curated project note (quirk/bug-note/helpful-note) and embed it."""
    from carta.config import load_config
    from carta.memory.capture import capture_note
    cfg_path = find_config()
    cfg = load_config(cfg_path)
    repo_root = cfg_path.parent.parent
    tags = [t.strip() for t in (args.tags or "").split(",") if t.strip()] or None
    try:
        result = capture_note(cfg, repo_root, args.text, note_type=args.type,
                              title=args.title, tags=tags,
                              about=(args.about or None))
    except (ValueError, RuntimeError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    print(f"✓ Note saved: {result['path']} → {result['collection']} "
          f"({result['chunks']} chunks)")


def cmd_export(args):
    """Bundle this project's embeddings into a portable .tar.gz for sharing."""
    from carta.config import load_config
    from carta.share import run_export
    cfg_path = find_config()
    cfg = load_config(cfg_path)
    try:
        run_export(
            cfg,
            cfg_path.parent,
            output_path=args.output,
            include_visual=not args.no_visual,
            include_sessions=getattr(args, "include_sessions", False),
            verbose=True,
        )
    except RuntimeError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


def cmd_import(args):
    """Restore a shared embeddings bundle into the local Qdrant and wire up .carta/."""
    from carta.share import run_import
    from carta import trust
    qdrant_url = getattr(args, "qdrant_url", None)
    if qdrant_url:
        qdrant_url = trust.gate_url(trust.QDRANT, qdrant_url)
    try:
        cfg_path = find_config()
        carta_dir = cfg_path.parent
        if not qdrant_url:
            from carta.config import load_config
            qdrant_url = load_config(cfg_path).get("qdrant_url")
    except FileNotFoundError:
        # Fresh machine, no local config yet — restore into ./.carta. run_import takes
        # qdrant_url from the bundled config, asking first when it is another machine.
        carta_dir = Path.cwd() / ".carta"

    def confirm_url(url: str) -> bool:
        print(f"This bundle's config names a Qdrant server on another machine: {url}\n"
              "Its collections would be uploaded there, and this project's searches and "
              "embeds would use it from now on.")
        try:
            yes = input(f"Use {url}? [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            return False
        if yes:
            trust.trust_origins([url], via="carta import")
        return yes

    def confirm_replace(names: list[str]) -> bool:
        print("These existing collections do not belong to this directory's project:\n  "
              + "\n  ".join(names))
        try:
            return input("Delete and replace them? [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            return False

    def confirm_name(why: str) -> bool:
        print(f"The project to restore as is not this directory's: {why}.\n"
              "Its searches would then use the bundle's documents too.")
        try:
            return input("Restore under that name? [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            return False

    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    try:
        summary = run_import(
            args.bundle,
            carta_dir,
            qdrant_url=qdrant_url,
            project=args.project,
            force=args.force,
            verbose=True,
            confirm_url=confirm_url if interactive else None,
            replace_project=getattr(args, "replace_project", None),
            confirm_replace=confirm_replace if interactive else None,
            confirm_name=confirm_name if interactive else None,
        )
    except (RuntimeError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    # Register the imported project so `carta status` lists it system-wide without
    # first cd-ing into it (#80). Best-effort — registration must never fail import.
    try:
        from carta.registry import register_project
        register_project(carta_dir.parent, summary["project"], summary.get("qdrant_url"))
    except Exception:
        pass


def cmd_status(args):
    """Print a quick snapshot of carta state: current project + other projects."""
    import json as _json
    from carta.config import load_config
    from carta.registry import register_project, load_registry
    from carta import status as status_mod

    check = getattr(args, "check", False)
    as_json = getattr(args, "json", False)
    color = sys.stdout.isatty() and not as_json

    try:
        cfg_path = find_config()
    except FileNotFoundError:
        cfg_path = None

    current = None
    current_path = None
    if cfg_path is not None:
        cfg = load_config(cfg_path)
        repo_root = cfg_path.parent.parent
        current_path = str(repo_root.resolve())
        name = cfg["project_name"]
        qdrant_url = cfg.get("qdrant_url")
        from carta.config import query_ollama_url
        ollama_url = query_ollama_url(cfg)
        try:
            register_project(repo_root, name, qdrant_url)
        except Exception:
            pass
        from carta import trust
        trusted = not trust.problems(cfg)
        current = status_mod.gather_project_status(
            repo_root, name=name, qdrant_url=qdrant_url,
            check=check and trusted, ollama_url=ollama_url,
        )
        current["trusted"] = trusted
    from carta.registry import registry_problem
    if registry_problem():
        print(f"Warning: {registry_problem()}. Other projects are not listed.", file=sys.stderr)

    # Candidate projects, in display order: the registry, then git worktrees of
    # every known project, then (with --scan) unregistered configs on disk. The
    # registry alone under-reports (#117): it misses worktrees, which carry their
    # own .carta/config.yaml, and any project no carta command has run in.
    #
    # Linked worktrees are then collapsed under their main checkout (#175): they
    # share its collections and their committed sidecars lag it, so a row each
    # is noise. The main row carries a count; --worktrees lists them.
    scan_root = getattr(args, "scan", None)
    show_worktrees = getattr(args, "worktrees", False)
    seen = {current_path} if current_path else set()
    candidates = []  # (path, registry_entry_or_None, source)
    parent_of = {}   # resolved linked-worktree path -> resolved main-checkout path
    laid_out = set()  # main checkouts whose worktree layout is already recorded

    def _key(path):
        try:
            return str(Path(path).resolve())
        except OSError:
            return None

    def _add(path, entry, source):
        key = _key(path)
        if key is None or key in seen:
            return
        seen.add(key)
        candidates.append((Path(key), entry, source))

    def _layout(root):
        """Record root's worktrees; queue its main checkout and linked worktrees.

        A bare repository has no main checkout (``main is None``): its linked
        worktrees are still queued (#117), as uncollapsed rows of their own.
        """
        root_key = _key(root)
        if root_key is not None and (root_key in laid_out or root_key in parent_of):
            return  # already covered by an earlier layout; skip the git spawn
        main, linked = status_mod.worktree_layout(root)
        main_key = _key(main) if main is not None else None
        if main_key is not None and main_key in laid_out:
            return
        if main_key is not None:
            laid_out.add(main_key)
        main_has_cfg = (main_key is not None
                        and status_mod.read_project_config(main_key) is not None)
        if main_has_cfg:
            _add(main_key, None, "unregistered")
        for wt in linked:
            wt_key = _key(wt)
            if wt_key is None:
                continue
            if main_has_cfg:
                parent_of[wt_key] = main_key
            _add(wt_key, None, "worktree")

    registry = sorted(load_registry(), key=lambda e: e["last_seen"], reverse=True)
    for entry in registry:
        _add(entry["path"], entry, "registered")
    roots = ([Path(current_path)] if current_path else []) + [Path(e["path"]) for e in registry]
    for root in roots:
        _layout(root)
    if scan_root:
        for found in status_mod.scan_for_projects(scan_root):
            _layout(found)
            _add(found, None, "unregistered")

    worktree_count = {}
    for child, parent in parent_of.items():
        worktree_count[parent] = worktree_count.get(parent, 0) + 1
    if current is not None:
        current["worktrees"] = worktree_count.get(current_path, 0)
        if current_path in parent_of:
            current["worktree_of"] = parent_of[current_path]

    # Display order: each project, then (with --worktrees) its linked worktrees.
    ordered = []
    linked_rows = {}
    for cand in candidates:
        key = str(cand[0])
        if key in parent_of and key != current_path:
            linked_rows.setdefault(parent_of[key], []).append(cand)
    if show_worktrees and current_path:
        ordered += linked_rows.get(current_path, [])
    for cand in candidates:
        key = str(cand[0])
        if key in parent_of:
            continue
        ordered.append(cand)
        if show_worktrees:
            ordered += linked_rows.get(key, [])

    others = []
    for path, entry, source in ordered:
        # Prefer the live config over the registry's copy: the registry records
        # the URL as of the last command, and a stale URL is what we must show.
        live = status_mod.read_project_config(path)
        name = (live[0] if live else None) or (entry or {}).get("name") or path.name
        qdrant_url = (live[1] if live else None) or (entry or {}).get("qdrant_url")
        snap = status_mod.gather_project_status(path, name=name, qdrant_url=qdrant_url)
        key = str(path)
        if key in parent_of:
            snap["source"] = "worktree"
            snap["worktree_of"] = parent_of[key]
        else:
            snap["source"] = source
            snap["worktrees"] = worktree_count.get(key, 0)
        others.append(snap)
    hidden = 0 if show_worktrees else sum(1 for k in parent_of if k != current_path)

    if check:
        # One probe per distinct endpoint, so a dead URL is flagged on every row.
        reach = {}
        for snap in others:
            snap["trusted"], url = status_mod.trusted_qdrant_url(snap["path"])
            if not snap["trusted"]:
                continue                        # not contacted
            if url and url not in reach:
                reach[url] = status_mod.probe_qdrant(url)
            snap["endpoint_reachable"] = reach.get(url) if url else None

    if as_json:
        print(_json.dumps(
            {"current": current, "others": others, "checked": bool(check)}, indent=2
        ))
        return

    if current is None and not others:
        print("Not inside a carta project, and none registered yet — "
              "run a carta command inside a project first"
              + ("." if scan_root else ", or find unregistered ones with `carta status --scan ~`."))
        return

    if current is not None:
        print(status_mod.format_current(current, color=color))
    if others:
        if current is not None:
            print()
        print(f"Other projects ({len(others)}):")
        for snap in others:
            print(status_mod.format_other(snap, color=color))
        if any(s.get("source") == "unregistered" for s in others):
            print("\n[unregistered] projects were found on disk (by --scan, or as a worktree's "
                  "main checkout); run any carta command "
                  "inside one (e.g. `carta status`) to register it.")
    if hidden:
        print(f"\n{hidden} git worktree{'s' if hidden != 1 else ''} collapsed under "
              "their main project; `carta status --worktrees` lists them.")


def _print_stale_result(result, scfg):
    if getattr(result, "judge_errors", 0):
        print(
            f"  ⚠  {result.judge_errors} judge call(s) timed out/failed — results may be "
            f"INCOMPLETE (a non-responding judge reads as 'not stale'). Raise "
            f"hooks.stale_scan.judge_timeout_s or check the Ollama judge model.",
            file=sys.stderr,
        )
    # Coverage caveats print regardless of whether anything was found. They say the
    # scan did not look everywhere — which matters MOST when it reports nothing,
    # since a budget-exhausted scan and a clean one are otherwise byte-identical.
    if result.skipped_overflow:
        print(f"  ({result.skipped_overflow} more section(s) not checked — max_judge_calls cap)", file=sys.stderr)
    if getattr(result, "candidates_truncated", 0):
        print(
            f"  ({result.candidates_truncated} retrieved candidate(s) never reached the "
            f"judge — cut by search depth before the gate)",
            file=sys.stderr,
        )
    if not result.findings:
        return
    print(f"carta stale-scan: scanned {result.scanned} doc(s)...", file=sys.stderr)
    for f in result.findings:
        section = f"Section \"{f.section}\" " if f.section and f.section != "(intro)" else ""
        print(f"  ⚠  {f.file}", file=sys.stderr)
        print(
            f"     {section}may be stale — knowledge base suggests it was replaced "
            f"({f.candidate_path}, score {f.candidate_score:.2f}).",
            file=sys.stderr,
        )
        if f.section and f.section != "(intro)":
            print(f"     Run: /doc-search \"{f.section.lstrip('# ').strip()}\"", file=sys.stderr)
    if not scfg.get("block_on_stale", False):
        print("  (warn-only; set hooks.stale_scan.block_on_stale: true to fail)", file=sys.stderr)


def _maybe_claude_md_nudge(result, scfg, repo_root):
    """One-line reminder that changed docs may have left CLAUDE.md stale. Cheap:
    no judge calls — fires only when docs were actually scanned. Fail-open."""
    try:
        if not scfg.get("claude_md_nudge", True):
            return
        from carta.hook.claude_md import claude_md_problem
        if (getattr(result, "scanned", 0) and (repo_root / "CLAUDE.md").exists()
                and claude_md_problem(repo_root) is None):
            print(
                f"  ↪ {result.scanned} doc(s) changed — CLAUDE.md may need a sync; "
                f"run /claude-md-sync (or `carta claude-md check`).",
                file=sys.stderr,
            )
    except Exception:
        pass


def cmd_claude_md(args):
    import json
    from datetime import datetime, timezone
    from carta.config import load_config
    from carta.hook import claude_md

    try:
        cfg_path = find_config()
    except FileNotFoundError:
        print(json.dumps({"scanned": False, "reason": "not a Carta repo", "findings": []}))
        sys.exit(0)
    cfg = load_config(cfg_path)
    repo_root = cfg_path.parent.parent
    action = getattr(args, "claude_md_action", None) or "check"

    if action == "record":
        now_iso = datetime.now(timezone.utc).isoformat()
        try:
            claude_md.record_sync(repo_root, now_iso)
        except Exception as e:
            print(json.dumps({"recorded": False, "reason": f"record error (fail-open): {e}"}))
            sys.exit(0)
        print(json.dumps({"recorded": True, "last_synced": now_iso}))
        sys.exit(0)

    from carta import trust
    if trust.problems(cfg):
        print(json.dumps({"scanned": False, "reason": trust.REFUSED, "findings": []}))
        sys.exit(0)
    try:
        out = claude_md.scan_claude_md(repo_root, cfg)
    except Exception as e:
        print(json.dumps({"scanned": False, "reason": f"scan error (fail-open): {e}", "findings": []}))
        sys.exit(0)
    if out.get("judge_errors"):
        print(
            f"WARNING: {out['judge_errors']} judge call(s) timed out/failed — findings may be "
            f"INCOMPLETE (a non-responding judge reads as 'not superseded'). Raise "
            f"hooks.stale_scan.judge_timeout_s or check the Ollama judge model.",
            file=sys.stderr,
        )
    print(json.dumps(out, indent=2))
    sys.exit(0)


def _graph_context():
    """Config and repo root for the graph commands. They never contact Qdrant or Ollama."""
    from carta.config import load_config
    cfg_path = find_config()
    return load_config(cfg_path), cfg_path.parent.parent


def _fmt_counts(counts: dict) -> str:
    return ", ".join(f"{name} {counts[name]:,}" for name in sorted(counts)) or "none"


def _plural(n: int, noun: str) -> str:
    return f"{n:,} {noun}" + ("" if n == 1 else "s")


def _print_cochange_capped(history: dict) -> None:
    """Say so when the pair table was full: the co-change edges are then partial."""
    if history.get("capped"):
        print(f"  history: the pair table is full; {_plural(history['capped'], 'pair')} "
              f"could not be started, so co-change edges for the files in them are missing")


def _shown(text) -> str:
    """A detail line from a report: it can quote a configured path or a file name."""
    from carta.graph.model import printable
    return printable(text or "")


def _print_cochange_build(history: dict) -> None:
    """One line on the history pass of `carta graph build`."""
    status = history.get("status")
    if status == "ok":
        cut = " (shallow clone: history is cut off, so are the counts)" if history.get(
            "shallow") else ""
        print(f"  history: {_plural(history['edges'], 'co-change edge')} from "
              f"{_plural(history['counted'], 'commit')} ({history['new_commits']:,} new, "
              f"{history['bulk']:,} skipped as bulk){cut}")
        _print_cochange_capped(history)
    elif status == "failed":
        print(f"  history: co-change edges were not updated ({_shown(history.get('detail'))}); "
              f"what the store held was kept")


def _symbols_line(symbols: dict) -> str:
    """One line on the symbol arm (#131) for `carta graph build` and `status`."""
    state = symbols.get("state", "off")
    if state == "off":
        return "symbols: off (no provider; set graph.symbols.provider to ctags or file)"
    if state == "unavailable":
        return f"symbols: no symbol edges ({_shown(symbols.get('detail'))})"
    counts = (f"{_plural(symbols.get('edges', 0), 'symbol edge')} from "
              f"{_plural(symbols.get('rows', 0), 'definition')}; identifiers: "
              f"{symbols.get('resolved', 0):,} resolved, {symbols.get('ambiguous', 0):,} "
              f"ambiguous, {symbols.get('unknown', 0):,} not in the index")
    if state == "failed":
        return (f"symbols: the index could not be loaded ({_shown(symbols.get('detail'))}); "
                f"kept {counts}")
    return f"symbols: {counts} [{_shown(symbols.get('detail'))}]"


def cmd_graph(args):
    import json
    from carta.config import ConfigError

    action = getattr(args, "graph_action", None)
    if action == "replay":
        # The eval needs no Carta config and reads git objects only; it owns
        # its own options so it can also run as `python -m carta.graph.eval.replay`.
        from carta.graph.eval.replay import main as replay_main
        sys.exit(replay_main(args.replay_args))
    if action == "holdout":
        from carta.graph.eval.holdout import main as holdout_main
        sys.exit(holdout_main(args.replay_args))
    if action not in ("build", "status"):
        print(args.graph_usage, file=sys.stderr, end="")
        sys.exit(1)
    cfg, repo_root = _graph_context()
    from carta.graph.build import build_graph, graph_status
    from carta.graph.store import StoreUnsafeError, StoreVersionError
    try:
        if action == "build":
            report = build_graph(repo_root, cfg, force=args.force,
                                 cochange=not args.no_cochange)
        else:
            report = graph_status(repo_root, cfg)
    except (ConfigError, StoreVersionError, StoreUnsafeError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return
    if not report["enabled"]:
        print("Graph arm is disabled (graph.enabled is false in .carta/config.yaml).")
        return
    size = f"{_plural(report['docs'], 'doc')}, {_plural(report['edges'], 'edge')}"
    if action == "build":
        print(f"Graph: {size} ({report['extracted']:,} re-extracted, "
              f"{report['unchanged']:,} unchanged)")
        if report["removed"]:
            print(f"  {_plural(report['removed'], 'doc')} no longer present, removed")
        ruled_out = report["skipped"] - report.get("unreadable", 0)
        if ruled_out:
            print(f"  {_plural(ruled_out, 'doc')} not read (a symbolic link, not a regular "
                  f"file, or over the size limit), skipped")
        if report.get("unreadable"):
            print(f"  {_plural(report['unreadable'], 'doc')} could not be read; what the "
                  f"store held for them was kept, and it stays stale until they can be")
        _print_cochange_build(report.get("cochange") or {})
        if report.get("symbols", {}).get("state", "off") != "off":
            print(f"  {_symbols_line(report['symbols'])}")
        return
    if not report["exists"]:
        print("No edge store yet. Run `carta graph build`.")
        return
    if report["stale_reasons"] == ["newer_schema"]:
        print("The edge store was written by a newer Carta. Upgrade Carta, or delete "
              ".carta/graph/edges.db to rebuild it.")
        return
    if report["stale_reasons"] == ["unsafe_store"]:
        print("The edge store at .carta/graph/edges.db, or a directory above it, is a "
              "symbolic link, or the file is larger than Carta opens. Carta never reads "
              "or writes such a store; remove it and run `carta graph build`.")
        return
    if report["stale_reasons"] == ["unreadable"]:
        print("The edge store at .carta/graph/edges.db cannot be read (damaged, or not a "
              "store). It was left as found; run `carta graph build` to rebuild it.")
        return
    if report["stale"]:
        state = f"stale ({', '.join(report['stale_reasons'])}); run `carta graph build`"
    else:
        state = "up to date"
    print(f"Graph: {size}, {state}")
    print(f"  by kind: {_fmt_counts(report['by_kind'])}")
    print(f"  by target: {_fmt_counts(report['by_dst_type'])}")
    print(f"  schema {report['schema_version']}, mention extractor "
          f"{report['extractor_version']}")
    print(f"  digest {report['digest']}")
    history = report.get("cochange") or {}
    if history.get("enabled"):
        print(f"  history: co-change edges from {_plural(history['commits'], 'mainline commit')}"
              + (f", up to {history['head'][:12]}" if history.get("head") else ""))
        _print_cochange_capped(history)
    print(f"  {_symbols_line(report.get('symbols', {}))}")


def cmd_impact(args):
    import json
    from carta.config import ConfigError

    cfg, repo_root = _graph_context()
    from carta.graph.query import ImpactError, format_impact, run_impact
    kinds = None
    if args.kinds:
        kinds = [k.strip() for k in args.kinds.split(",") if k.strip()]
    try:
        result = run_impact(
            repo_root, cfg, paths=args.paths, diff=args.diff, top=args.top, kinds=kinds,
            include_docs=args.include_docs, min_score=args.min_score,
            build=not args.no_build, cwd=Path.cwd(),
        )
    except (ImpactError, ConfigError) as e:
        print(f"Error: {e}", file=sys.stderr)
        if not args.paths and args.diff is None:
            print(args.impact_usage, file=sys.stderr, end="")
        sys.exit(1)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(format_impact(result))


def cmd_recall(args):
    """Search past sessions: `carta recall` (see carta/sessions/cli.py)."""
    from carta.sessions.cli import run_recall
    run_recall(args)


def cmd_auth(args):
    """Machine-local keys for a remote Qdrant/Ollama (carta.auth, #192)."""
    from carta.auth import run
    run(args)


def cmd_trust(args):
    """Which servers on other machines Carta may use (carta.trust)."""
    from carta.trust import run
    run(args)


def cmd_sessions(args):
    """Session memory: `carta sessions index` (see carta/sessions/cli.py)."""
    from carta.sessions.cli import run
    run(args)


def cmd_hook(args):
    import subprocess as _subprocess

    action = getattr(args, "hook_action", None)

    # install/uninstall need only the git root — NOT a full Carta setup, so a
    # user can install the hook before/independent of `carta init`.
    if action == "install":
        from carta.hook.git_hook import install_hook, uninstall_hook
        try:
            repo_root = Path(_subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                capture_output=True, text=True, check=True,
            ).stdout.strip())
        except (_subprocess.CalledProcessError, FileNotFoundError):
            print("Not a git repository.", file=sys.stderr)
            sys.exit(1)
        stage = args.stage
        if getattr(args, "uninstall", False):
            print(f"carta hook ({stage}): {uninstall_hook(repo_root, stage)}")
            return
        try:
            status = install_hook(repo_root, stage)
        except FileExistsError as e:
            print(str(e), file=sys.stderr)
            sys.exit(1)
        print(f"carta hook ({stage}): {status} → .git/hooks/{stage}")
        return

    if action == "check":
        from carta.config import load_config
        from carta.hook import stale_scan
        try:
            cfg_path = find_config()
        except FileNotFoundError:
            sys.exit(0)  # not a Carta repo → nothing to check, fail-open
        cfg = load_config(cfg_path)
        repo_root = cfg_path.parent.parent
        scfg = cfg.get("hooks", {}).get("stale_scan", {})
        if not scfg.get("enabled", True):
            sys.exit(0)
        stage = args.stage
        diff = getattr(args, "diff", None)
        from carta import trust
        if diff is not None and trust.interactive():
            trust.gate(cfg, fatal=False)    # a person runs --diff; git runs the rest
        elif diff is not None:
            trust.gate(None)
        if trust.problems(cfg):
            print(f"carta stale-scan: skipped, {trust.REFUSED}", file=sys.stderr)
            sys.exit(0)
        try:
            if diff is not None:
                range_spec = diff or f"{stale_scan._default_branch(repo_root)}...HEAD"
                docs = stale_scan.collect_range(repo_root, cfg, range_spec)
            elif stage == "pre-commit":
                docs = stale_scan.collect_staged(repo_root, cfg)
            else:
                stdin_lines = [] if sys.stdin.isatty() else sys.stdin.read().splitlines()
                docs = stale_scan.collect_pushed(repo_root, cfg, stdin_lines)
        except Exception as e:
            print(f"carta stale-scan: collection error (fail-open): {e}", file=sys.stderr)
            sys.exit(0)
        if not docs:
            sys.exit(0)
        try:
            result = stale_scan.run_stale_scan(repo_root, cfg, docs)
        except Exception as e:
            print(f"carta stale-scan: scan error (fail-open): {e}", file=sys.stderr)
            sys.exit(0)
        _print_stale_result(result, scfg)
        _maybe_claude_md_nudge(result, scfg, repo_root)
        fail = getattr(args, "fail_on_stale", False) or scfg.get("block_on_stale", False)
        if result.findings and fail:
            sys.exit(1)
        sys.exit(0)

    if action == "explain":
        from carta.config import load_config
        from carta.hook.explain import explain
        try:
            cfg_path = find_config()
        except FileNotFoundError:
            print("Not a Carta project (no .carta/config.yaml found).", file=sys.stderr)
            sys.exit(1)
        cfg = load_config(cfg_path)
        sys.exit(explain(args.prompt, cfg, cfg_path.parent.parent, as_json=args.json,
                         health_probe=args.probe))

    print("usage: carta hook {install,check,explain} [--stage pre-push|pre-commit]", file=sys.stderr)
    sys.exit(1)


def build_parser() -> argparse.ArgumentParser:
    """The ``carta`` argument parser: every subcommand and its flags."""
    parser = argparse.ArgumentParser(prog="carta")
    parser.add_argument("--version", action="version", version=f"carta {__version__}")
    sub = parser.add_subparsers(dest="command")

    init_p = sub.add_parser("init", help="Initialize Carta in the current project")
    init_p.add_argument(
        "--skip-skills",
        action="store_true",
        help="Do not install Carta skills to ~/.claude/skills or .claude/skills",
    )
    sub.add_parser("scan", help="Structural doc scan to .carta/scan-results.json (no LLM)")
    embed_p = sub.add_parser("embed", help="Embed pending and changed documents into Qdrant")
    embed_p.add_argument(
        "files",
        nargs="*",
        help="Specific file(s) to embed immediately (skips the discovery scan)",
    )
    embed_p.add_argument(
        "--timeout",
        type=int,
        metavar="SECONDS",
        help="Per-file timeout for embedding. Overrides embed.file_timeout_s in config.",
    )
    embed_p.add_argument(
        "--no-tune",
        action="store_true",
        help="Skip the RAM-based vision_workers tuning prompt.",
    )
    embed_p.add_argument(
        "--visual",
        action="store_true",
        help="Run the slow visual pass: drain visual_pending pages (OCR text + ColPali).",
    )
    embed_p.add_argument(
        "--ocr-only",
        action="store_true",
        help="With --visual: do only the pages that need no figure model, and leave "
             "drawings and pages with images pending.",
    )
    embed_p.add_argument(
        "--retry-failed",
        action="store_true",
        help="With --visual: first re-queue pages whose image descriptions failed "
             "in an earlier drain (recorded as visual_failed in the sidecar).",
    )
    embed_p.add_argument(
        "--if-due",
        action="store_true",
        help="For a scheduler (see docs/scheduled-embed.md): do nothing when the last run is "
             "newer than embed.if_due_interval_hours, nothing changed, or an embed is "
             "already running. Prints only problems.",
    )
    embed_p.add_argument(
        "--redo-repeated",
        action="store_true",
        help="With --visual: first re-queue pages whose stored OCR text is one phrase "
             "repeated over and over. A page's old text is replaced only once its new "
             "text is stored.",
    )
    embed_p.add_argument(
        "--repair",
        action="store_true",
        help="Detect and repair corpus-integrity issues (point-ID collisions, "
             "empty chunks, count mismatches), then exit.",
    )
    embed_p.add_argument(
        "--purge-orphans",
        action="store_true",
        help="List the text points of deleted documents (no source and no sidecar, "
             "deleted on this branch's history), ask, delete them, then exit.",
    )
    embed_p.add_argument(
        "--include-unverified",
        action="store_true",
        help="With --purge-orphans: also delete the points of missing files git has no "
             "record of (never committed, or cut off by a shallow clone).",
    )
    embed_p.add_argument("--yes", "-y", action="store_true",
                         help="With --purge-orphans: delete without asking.")

    audit_p = sub.add_parser(
        "audit",
        help="Detect inconsistencies in embed pipeline and write JSON report"
    )
    audit_p.add_argument(
        "--output",
        default="audit-report.json",
        help="Output path for JSON report (default: audit-report.json)"
    )
    audit_p.set_defaults(func=cmd_audit)

    # Doctor command with options
    doctor_p = sub.add_parser("doctor", help="Diagnose Carta installation and environment")
    doctor_p.add_argument("--fix", action="store_true", help="Attempt to auto-fix issues")
    doctor_p.add_argument("--yes", "-y", action="store_true", help="Auto-confirm fixes without prompting")
    doctor_p.add_argument("--verbose", "-v", action="store_true", help="Show detailed output")
    doctor_p.add_argument("--json", action="store_true", help="Output in JSON format")
    doctor_p.add_argument("--no-probe", action="store_true",
                          help="Skip the judge latency probes (one live judge call per enabled judge)")
    
    search_p = sub.add_parser("search", help="Semantic search over embedded documents")
    search_p.add_argument("query", nargs="+")
    search_p.add_argument(
        "--hops",
        type=int,
        default=0,
        metavar="N",
        help=(
            "After returning semantic results, also return docs linked via related: "
            "within N hops of each result (default: 0 = no graph expansion)"
        ),
    )
    search_p.add_argument(
        "--hypothetical", metavar="TEXT",
        help="A short passage phrased the way the docs would state the answer (your best "
             "guess; it need not be correct). Blended into the semantic match (HyDE) to "
             "find documents worded differently from the question; keywords still match "
             "on the query unless --hyde-sparse.",
    )
    search_p.add_argument(
        "--hyde-sparse", action=argparse.BooleanOptionalAction, default=None,
        help="Also add the --hypothetical to the keyword (BM25) query, with the query "
             "weighted search.hyde.sparse_query_repeat times (default 1). Overrides "
             "search.hyde.sparse (default off). No effect without --hypothetical.",
    )
    search_p.add_argument(
        "--trace", metavar="SUBSTRING",
        help="Print per-stage retrieval ranks for documents whose path matches "
             "SUBSTRING, and name the narrowing that dropped it — fusion, dedup, "
             "rerank, the visual cap, or falling below top_n. Distinguishes a "
             "ranking loss from a document that was never retrieved at all.",
    )

    flag_p = sub.add_parser(
        "flag", help="Mark a document high-priority for deep visual scanning"
    )
    flag_p.add_argument("path", nargs="?", help="Repo-relative source path (omit to list flags)")
    flag_p.add_argument("--reason", help="One-line reason (required when flagging)")
    flag_p.add_argument("--clear", action="store_true", help="Remove the flag")

    focus_p = sub.add_parser(
        "focus",
        help="Go deep in one file: page-anchored passages, or an outline (omit the query)")
    focus_p.add_argument("query", nargs="*",
                         help="Query to search within the file; omit for a section/page outline")
    focus_p.add_argument("--source", required=True, metavar="PATH",
                         help="Repo-relative file path (the 'source' from a carta search result)")
    focus_p.add_argument("--limit", type=int, default=15,
                         help="Max passages to return (default 15)")

    eval_p = sub.add_parser(
        "eval", help="Score retrieval quality against an eval set",
        description="`carta eval <set.yaml>` scores a substring eval set (recall@k, MRR). "
                    "`carta eval recall <queries.yaml>` scores named sources per query "
                    "(hit@1, hit@5, MRR, the rank of each expected source) and can gate "
                    "a run with --min-hit5; see carta/eval/datasets/recall-example.yaml.")
    eval_p.add_argument("eval_path", metavar="recall|PATH",
                        help="`recall` followed by a queries file, or a substring eval-set "
                             "YAML (see carta/eval/datasets/example.yaml)")
    eval_p.add_argument("recall_path", nargs="?", metavar="QUERIES",
                        help="with `recall`: the queries YAML")
    eval_p.add_argument("-k", type=int, default=None,
                        help="top-k cutoff (default 5; 10 for `eval recall`, where MRR is MRR@k)")
    eval_p.add_argument("--json", metavar="PATH", nargs="?", const="-",
                        help="write the full metrics (incl. per-query ranks) as JSON to PATH; "
                             "with no PATH, print only the JSON to stdout")
    eval_p.add_argument("--sessions", action="store_true",
                        help="Score against past sessions (carta recall) instead of docs; "
                             "implied by `target: sessions` in the eval set")
    eval_p.add_argument("--min-hit5", type=float, default=None, metavar="FRACTION",
                        help="`eval recall` only: exit 3 when overall hit@5 is below this "
                             "(0-1), to gate CI or a scheduled run")
    eval_p.add_argument("--compare", metavar="BASELINE_JSON", default=None,
                        help="pair this run with a saved `--json` result of the same eval set "
                             "and report each metric's paired-bootstrap 95%% CI on the "
                             "per-query difference, overall and per `slice:` (seed 0)")
    eval_p.add_argument("--hook", action="store_true",
                        help="`eval recall` only: search docs with the proactive-recall "
                             "hook's config (no reranker, no ColPali) instead of "
                             "`carta search`'s")

    remember_p = sub.add_parser(
        "remember",
        help="Save a project note (quirk/bug-note/helpful-note) and embed it",
    )
    remember_p.add_argument("text", help="The note text")
    remember_p.add_argument(
        "--type", choices=["quirk", "bug-note", "helpful-note"],
        default="helpful-note", help="Note type (default: helpful-note)",
    )
    remember_p.add_argument("--title", default="", help="Optional title (drives the filename slug)")
    remember_p.add_argument("--tags", default="", help="Comma-separated tags")
    remember_p.add_argument(
        "--about", default="",
        help="Path of the file this note is about (recorded in frontmatter)")

    update_p = sub.add_parser("update", help="Update carta to the latest version")
    update_p.add_argument("--check", action="store_true", help="Show available version without upgrading")
    update_p.add_argument("--yes", "-y", action="store_true", help="Skip confirmation prompt")

    statusline_p = sub.add_parser(
        "statusline",
        help="Print the embed-progress status-line segment (or --install/--uninstall wiring)",
    )
    statusline_grp = statusline_p.add_mutually_exclusive_group()
    statusline_grp.add_argument(
        "--install", action="store_true",
        help="Wire the carta segment into your Claude Code status-line script",
    )
    statusline_grp.add_argument(
        "--uninstall", action="store_true",
        help="Remove the carta segment from your status-line script",
    )

    export_p = sub.add_parser(
        "export",
        help="Bundle this project's embeddings into a portable .tar.gz to share",
    )
    export_p.add_argument(
        "-o", "--output", metavar="PATH",
        help="Output bundle path (default: ./carta-<project>-<date>.tar.gz)",
    )
    export_p.add_argument(
        "--no-visual", action="store_true",
        help="Exclude the _visual (ColPali) collection from the bundle",
    )
    export_p.add_argument(
        "--include-sessions", action="store_true",
        help="Also bundle session-memory collections (left out by default: they hold "
             "transcript text)",
    )

    import_p = sub.add_parser(
        "import",
        help="Restore a shared embeddings bundle into the local Qdrant",
    )
    import_p.add_argument("bundle", help="Path to a carta export .tar.gz bundle")
    import_p.add_argument(
        "--project", metavar="NAME",
        help="Restore under a different project name (rewrites collection names)",
    )
    import_p.add_argument(
        "--qdrant-url", metavar="URL",
        help="Qdrant server to restore into (default: this project's config, else the "
             "bundle's; a bundle's server on another machine needs your confirmation)",
    )
    import_p.add_argument(
        "--force", action="store_true",
        help="Overwrite this project's collections if they already exist",
    )
    import_p.add_argument(
        "--replace-project", metavar="NAME",
        help="With --force: also allow replacing existing collections of project NAME when "
             "it is not this directory's project (otherwise import asks)",
    )

    status_p = sub.add_parser(
        "status",
        help="Show carta status for this project and other known projects",
    )
    status_p.add_argument(
        "--check", action="store_true",
        help="Also query Qdrant/Ollama for the current project (live counts + health) "
             "and probe every other project's Qdrant endpoint",
    )
    status_p.add_argument(
        "--json", action="store_true", help="Output status as JSON",
    )
    status_p.add_argument(
        "--worktrees", action="store_true",
        help="List each git worktree of a project as its own row (default: collapse "
             "them into a count on the main project's row)",
    )
    status_p.add_argument(
        "--scan", metavar="ROOT", nargs="?", const="~", default=None,
        help="Also walk ROOT (default: your home directory) for .carta/config.yaml "
             "files the registry does not know about",
    )

    claude_md_p = sub.add_parser("claude-md", help="Sync CLAUDE.md against the docs graph")
    cm_sub = claude_md_p.add_subparsers(dest="claude_md_action")
    cm_sub.add_parser("check", help="Report CLAUDE.md sections the docs have superseded (JSON)")
    cm_sub.add_parser("record", help="Re-hash sections and stamp last_synced after a sync")
    claude_md_p.set_defaults(func=cmd_claude_md)

    hook_p = sub.add_parser("hook", help="Manage Carta git hooks; explain the recall hook")
    hook_sub = hook_p.add_subparsers(dest="hook_action")
    hook_explain = hook_sub.add_parser(
        "explain", help="Show why the recall hook would or would not inject for a prompt")
    hook_explain.add_argument("prompt", help="The prompt to evaluate")
    hook_explain.add_argument("--json", action="store_true", help="Output in JSON format")
    hook_explain.add_argument("--probe", action="store_true",
                              help="Also time a judge call against judge_timeout_s")
    hook_install = hook_sub.add_parser("install", help="Install/remove the managed git hook")
    hook_install.add_argument("--stage", choices=["pre-push", "pre-commit"], default="pre-push")
    hook_install.add_argument("--uninstall", action="store_true", help="Remove the managed hook")
    hook_check = hook_sub.add_parser("check", help="Run the stale-reference scan (used by the git shim)")
    hook_check.add_argument("--stage", choices=["pre-push", "pre-commit"], default="pre-push")
    hook_check.add_argument(
        "--diff", nargs="?", const="", default=None, metavar="RANGE",
        help="Scan docs changed across a git range instead of staged/pushed "
             "(bare --diff uses <default-branch>...HEAD)",
    )
    hook_check.add_argument(
        "--fail-on-stale", action="store_true",
        help="Exit 1 if any stale finding (default: warn-only, exit 0)",
    )

    graph_p = sub.add_parser(
        "graph", help="The deterministic graph arm: doc-to-source mention edges")
    graph_sub = graph_p.add_subparsers(dest="graph_action")
    graph_build = graph_sub.add_parser(
        "build", help="Bring the edge store up to date (incremental by content hash)")
    graph_build.add_argument(
        "--force", action="store_true", help="Re-extract every doc, changed or not")
    graph_build.add_argument(
        "--no-cochange", action="store_true",
        help="Skip the git-history pass this run (stored co-change edges are left as they "
             "are; graph.cochange.enabled turns it off for good)")
    graph_build.add_argument("--json", action="store_true", help="Print the build report as JSON")
    graph_status = graph_sub.add_parser(
        "status", help="Describe the edge store and whether it is stale (never builds)")
    graph_status.add_argument("--json", action="store_true", help="Print the status as JSON")
    graph_replay = graph_sub.add_parser(
        "replay", add_help=False,
        help="Score the graph arm against this repository's history (PR replay); "
             "`carta graph replay --help` lists its options")
    graph_sub.add_parser(
        "holdout", add_help=False,
        help="Temporal holdout for co-change edges: build before a cut, predict the files "
             "of later commits; `carta graph holdout --help` lists its options")
    graph_p.set_defaults(graph_usage=graph_p.format_usage())

    impact_p = sub.add_parser(
        "impact", help="Which docs describe these files? (reverse lookup over mention edges)")
    impact_p.add_argument(
        "paths", nargs="*", metavar="PATH",
        help="Repo paths that changed; a trailing / asks about everything under a directory")
    impact_p.add_argument(
        "--diff", nargs="?", const="", default=None, metavar="RANGE",
        help="Take the paths from a git range instead "
             "(bare --diff uses <default-branch>...HEAD)",
    )
    impact_p.add_argument("--top", type=int, default=None, metavar="N",
                          help="How many docs to return (default: graph.impact.top)")
    impact_p.add_argument("--kinds", default=None, metavar="K[,K...]",
                          help="Edge kinds to read (default: graph.impact.kinds)")
    impact_p.add_argument("--include-docs", action="store_true",
                          help="With --diff: also query the docs the range changed")
    impact_p.add_argument("--min-score", type=float, default=None, metavar="X",
                          help="Drop docs scoring below X (default: graph.impact.min_score)")
    impact_p.add_argument("--no-build", action="store_true",
                          help="Query the edge store as it is, without updating it first")
    impact_p.add_argument("--json", action="store_true", help="Print the result as JSON")
    impact_p.set_defaults(impact_usage=impact_p.format_usage())

    from carta.auth import add_parser as _add_auth_parser
    _add_auth_parser(sub)
    from carta.trust import add_parser as _add_trust_parser
    _add_trust_parser(sub)

    from carta.sessions.cli import add_parser as _add_sessions_parser
    from carta.sessions.cli import add_recall_parser as _add_recall_parser
    _add_sessions_parser(sub)
    _add_recall_parser(sub)
    return parser


# Subcommand -> handler. Each handler takes the parsed args; main() turns what
# escapes it into an exit code.
COMMANDS = {
    "init": cmd_init,
    "scan": cmd_scan,
    "embed": cmd_embed,
    "search": cmd_search,
    "flag": cmd_flag,
    "focus": cmd_focus,
    "audit": cmd_audit,
    "doctor": cmd_doctor,
    "eval": cmd_eval,
    "remember": cmd_remember,
    "update": cmd_update,
    "statusline": cmd_statusline,
    "export": cmd_export,
    "import": cmd_import,
    "status": cmd_status,
    "hook": cmd_hook,
    "claude-md": cmd_claude_md,
    "graph": cmd_graph,
    "impact": cmd_impact,
    "sessions": cmd_sessions,
    "auth": cmd_auth,
    "trust": cmd_trust,
    "recall": cmd_recall,
}


def main():
    parser = build_parser()

    # `graph replay` owns its options (it also runs as a module), so they are
    # passed through untouched; every other command rejects unknown arguments.
    args, extra = parser.parse_known_args()
    if args.command == "graph" and getattr(args, "graph_action", None) in ("replay", "holdout"):
        args.replay_args = extra
    elif extra:
        parser.error("unrecognized arguments: " + " ".join(extra))

    if args.command not in COMMANDS:
        parser.print_help()
        sys.exit(1)

    try:
        _trust_gate(args)
        COMMANDS[args.command](args)
    except KeyboardInterrupt:
        sys.exit(130)
    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        label = type(e).__name__
        print(f"Error ({label}): {e}", file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    main()
