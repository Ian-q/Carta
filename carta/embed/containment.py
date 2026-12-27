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

Both that path and the file a link leads to must be sources in their own right: not in
``.git`` or ``.carta``, not excluded, and of a type Carta embeds. Only a file a person names
to ``carta embed`` may be excluded or of another type.

Folders are compared by identity (device and inode), not by path text, because one folder
can have several paths: letter case, macOS firmlinks, bind mounts. What cannot be checked
is refused.

:func:`write_problem` is the matching check for files Carta writes, and
:func:`inside_carta_dir` the stricter one for files named after a sidecar field.

Stdlib + PyYAML only: `carta status` imports this.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

import yaml

from carta.embed.filetypes import AUDIO_SUFFIXES, EMBEDDABLE_SUFFIXES
from carta.graph.paths import is_excluded_rel

DEFAULT_DOCS_ROOT = "docs/"

# Audio is not embedded, but its sidecars are tracked (transcripts).
_SOURCE_SUFFIXES = EMBEDDABLE_SUFFIXES | AUDIO_SUFFIXES

# (repo, path) pairs already reported, so one run warns once per file although several
# scans meet the same sidecar.
_warned: set[tuple[str, str]] = set()


class OutsideRepoError(ValueError):
    """A file named for embedding is not one of this repository's sources."""


class UnsafeWriteError(OSError):
    """Writing a file would leave the repository, through a setting or a symlink."""


def inside_repo(repo_root: Path, rel: str) -> bool:
    """True if ``repo_root / rel`` is the repository or a path in it, ``..`` resolved.
    Symlinks are not followed."""
    root = os.path.abspath(repo_root)
    return Path(os.path.abspath(os.path.join(root, rel))).is_relative_to(root)


def docs_root_problem(repo_root: Path, docs_root: str) -> Optional[str]:
    """Why ``docs_root`` cannot be this repository's docs folder, or None.

    A symlink leading outside is accepted unless it leads to the home directory, a
    folder that contains it (so also ``/``), or one that contains the repository.
    Folders are compared by identity, so another spelling of one is still that folder.
    """
    try:
        if not inside_repo(repo_root, docs_root):
            return f"docs_root {docs_root!r} is outside the repository {repo_root}"
        repo = _real(repo_root)
        target = _real(_join(repo_root, docs_root))
        if target.is_relative_to(repo):
            return None
        target_id = _id(target)
        if target_id is None:
            return f"docs_root {docs_root!r} is a link to {target}, which does not exist"
        if _id(repo) in _ancestor_ids(target).values():
            return None
        broad = _containing_ids(repo) | _containing_ids(_real(os.path.expanduser("~")))
    except (OSError, ValueError, RuntimeError):
        return f"docs_root {docs_root!r} cannot be checked"
    if target_id in broad:
        return (f"docs_root {docs_root!r} is a link to {target}, which is too broad to be "
                f"a docs folder")
    return None


# macOS keeps user files on a second volume, mounted here, and shows its folders at ``/``
# too ("firmlinks"): one folder, two paths, and ``realpath`` returns either as given.
_MAC_DATA = "/System/Volumes/Data"


def _id(path: Path) -> Optional[tuple[int, int]]:
    """What identifies a file whatever its path is spelled like; None if it is missing."""
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return st.st_dev, st.st_ino


def _ancestor_ids(path: Path) -> dict[Path, tuple[int, int]]:
    """``path`` and the folders above it, nearest first, without the missing ones."""
    ids = {p: _id(p) for p in (path, *path.parents)}
    return {p: i for p, i in ids.items() if i is not None}


def _containing_ids(path: Path) -> set[tuple[int, int]]:
    """Identities of ``path`` and every folder that contains it, by any of its paths."""
    names = {path}
    if sys.platform == "darwin":
        other = (Path("/") / path.relative_to(_MAC_DATA) if path.is_relative_to(_MAC_DATA)
                 else Path(_MAC_DATA) / path.relative_to("/"))
        if _id(other) is not None and _id(other) == _id(path):
            names.add(other)
    return {i for name in names for i in _ancestor_ids(name).values()}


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


