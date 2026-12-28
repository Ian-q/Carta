"""Which source files the embed run picks up.

Auto-induction's walk over ``docs_root``, the re-pickable sidecars awaiting
(re-)embedding, Git LFS pointer detection and orphaned-sidecar detection.
"""

import os
from pathlib import Path
from typing import Iterator, Optional

from carta.embed.containment import SourceGuard
from carta.embed.filetypes import EMBEDDABLE_SUFFIXES, EMBEDDABLE_SUFFIXES_ORDERED
from carta.embed.induct import checked_sidecar, read_sidecar, iter_canonical_sidecars
from carta.embed.sidecar_walk import iter_sidecar_files
from carta.embed.staleness import REPICKABLE_STATUSES
from carta.graph.paths import is_excluded_rel


# Derived from the single source in carta/embed/filetypes.py (#97).
_SUPPORTED_EXTENSIONS = list(EMBEDDABLE_SUFFIXES_ORDERED)
_SUPPORTED_EXTENSIONS_SET = EMBEDDABLE_SUFFIXES


def _iter_inductable_files(docs_root: Path, repo_root: Optional[Path] = None,
                           excluded_paths=()) -> Iterator[Path]:
    """Yield supported source files under docs_root, matching extensions
    case-insensitively so uppercase ``.PDF`` (and ``.MD``) are found like ``.pdf``.

    The scanner's induction check already lowercases suffixes
    (``check_embed_induction_needed``), so a case-sensitive ``rglob("*.pdf")`` here
    left uppercase-extension files perpetually flagged "needs induction" yet never
    auto-inducted — embeddable only via an explicit ``carta embed <file>``.

    Exclusions use the scanner's rule (``carta.graph.paths.is_excluded_rel``,
    paths relative to ``repo_root``, default ``docs_root``): the config's
    ``excluded_paths``, the always-excluded dirs (worktrees, venvs, build output)
    and junk names (``~$book.xlsx`` Office locks, ``._*`` AppleDouble files), which
    apply even when ``excluded_paths`` is empty. ``.carta`` and ``.git`` dirs are
    never sources.
    """
    base = Path(docs_root)
    if repo_root is not None and Path(repo_root) in (base, *base.parents):
        base = Path(repo_root)
    excluded = list(excluded_paths or [])
    for dirpath, dirnames, filenames in os.walk(docs_root):
        cur = Path(dirpath)
        rel_dir = cur.relative_to(base).as_posix() if cur != base else ""
        keep = []
        for d in sorted(dirnames):
            if d in (".carta", ".git"):
                continue  # derived artifacts (companions, sidecars) are never sources
            rel = f"{rel_dir}/{d}" if rel_dir else d
            if is_excluded_rel(rel + "/", excluded):
                continue
            keep.append(d)
        dirnames[:] = keep
        for name in sorted(filenames):
            p = cur / name
            if p.suffix.lower() not in _SUPPORTED_EXTENSIONS_SET:
                continue
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if is_excluded_rel(rel, excluded) or not p.is_file():
                continue
            yield p


def is_lfs_pointer(file_path: Path) -> bool:
    """Check if a file is a Git LFS pointer (not actual content)."""
    try:
        head = file_path.read_bytes()[:128]
        return head.startswith(b"version https://git-lfs.github.com/spec/v1")
    except (OSError, IOError):
        return False


def discover_pending_files(repo_root: Path, cfg: Optional[dict] = None) -> list[dict]:
    """Find all sidecars under .carta/sidecars/ awaiting (re-)embedding.

    Picks the re-pickable statuses: ``pending`` (never embedded) plus
    ``embed_failed`` and ``partial`` — a transient embed failure or a partial
    upsert must be retried on the next run, not silently stranded as if done.
    A sidecar naming a file outside the repository is skipped (``SourceGuard``).

    Returns list of dicts: sidecar data + 'sidecar_path' + 'file_path'.
    """
    results = []
    sidecars_root = repo_root / ".carta" / "sidecars"
    if not sidecars_root.exists():
        return results
    guard = SourceGuard(repo_root, cfg)
    for sc_path in iter_sidecar_files(repo_root):
        data = read_sidecar(sc_path)
        if (not isinstance(data, dict) or not isinstance(data.get("status"), str)
                or data["status"] not in REPICKABLE_STATUSES):
            continue
        current_path = data.get("current_path")
        if current_path is None or current_path == "":
            continue
        checked = checked_sidecar(guard, data)
        if checked is None:
            continue
        source_file, data = checked
        if source_file.exists():
            results.append({**data, "sidecar_path": sc_path, "file_path": source_file})
    return results


def detect_orphaned_sidecars(repo_root: Path, cfg: Optional[dict] = None) -> list[Path]:
    """Return sidecar paths under .carta/sidecars/ whose current_path source no longer exists.

    Uses iter_canonical_sidecars, so corrupt sidecars, those without a
    current_path, and misplaced/nested junk copies are skipped (a junk copy is
    not a real sidecar of this repo even if its current_path source is missing).
    """
    orphans = []
    for sc_path, data in iter_canonical_sidecars(repo_root, cfg):
        if not (repo_root / data["current_path"]).exists():
            orphans.append(sc_path)
    return orphans
