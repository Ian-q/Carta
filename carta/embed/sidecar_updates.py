"""Sidecar lifecycle during an embed run.

Atomic sidecar merges, the lifecycle fields of a re-embed (generation, hash,
version history), stale-flagging the previous generation, ``file_hash``
backfill, healing sidecars that lack ``current_path``, and the one-off
migrations of legacy co-located and extension-stripped sidecars.
"""

import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from carta.config import collection_for_doc_type
from carta.embed.containment import write_problem
from carta.embed.discovery import _SUPPORTED_EXTENSIONS
from carta.embed.filetypes import EMBEDDABLE_SUFFIXES
from carta.embed.induct import read_sidecar, sidecar_path, legacy_candidates, SPREADSHEET_SUFFIXES
from carta.embed.lifecycle import compute_file_hash, mark_sidecar_stale
from carta.embed.sidecar_io import SidecarUnreadable, load_sidecar_for_update, write_yaml_atomic
from carta.embed.sidecar_walk import find_junk_sidecars, iter_sidecar_files
from carta.embed.staleness import UNHASHED_UNCHANGED
from carta.embed.visual_queue import VISUAL_DONE_KEY, VISUAL_REDO_KEY
from carta.graph.paths import is_excluded_rel


def _update_sidecar(sidecar_path: Path, updates: dict) -> None:
    """Merge updates into a sidecar file, atomically (#182).

    A missing sidecar is created from ``updates``. One that exists but cannot be
    read raises ``SidecarUnreadable`` (naming the file) and is left untouched:
    writing back only ``updates`` would drop ``sidecar_id``, ``current_path``
    and the generation history.
    """
    data = load_sidecar_for_update(sidecar_path)
    data.update(updates)
    write_yaml_atomic(sidecar_path, data)


def _reembed_lifecycle_updates(file_path: Path, sidecar_data: dict, cfg: dict,
                               current_hash: str, now: datetime) -> dict:
    """Sidecar lifecycle fields for re-embedding a file as a new generation.

    Shared by ``run_embed_file`` and ``run_embed``'s changed-file pass so a
    re-embed means the same thing on every surface. VISUAL_DONE_KEY is reset to
    [] so pass-1 re-queues image-heavy pages and the visual drainer re-processes
    them; VISUAL_PENDING_KEY is left alone (pass-1's fresh queuing merges into
    it and stale pending pages re-drain idempotently). "status" and
    "stale_as_of" are NOT set here — they follow what the embed returns.
    """
    new_generation = int(sidecar_data.get("generation") or 0) + 1
    version_history = list(sidecar_data.get("version_history") or [])
    version_history.append({
        "hash": current_hash,
        "generation": new_generation,
        "indexed_at": now.isoformat(),
    })
    max_gens = cfg.get("embed", {}).get("max_generations", 2)
    if len(version_history) > max_gens:
        version_history = version_history[-max_gens:]
    return {
        "generation": new_generation,
        "file_hash": current_hash,
        "file_mtime": os.path.getmtime(str(file_path)),
        "last_hash_check_at": now.isoformat(),
        "version_history": version_history,
        VISUAL_DONE_KEY: [],
        VISUAL_REDO_KEY: [],  # the page content changed: redo everything (#229)
    }


def _flag_previous_generation(client, cfg: dict, sidecar_data: dict, count: int,
                              now: datetime, new_generation: int, name: str) -> None:
    """After a re-embed wrote replacement points, flag whatever older generation
    survives as stale — never the generation just written (#96). Best-effort:
    the new points already exist, so a failure here must not fail the embed.
    Matched by source path (#219); a sidecar without current_path is skipped."""
    rel = sidecar_data.get("current_path")
    if count <= 0 or not rel:
        return
    try:
        mark_sidecar_stale(
            client, collection_for_doc_type(cfg, sidecar_data.get("doc_type", "unknown")),
            rel, now,
            exclude_generation=new_generation,
        )
    except Exception as exc:
        print(
            f"Warning: could not stale-flag the previous generation of {name}: {exc}",
            file=sys.stderr, flush=True,
        )