def write_problem(repo_root: Path, target, cfg: Optional[dict] = None) -> Optional[str]:
    """Why Carta must not write ``target`` (relative to ``repo_root``, or absolute), or None.

    With symlinks resolved, a file named under ``.carta/`` must stay in the project's
    ``.carta`` folder, and any other in the repository or its docs folder. git's own files
    are refused. ``.carta`` itself may be a symlink: that is where the user keeps this
    project's state.
    """
    root = Path(repo_root)
    try:
        named = Path(_join(root, os.fspath(target)))
        real = _real(root / target)
        carta = Path(_join(root, ".carta"))
        if named.is_relative_to(carta):
            allowed, where = [_real(carta)], "this project's .carta folder"
        else:
            allowed, where = [_real(root)], "this repository"
            if cfg is None:
                cfg = project_config(root)
            docs_root = cfg.get("docs_root")
            if not isinstance(docs_root, str) or not docs_root:
                docs_root = DEFAULT_DOCS_ROOT
            if docs_root_problem(root, docs_root) is None:
                allowed.append(_real(_join(root, docs_root)))
    except (OSError, ValueError, RuntimeError, TypeError):
        return f"{target!r} is not a valid path"
    inside = [real.relative_to(a) for a in allowed if real.is_relative_to(a)]
    if not inside:
        return f"{named} leads to {real}, outside {where}"
    if any(p.casefold() == ".git" for rel in inside for p in rel.parts):
        return f"{named} leads to one of git's own files"
    return None


def require_writable(repo_root: Path, target, cfg: Optional[dict] = None) -> None:
    """Raise :class:`UnsafeWriteError` when :func:`write_problem` finds one."""
    why = write_problem(repo_root, target, cfg)
    if why:
        raise UnsafeWriteError(f"Not written: {why}")


DEFAULT_PAGE_IMAGES = ".carta/visual_cache/"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def page_image_dir(repo_root: Path, embed_cfg: Optional[dict]) -> Path:
    """The folder for rendered PDF pages: ``embed.colpali_sidecar_path``, or the default
    one (with a warning) when that setting leads outside the repository. Raises
    :class:`UnsafeWriteError` when the default one is itself a link out of ``.carta``."""
    raw = (embed_cfg or {}).get("colpali_sidecar_path") or DEFAULT_PAGE_IMAGES
    why = write_problem(repo_root, raw)
    if why is None:
        return Path(repo_root) / raw
    _warn_once(repo_root, str(raw), f"Warning: embed.colpali_sidecar_path not used: {why}. "
                                    f"Using {DEFAULT_PAGE_IMAGES}.")
    require_writable(repo_root, DEFAULT_PAGE_IMAGES)
    return Path(repo_root) / DEFAULT_PAGE_IMAGES


def read_page_png(repo_root: Path, embed_cfg: Optional[dict], png_path=None, *,
                  cached=None) -> Optional[bytes]:
    """A page image, or None unless it is a PNG file inside :func:`page_image_dir`.

    ``png_path`` is relative to the repository or absolute, and may come from the index,
    which is not trusted. ``cached`` is relative to the image folder instead."""
    try:
        folder = page_image_dir(repo_root, embed_cfg)
        path = folder / cached if cached is not None else Path(repo_root) / png_path
        real, folder = _real(path), _real(folder)
        if real == folder or not real.is_relative_to(folder) or not real.is_file():
            return None
        with open(real, "rb") as f:
            if f.read(len(_PNG_MAGIC)) != _PNG_MAGIC:
                return None
            f.seek(0)
            return f.read()
    except (OSError, ValueError, RuntimeError, TypeError):
        return None


def _warn_once(repo_root: Path, about: str, message: str) -> None:
    key = (str(repo_root), about)
    if key not in _warned:
        _warned.add(key)
        from carta.sessions.consent import safe_text
        print(safe_text(message), file=sys.stderr, flush=True)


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


