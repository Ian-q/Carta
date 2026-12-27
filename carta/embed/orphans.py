"""Which points belong to a source file that is really gone (#221).

A point whose source is missing here is not proof of a deleted document: git
worktrees and clones with the same ``project_name`` share the collections, and
each sees the others' docs as missing. A file counts as gone only when no other
checkout known to this machine — a git worktree of this repository, or a
registered project of the same name — has it or a sidecar for it. A checkout on
another machine that shares the Qdrant server cannot be seen, which is one
reason only ``carta embed --purge-orphans`` deletes these points, after asking.

Stdlib + induct/registry only.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Iterable, Optional

from carta.embed.induct import sidecar_path


def _worktree_roots(repo_root: Path) -> Optional[list[Path]]:
    """This project's directory in every other git worktree; None when git can't say.

    [] outside a git repository. A project in a subdirectory of its repository
    is looked for in the same subdirectory of each worktree.
    """
    root = Path(repo_root).resolve()
    if not any((d / ".git").exists() for d in (root, *root.parents)):
        return []
    try:
        out = subprocess.run(["git", "-C", str(root), "worktree", "list", "--porcelain"],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    trees = [Path(line[len("worktree "):]).resolve()
             for line in out.stdout.splitlines() if line.startswith("worktree ")]
    own = max((t for t in trees if t == root or t in root.parents),
              key=lambda t: len(t.parts), default=None)
    if own is None:
        return None
    return [t / root.relative_to(own) for t in trees if t != own]


def other_checkouts(repo_root: Path, cfg: dict) -> Optional[list[Path]]:
    """Other directories on this machine that may own points in this project's
    collections; None when they cannot be determined."""
    roots = _worktree_roots(repo_root)
    if roots is None:
        return None
    from carta.registry import load_registry
    own = Path(repo_root).resolve()
    for entry in load_registry():
        path = Path(entry["path"])
        if entry["name"] == cfg.get("project_name") and path != own and path not in roots:
            roots.append(path)
    return roots


def has_sidecar(repo_root: Path, rel: str) -> bool:
    """Whether a sidecar file exists for ``rel``, readable or not."""
    try:
        return sidecar_path(Path(repo_root) / rel, repo_root).exists()
    except ValueError:  # a path outside the repo has no sidecar here
        return False


def split_missing(repo_root: Path, cfg: dict, rels: Iterable[str]) -> tuple[set, set]:
    """``(gone, elsewhere)`` for the source paths in ``rels`` that are missing here.

    ``elsewhere`` holds those another checkout has — or all of them when the
    checkouts cannot be determined. Paths that exist here are in neither.
    """
    missing = {r for r in rels if r and not (Path(repo_root) / r).exists()}
    if not missing:
        return set(), set()
    roots = other_checkouts(repo_root, cfg)
    if roots is None:
        return set(), missing
    elsewhere = {r for r in missing
                 if any((root / r).exists() or has_sidecar(root, r) for root in roots)}
    return missing - elsewhere, elsewhere