def _backfill_file_hashes(repo_root: Path, entries) -> int:
    """Stamp file_hash on hashless sidecars whose file is untouched since embed.

    The indexed content is the current content (mtime unchanged), so recording
    its hash now is exact and costs no re-embed. Returns how many were stamped.
    """
    n = 0
    now = datetime.now(timezone.utc).isoformat()
    for e in entries:
        if e.kind != UNHASHED_UNCHANGED:
            continue
        try:
            h = compute_file_hash(e.source)
        except OSError:
            continue
        try:
            _update_sidecar(e.sidecar_path, {"file_hash": h, "last_hash_check_at": now})
        except SidecarUnreadable as exc:
            print(f"Warning: {exc}", file=sys.stderr, flush=True)
            continue
        n += 1
    return n


def _heal_sidecar_current_paths(repo_root: Path, verbose: bool = False) -> int:
    """Add current_path to sidecars under .carta/sidecars/ that are missing the field."""
    healed = 0
    sidecars_root = repo_root / ".carta" / "sidecars"
    if not sidecars_root.exists():
        return healed
    for sc_path in iter_sidecar_files(repo_root):
        data = read_sidecar(sc_path)
        if data is None or "current_path" in data:
            continue
        # Infer source path from sidecar's mirror position
        rel_from_sidecars = sc_path.relative_to(sidecars_root)
        stem = sc_path.name.replace(".embed-meta.yaml", "")
        parent_dirs = rel_from_sidecars.parent
        # Extension-preserving sidecars (docs/foo.md.embed-meta.yaml, #89) carry
        # the full source filename in the stem — resolve directly.
        direct = repo_root / parent_dirs / stem
        if Path(stem).suffix.lower() in EMBEDDABLE_SUFFIXES and direct.is_file():
            data["current_path"] = str(parent_dirs / stem)
            _update_sidecar(sc_path, data)
            healed += 1
            continue
        if Path(stem).suffix.lower() in SPREADSHEET_SUFFIXES:
            continue
        # Legacy extension-stripped name: adopt only the ONE same-stem source it
        # can belong to. With docs/foo.md and docs/foo.pdf both present the owner
        # is unknown; guessing would bind one file's embed state to the other.
        # Spreadsheets never had a stripped name, so they are never candidates.
        candidates = [c for c in legacy_candidates(rel_from_sidecars, repo_root)
                      if c.suffix.lower() in EMBEDDABLE_SUFFIXES]
        if len(candidates) == 1:
            data["current_path"] = str(candidates[0])
            _update_sidecar(sc_path, data)
            healed += 1
    if verbose and healed:
        print(f"carta embed: healed {healed} sidecar(s) missing current_path", flush=True)
    return healed


# Directory names the legacy migration never enters: Carta's own state, git
# internals and worktree checkouts (each carries its own tracked .carta/sidecars/),
# Claude Code's worktrees, vendored packages.
_MIGRATE_PRUNE_DIRS = frozenset({".carta", ".claude", ".worktrees", ".git", "node_modules"})


def _legacy_sidecar_source(sc_path: Path) -> Optional[Path]:
    """The source a co-located legacy sidecar sits beside, or None when there is none."""
    stem = sc_path.name[: -len(".embed-meta.yaml")]
    if Path(stem).suffix.lower() in SPREADSHEET_SUFFIXES:
        candidate = sc_path.parent / stem
        return candidate if candidate.is_file() else None
    for ext in _SUPPORTED_EXTENSIONS:
        if ext in SPREADSHEET_SUFFIXES:
            continue
        candidate = sc_path.parent / f"{stem}{ext}"
        if candidate.is_file():
            return candidate
    return None