def _is_excluded(rel: Path, excluded: list[str]) -> bool:
    """The ``excluded_paths`` rule. A companion follows the rule for its source, since
    ``.carta/`` itself is normally excluded."""
    if rel.parts[:2] == (".carta", "companions"):
        rel = Path(*rel.parts[2:])
    return is_excluded_rel(rel.as_posix(), excluded)


def _lid(path: Path) -> Optional[tuple[int, int]]:
    """:func:`_id` of a link itself."""
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return st.st_dev, st.st_ino


def project_config(repo_root: Path) -> dict:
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
        cfg = cfg if cfg is not None else project_config(repo_root)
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
        self._allowed_ids = [_id(root) for root, _ in self._allowed]
        self._names: dict[Path, set[str]] = {}  # folder listings, one per folder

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

    def problem(self, current_path, *, typed: bool = False) -> Optional[str]:
        """Why ``current_path`` must not be read, or None. A missing file is no problem.

        ``typed`` is for a file a person named on the command line: it may be excluded or
        of another type. What a link leads to is checked all the same."""
        if not isinstance(current_path, (str, os.PathLike)):
            return "its source path is not text"
        try:
            rel = self.relative(current_path)
            if rel is None:
                if inside_repo(self.repo_root, os.fspath(current_path)):
                    return "its source path is not a plain path in this repository"
                return "its source is outside this repository"
            return self._problem(self._on_disk(rel), typed)
        except (OSError, ValueError, RuntimeError):
            return "its source path is not valid"

    def _problem(self, rel: Path, typed: bool) -> Optional[str]:
        real = _real(self.repo_root / rel)
        ids = _ancestor_ids(real)
        # The real file's names in this repository: under docs_root, and in the repository
        # itself. Folders match by identity, so an alias of one cannot hide where it is.
        places = []
        for (root, name), root_id in zip(self._allowed, self._allowed_ids):
            if real.is_relative_to(root):
                places.append(name / real.relative_to(root))
                continue
            above = next((p for p, i in ids.items() if i == root_id), None)
            if above is not None:
                places.append(name / real.relative_to(above))
        if not places:
            if self._docs_problem:
                return f"its source is outside this repository ({self._docs_problem})"
            return "its source is a link to a file outside this repository"
        if any(_is_internal(n) for n in (rel, *places)):
            return "its source is one of git's or Carta's own files"
        if not typed:
            if _is_excluded(rel, self._excluded):
                return "its source is excluded (excluded_paths)"
            if rel.suffix.lower() not in _SOURCE_SUFFIXES:
                return "its source is not a file type Carta embeds"
        target = self._on_disk(places[0])
        if target != rel:
            if _is_excluded(target, self._excluded):
                return f"its source is a link to an excluded file ({target})"
            if real.suffix.lower() not in EMBEDDABLE_SUFFIXES:
                return f"its source is a link to a file Carta does not embed ({target})"
        return None

    def _on_disk(self, rel: Path) -> Path:
        """``rel`` as the folders spell it: a filesystem may accept another letter case,
        which would not match ``excluded_paths``. Missing parts stay as they are."""
        out = Path()
        for part in rel.parts:
            folder = self.repo_root / out
            if folder not in self._names:
                try:
                    self._names[folder] = set(os.listdir(folder))
                except (FileNotFoundError, NotADirectoryError):
                    self._names[folder] = set()
            if part not in self._names[folder]:
                wanted = _lid(folder / part)
                if wanted is not None:
                    part = next((n for n in os.listdir(folder) if _lid(folder / n) == wanted),
                                part)
            out /= part
        return out

    def source(self, current_path) -> Optional[Path]:
        """The file ``current_path`` names, or None (with one warning) when it must not
        be read. The file may not exist."""
        why = self.problem(current_path)
        if why is None:
            return self.repo_root / self.relative(current_path)
        self._warn(current_path, why)
        return None

    def _warn(self, current_path, why: str) -> None:
        """Say once that ``current_path`` was skipped."""
        from carta.sessions.consent import safe_text
        shown = str(current_path)
        _warn_once(self.repo_root, shown,
                   f"Warning: skipped {safe_text(shown)[:200]}: {why}.")
