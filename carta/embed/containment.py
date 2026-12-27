"""Which files a sidecar may name: the one check before a source is read.

``.carta/sidecars/`` and ``.carta/config.yaml`` are often committed, so a cloned
repository decides what a sidecar's ``current_path`` says and which symlinks exist.
Embedding sends a file's text to the configured Qdrant and Ollama, so every reader that
turns a ``current_path`` (or a file found under ``docs_root``) into a file to open goes
through :class:`SourceGuard` first.

A source is allowed when its path has no ``..`` and, with symlinks resolved, it is inside
the repository or inside the folder ``docs_root`` resolves to. The second case is for a
``docs/`` folder that is itself a symlink to somewhere else, which people use. It also
means a repository can commit such a symlink; only targets nobody keeps docs in
(:func:`docs_root_problem`) are refused, and this module does not decide whether the
repository is trusted.

The file a link leads to must be a source in its own right: not in ``.git`` or ``.carta``,
not excluded, and of a type Carta embeds.

:func:`inside_carta_dir` is the matching check for files Carta writes or deletes.

Stdlib + PyYAML only: `carta status` imports this.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

import yaml

from carta.embed.filetypes import EMBEDDABLE_SUFFIXES
from carta.graph.paths import is_excluded_rel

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


def docs_root_problem(repo_root: Path, docs_root: str) -> Optional[str]:
    """Why ``docs_root`` cannot be this repository's docs folder, or None.

    A symlink leading outside is accepted unless it leads to the home directory, a
    folder that contains it (so also ``/``), or one that contains the repository.
    """
    try:
        if not inside_repo(repo_root, docs_root):
            return f"docs_root {docs_root!r} is outside the repository {repo_root}"
        repo = _real(repo_root)
        target = _real(_join(repo_root, docs_root))
        home = _real(os.path.expanduser("~"))
    except (OSError, ValueError, RuntimeError):
        return f"docs_root {docs_root!r} is not a valid path"
    if target.is_relative_to(repo):
        return None
    if repo.is_relative_to(target) or home.is_relative_to(target):
        return (f"docs_root {docs_root!r} is a link to {target}, which is too broad to be "
                f"a docs folder")
    return None


def inside_carta_dir(repo_root: Path, subdir: str, target: Path) -> bool:
    """True if ``target``, symlinks resolved, is a path below ``.carta/<subdir>``.

    ``subdir`` itself may not be a symlink. Check this before writing or deleting a
    file whose name comes from a sidecar or a source path.
    """
    try:
        base = _real(Path(repo_root) / ".carta") / subdir
        real = _real(target)
    except (OSError, ValueError, RuntimeError):
        return False
    return real != base and real.is_relative_to(base)


def _real(path) -> Path:
    return Path(os.path.realpath(path))


def _join(repo_root: Path, rel: str) -> str:
    """``repo_root / rel`` with ``..`` removed as text."""
    return os.path.abspath(os.path.join(repo_root, rel))


def _is_internal(rel: Path) -> bool:
    """True for git's and Carta's own files, except the companions Carta embeds."""
    parts = [p.casefold() for p in rel.parts]  # the filesystem may ignore case
    if ".git" in parts:
        return True
    if ".carta" not in parts:
        return False
    i = parts.index(".carta")
    return parts[i + 1:i + 2] != ["companions"] or ".carta" in parts[i + 1:]


def _project_config(repo_root: Path) -> dict:
    try:
        text = (Path(repo_root) / ".carta" / "config.yaml").read_text(encoding="utf-8")
        data = yaml.safe_load(text)
    except (OSError, ValueError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


class SourceGuard:
    """Checks source paths of one repository. ``cfg`` supplies ``docs_root`` and
    ``excluded_paths``; without it the project's config file is read once."""

    def __init__(self, repo_root: Path, cfg: Optional[dict] = None):
        self.repo_root = Path(repo_root)
        cfg = cfg if cfg is not None else _project_config(repo_root)
        docs_root = cfg.get("docs_root")
        if not isinstance(docs_root, str) or not docs_root:
            docs_root = DEFAULT_DOCS_ROOT
        excluded = cfg.get("excluded_paths")
        self._excluded = [e for e in excluded if isinstance(e, str)] \
            if isinstance(excluded, (list, tuple)) else []
        repo = _real(self.repo_root)
        # (real folder, its name in the repository), the docs folder first: a file in it
        # is known by its docs_root name.
        self._allowed = [(repo, Path())]
        self._docs_problem = docs_root_problem(self.repo_root, docs_root)
        if self._docs_problem is None:
            docs = _join(self.repo_root, docs_root)
            name = Path(os.path.relpath(docs, os.path.abspath(self.repo_root)))
            self._allowed.insert(0, (_real(docs), name))

    def relative(self, current_path) -> Optional[Path]:
        """``current_path`` relative to the repository, or None when it is not a plain
        path in it. Does not look at the filesystem."""
        path = Path(current_path)
        if path.is_absolute():
            for root in (self.repo_root, Path(os.path.abspath(self.repo_root))):
                if path.is_relative_to(root):
                    path = path.relative_to(root)
                    break
            else:
                return None
        # ``a/link/../b`` is one file as text and another on disk, so no ``..`` at all.
        return None if ".." in path.parts or not path.parts else path

    def problem(self, current_path) -> Optional[str]:
        """Why ``current_path`` must not be read, or None. A missing file is no problem."""
        if not isinstance(current_path, (str, os.PathLike)):
            return "its source path is not text"
        try:
            rel = self.relative(current_path)
            if rel is None:
                if inside_repo(self.repo_root, os.fspath(current_path)):
                    return "its source path is not a plain path in this repository"
                return "its source is outside this repository"
            real = _real(self.repo_root / rel)
        except (OSError, ValueError, RuntimeError):
            return "its source path is not valid"
        for root, name in self._allowed:
            if real.is_relative_to(root):
                return self._target_problem(rel, name / real.relative_to(root), real)
        if self._docs_problem:
            return f"its source is outside this repository ({self._docs_problem})"
        return "its source is a link to a file outside this repository"

    def _target_problem(self, rel: Path, target: Path, real: Path) -> Optional[str]:
        repo = self._allowed[-1][0]
        names = [rel, target] + ([real.relative_to(repo)] if real.is_relative_to(repo) else [])
        if any(_is_internal(n) for n in names):
            return "its source is one of git's or Carta's own files"
        if target != rel:
            if is_excluded_rel(target.as_posix(), self._excluded):
                return f"its source is a link to an excluded file ({target})"
            if real.suffix.lower() not in EMBEDDABLE_SUFFIXES:
                return f"its source is a link to a file Carta does not embed ({target})"
        return None

    def source(self, current_path) -> Optional[Path]:
        """The file ``current_path`` names, or None (with one warning) when it must not
        be read. The file may not exist."""
        why = self.problem(current_path)
        if why is None:
            return self.repo_root / self.relative(current_path)
        self.warn(current_path, why)
        return None

    def warn(self, current_path, why: str) -> None:
        """Say once that ``current_path`` was skipped."""
        shown = str(current_path)
        key = (str(self.repo_root), shown)
        if key not in _warned:
            _warned.add(key)
            from carta.sessions.consent import safe_text
            print(f"Warning: skipped {safe_text(shown)[:200]}: {safe_text(why)}.",
                  file=sys.stderr, flush=True)