def _migrate_sidecar_names(repo_root: Path, verbose: bool = False) -> None:
    """Rename legacy extension-stripped sidecars (#89); one stderr line for the rest.

    Never fails the embed: readers fall back to legacy names anyway.
    """
    from carta.embed.sidecar_names import migrate_sidecar_names
    try:
        out = migrate_sidecar_names(repo_root, verbose=verbose)
    except OSError as e:
        print(f"carta embed: sidecar rename skipped ({e})", file=sys.stderr, flush=True)
        return
    n = len(out["ambiguous"]) + len(out["conflicts"])
    if n:
        print(f"carta embed: {n} legacy-named sidecar(s) left in place (ambiguous or "
              f"already renamed) — `carta doctor` lists them", file=sys.stderr, flush=True)


def _warn_junk_sidecars(repo_root: Path) -> None:
    """One stderr line when ``.carta/sidecars/`` holds nested or junk-name sidecars.

    Every reader ignores them; the warning keeps a pile-up visible (a project
    once accumulated tens of thousands of nested worktree copies unnoticed).
    """
    try:
        junk = find_junk_sidecars(repo_root)
    except OSError:
        return
    n = len(junk["nested"]) + len(junk["junk_name"])
    if n:
        print(f"carta embed: ignoring {n} nested/junk sidecar(s) under .carta/sidecars/ "
              f"— run `carta doctor --fix` to quarantine them", file=sys.stderr, flush=True)


def migrate_sidecars(repo_root: Path, verbose: bool = False, cfg: Optional[dict] = None) -> int:
    """Move genuine legacy co-located sidecars into ``.carta/sidecars/``. Returns count moved.

    Before 0.10 a sidecar sat next to its source (``docs/chip.embed-meta.yaml``
    beside ``docs/chip.pdf``). This one-off migration is fenced so it can only
    touch that shape in this checkout:

    * it never enters a directory named ``.carta``, ``.claude``, ``.worktrees``,
      ``.git`` or ``node_modules``, nor any directory holding a ``.git`` file or
      dir (a git worktree, submodule or nested repo — their sidecars are theirs),
      nor a path excluded by ``excluded_paths`` or the always-excluded dirs;
    * it moves a sidecar only when its source file sits beside it;
    * it never deletes: when the canonical sidecar already exists the co-located
      copy is left in place (and reported with ``verbose``).

    Unfenced, it swept every worktree's tracked ``.carta/sidecars/`` into the main
    tree as nested junk and deleted them from the worktrees.
    """
    repo_root = Path(repo_root)
    excluded = list((cfg or {}).get("excluded_paths", []) or [])
    moved = 0
    for dirpath, dirnames, filenames in os.walk(repo_root):
        cur = Path(dirpath)
        rel_dir = cur.relative_to(repo_root).as_posix() if cur != repo_root else ""
        keep = []
        for d in sorted(dirnames):
            if d in _MIGRATE_PRUNE_DIRS:
                continue
            child = cur / d
            if (child / ".git").exists():
                continue  # nested worktree / submodule / repo root
            rel = f"{rel_dir}/{d}" if rel_dir else d
            if is_excluded_rel(rel + "/", excluded) or is_excluded_rel(rel, excluded):
                continue
            keep.append(d)
        dirnames[:] = keep
        for name in sorted(filenames):
            if not name.endswith(".embed-meta.yaml"):
                continue
            old_path = cur / name
            source = _legacy_sidecar_source(old_path)
            if source is None:
                continue  # not a co-located sidecar: leave it alone
            src_rel = source.relative_to(repo_root).as_posix()
            if is_excluded_rel(src_rel, excluded):
                continue
            new_path = sidecar_path(source, repo_root)
            if new_path.exists():
                if verbose:
                    print(f"  legacy sidecar left in place (canonical exists): "
                          f"{old_path.relative_to(repo_root)}", flush=True)
                continue
            why = write_problem(repo_root, new_path, cfg)
            if why:
                print(f"Warning: legacy sidecar left in place: {why}", file=sys.stderr, flush=True)
                continue
            new_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old_path), str(new_path))
            if verbose:
                print(f"  migrated: {old_path.relative_to(repo_root)} → "
                      f"{new_path.relative_to(repo_root)}", flush=True)
            moved += 1
    return moved
