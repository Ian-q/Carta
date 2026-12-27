"""Which files a sidecar may name: the one check before a source is read.

``.carta/sidecars/`` and ``.carta/config.yaml`` are often committed, so a cloned
repository decides what a sidecar's ``current_path`` says and which symlinks exist.
Embedding sends a file's text to the configured Qdrant and Ollama, so every reader that
turns a ``current_path`` (or a file found under ``docs_root``) into a file to open goes
through :class:`SourceGuard` first.

A source is allowed when, with ``..`` and symlinks resolved, it is inside the repository
or inside the folder ``docs_root`` resolves to. The second case is for a ``docs/`` folder
that is itself a symlink to somewhere else, which people use. It also means a repository
can commit such a symlink; this module does not decide whether the repository is trusted.

Stdlib + PyYAML only: `carta status` imports this.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

import yaml

DEFAULT_DOCS_ROOT = "docs/"

# (repo, path) pairs already reported, so one run warns once per file although several
# scans meet the same sidecar.
_warned: set[tuple[str, str]] = set()


class OutsideRepoError(ValueError):
    """A file named for embedding is not one of this repository's sources."""


def inside_repo(repo_root: Path, rel: str) -> bool:
    """True if ``repo_root / rel`` is the repository or a path in it, ``..`` resolved.
    Symlinks are not followed."""
    root = os.path.abspath(repo_root)
    return Path(os.path.abspath(os.path.join(root, rel))).is_relative_to(root)


def _configured_docs_root(repo_root: Path):
    try:
        text = (Path(repo_root) / ".carta" / "config.yaml").read_text(encoding="utf-8")
        data = yaml.safe_load(text)
    except (OSError, ValueError, yaml.YAMLError):
        return None
    return data.get("docs_root") if isinstance(data, dict) else None


class SourceGuard:
    """Checks source paths of one repository. ``cfg`` supplies ``docs_root``; without it
    the project's config file is read once."""

    def __init__(self, repo_root: Path, cfg: Optional[dict] = None):
        self.repo_root = Path(repo_root)
        self._allowed = [Path(os.path.realpath(self.repo_root))]
        docs_root = cfg.get("docs_root") if cfg is not None else _configured_docs_root(repo_root)
        if not isinstance(docs_root, str) or not docs_root:
            docs_root = DEFAULT_DOCS_ROOT
        try:
            if inside_repo(self.repo_root, docs_root):
                self._allowed.append(Path(os.path.realpath(self.repo_root / docs_root)))
        except (OSError, ValueError):
            pass

    def problem(self, current_path) -> Optional[str]:
        """Why ``current_path`` must not be read, or None. A missing file is no problem."""
        if not isinstance(current_path, (str, os.PathLike)):
            return "its source path is not text"
        try:
            path = self.repo_root / current_path
            if not inside_repo(self.repo_root, str(path.absolute())):
                return "its source is outside this repository"
            real = Path(os.path.realpath(path))
        except (OSError, ValueError, RuntimeError):
            return "its source path is not valid"
        if not any(real.is_relative_to(root) for root in self._allowed):
            return "its source is a link to a file outside this repository"
        return None

    def source(self, current_path) -> Optional[Path]:
        """The file ``current_path`` names, or None (with one warning) when it must not
        be read. The file may not exist."""
        why = self.problem(current_path)
        if why is None:
            return self.repo_root / current_path
        shown = str(current_path)
        key = (str(self.repo_root), shown)
        if key not in _warned:
            _warned.add(key)
            from carta.sessions.consent import safe_text
            print(f"Warning: skipped {safe_text(shown)[:200]}: {why}.",
                  file=sys.stderr, flush=True)
        return None
