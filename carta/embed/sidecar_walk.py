"""The one walk over ``.carta/sidecars/``.

Every reader that enumerates sidecars (pending discovery, the visual queue and
drain, status, audit, the scanner, export/import, CLAUDE.md sync) goes through
:func:`iter_sidecar_files`, so they all agree on what is junk:

* **nested** — a sidecar whose path under ``.carta/sidecars/`` has a ``.carta``
  segment, e.g. ``.carta/sidecars/.worktrees/feature-x/.carta/sidecars/docs/a.embed-meta.yaml``.
  These are whole sidecar trees copied out of git worktrees (the legacy
  migration used to sweep them in). They name real sources they do not own.
  The one exception is ``.carta/companions/`` directly under the root: those are
  this checkout's sidecars for its own companion notes, whose sources live in
  ``.carta/companions/`` (#220).
* **junk_name** — a sidecar for a source whose basename is an always-excluded
  junk pattern (``~$book.xlsx``, ``._scan.pdf``, ...; see
  ``carta.graph.paths.ALWAYS_EXCLUDED_NAMES``).

``carta doctor`` reports both and ``carta doctor --fix`` moves them to
``.carta/quarantine/<timestamp>/`` with :func:`quarantine_sidecars`.

Stdlib + ``carta.graph.paths`` only: ``carta status`` and the hook path import it.
"""
from __future__ import annotations

import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Iterable, Iterator, Optional

from carta.embed.containment import require_writable
from carta.graph.paths import is_junk_name

SIDECAR_SUFFIX = ".embed-meta.yaml"

# Where companion notes live, repo-relative — and so where their sidecars sit,
# relative to the sidecars root (enrichment.py and tabular.py write the notes).
COMPANIONS_DIR = (".carta", "companions")


def sidecars_root(repo_root: Path) -> Path:
    return Path(repo_root) / ".carta" / "sidecars"


def is_nested(rel: Path) -> bool:
    """True when a path relative to the sidecars root lies in a nested ``.carta`` tree.

    ``.carta/companions/...`` at the root is not nested (#220); a ``.carta`` any
    deeper, or anything else under a root-level ``.carta``, is.
    """
    dirs = Path(rel).parts[:-1]
    if dirs[:2] == COMPANIONS_DIR:
        dirs = dirs[2:]
    return ".carta" in dirs


def is_nested_dir(rel: Path) -> bool:
    """:func:`is_nested` for a directory: everything below ``rel`` is nested. The
    root-level ``.carta`` itself is not, since ``companions/`` lies below it."""
    rel = Path(rel)
    return rel.parts != COMPANIONS_DIR[:1] and is_nested(rel / "_")


def junk_reason(rel: Path) -> Optional[str]:
    """``"nested"``, ``"junk_name"`` or ``None`` for a path relative to the sidecars root."""
    parts = Path(rel).parts
    if is_nested(rel):
        return "nested"
    name = parts[-1] if parts else ""
    source_name = name[: -len(SIDECAR_SUFFIX)] if name.endswith(SIDECAR_SUFFIX) else name
    if is_junk_name(source_name):
        return "junk_name"
    return None


def _walk(root: Path, prune_nested: bool) -> Iterator[Path]:
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: None):
        if prune_nested:
            here = Path(dirpath).relative_to(root)
            dirnames[:] = [d for d in dirnames if not is_nested_dir(here / d)]
        dirnames.sort()
        for name in sorted(filenames):
            if name.endswith(SIDECAR_SUFFIX):
                yield Path(dirpath) / name


def iter_sidecar_files(repo_root: Path) -> Iterator[Path]:
    """Yield every non-junk ``*.embed-meta.yaml`` under ``.carta/sidecars/``, sorted.

    Nested ``.carta`` subtrees are pruned (never descended into; the root-level
    ``.carta/companions/`` is not one, see :func:`is_nested`) and junk-name
    sidecars are skipped. Yields nothing when the directory is missing.
    """
    root = sidecars_root(repo_root)
    if not root.is_dir():
        return
    for path in _walk(root, prune_nested=True):
        if junk_reason(path.relative_to(root)) is None:
            yield path


def find_junk_sidecars(repo_root: Path) -> dict[str, list[Path]]:
    """``{"nested": [...], "junk_name": [...]}``: the sidecars every reader ignores."""
    found: dict[str, list[Path]] = {"nested": [], "junk_name": []}
    root = sidecars_root(repo_root)
    if not root.is_dir():
        return found
    for path in _walk(root, prune_nested=False):
        reason = junk_reason(path.relative_to(root))
        if reason:
            found[reason].append(path)
    return found


def quarantine_sidecars(repo_root: Path, paths: Iterable[Path],
                        stamp: Optional[str] = None) -> tuple[Path, list[tuple[Path, Path]]]:
    """Move ``paths`` (under ``.carta/``) to ``.carta/quarantine/<stamp>/``.

    Paths keep their location relative to ``.carta/`` (a sidecar at
    ``.carta/sidecars/x/y.embed-meta.yaml`` lands at
    ``.carta/quarantine/<stamp>/sidecars/x/y.embed-meta.yaml``). Nothing is
    deleted; directories left empty under ``.carta/sidecars/`` are removed.
    Returns ``(quarantine_dir, [(old, new), ...])``.
    """
    carta_dir = Path(repo_root) / ".carta"
    stamp = stamp or datetime.now().strftime("%Y%m%dT%H%M%S")
    dest = carta_dir / "quarantine" / stamp
    n = 1
    while dest.exists():
        n += 1
        dest = carta_dir / "quarantine" / f"{stamp}-{n}"
    require_writable(repo_root, dest)
    moved: list[tuple[Path, Path]] = []
    root = sidecars_root(repo_root)
    for src in paths:
        src = Path(src)
        rel = src.relative_to(carta_dir)
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(target))
        moved.append((src, target))
        parent = src.parent
        while parent != root and root in parent.parents:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
    return dest, moved
