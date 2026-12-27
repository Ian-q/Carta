"""Which points belong to a source file that is really gone (#221).

A point whose source is missing here is not proof of a deleted document. Git
worktrees and clones with the same ``project_name`` share the collections, and a
doc on a branch that is not checked out is missing everywhere on disk. So a
missing file is *gone* only when

* no other checkout known to this machine (a git worktree of this repository, or
  a registered project of the same name) has it or a sidecar for it, and every
  worktree git lists could be looked at; and
* in a git repository, HEAD's history contains it and HEAD does not: it was
  deleted on this line of history. "No branch has it" would be useless as a test,
  since old branches keep every deleted doc.

Everything else is *kept*, with the reason. ``Kept.unverified`` marks the files
git knows nothing about (never committed, or cut off by a shallow clone): only
``carta embed --purge-orphans --include-unverified`` deletes those.

A checkout on another machine that shares the Qdrant server cannot be seen, which
is one reason text points are only ever deleted after asking.

Stdlib + induct/registry/graph.gitio only.
"""
from __future__ import annotations

import os
import posixpath
import subprocess
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from carta.embed.induct import sidecar_path
from carta.graph.gitio import _env

GIT_TIMEOUT_S = 60


@dataclass(frozen=True)
class Kept:
    """Why a missing file's points are not up for deletion."""
    reason: str
    unverified: bool = False


OTHER_CHECKOUT = Kept("another checkout of this project has the file or its sidecar")
NO_WORKTREE_LIST = Kept("this repository's git worktrees could not be listed")
IN_HEAD = Kept("still in the current commit (deleted or left out of the working tree only)")
OTHER_BRANCH = Kept("only in the history of another branch, tag or stash")
SHALLOW = Kept("not in this shallow clone's history (`git fetch --unshallow` may settle it)",
               unverified=True)
UNKNOWN_TO_GIT = Kept("git has no record of it (never committed?)", unverified=True)
# Never purgeable, even with --include-unverified: a failed check says nothing about the file.
GIT_FAILED = Kept("git could not search the history")


def _git(cwd: Path, *args: str, stdin: Optional[bytes] = None) -> Optional[bytes]:
    """stdout of a git command, or None when it fails or times out."""
    # _env() drops a GIT_DIR inherited from a git hook, which would redirect every call.
    env = {**_env(), "GIT_NO_LAZY_FETCH": "1"}  # nor may a partial clone download history
    try:
        out = subprocess.run(["git", "-C", str(cwd), *args], input=stdin or b"",
                             capture_output=True, timeout=GIT_TIMEOUT_S, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


@dataclass
class _Checkouts:
    """Where else this project's files may be."""
    top: Optional[Path] = None              # git toplevel; None outside a repository
    listed: bool = True                     # False: git could not list the worktrees
    roots: list[Path] = field(default_factory=list)      # other checkouts, readable
    missing: list[Path] = field(default_factory=list)    # listed by git, not on disk


def _find_checkouts(repo_root: Path, cfg: dict) -> _Checkouts:
    root = Path(repo_root).resolve()
    found = _Checkouts()
    if any((d / ".git").exists() for d in (root, *root.parents)):
        where = _git(root, "rev-parse", "--show-toplevel", "--git-common-dir")
        listing = _git(root, "worktree", "list", "--porcelain")
        lines = os.fsdecode(where or b"").splitlines()
        if listing is None or len(lines) != 2:
            found.listed = False
        else:
            found.top = Path(lines[0]).resolve()
            common = (root / lines[1]).resolve()
            # A project in a subdirectory of its repository is in the same one there.
            sub = root.relative_to(found.top)
            for block in os.fsdecode(listing).split("\n\n"):
                entry = block.strip("\n").splitlines()
                if not entry or not entry[0].startswith("worktree ") or "bare" in entry[1:]:
                    continue
                tree = Path(entry[0][len("worktree "):]).resolve()
                if tree in (found.top, common):  # a submodule lists its git dir
                    continue
                # Not is_dir(): an unmounted volume can leave an empty mount point.
                if (tree / ".git").exists():
                    found.roots.append(tree / sub)
                else:
                    found.missing.append(tree)
    from carta.registry import load_registry, registry_problem
    if registry_problem():
        found.listed = False            # another checkout may exist: delete nothing
    for entry in load_registry():
        path = Path(entry["path"])
        if entry["name"] == cfg.get("project_name") and path != root and path not in found.roots:
            found.roots.append(path)
    return found


def _nfc(path: str) -> str:
    return unicodedata.normalize("NFC", path)


def _paths_in_history(top: Path, revs: str, paths: set[str]) -> Optional[set[str]]:
    """Which of ``paths`` (relative to ``top``) any commit reachable from ``revs`` touched.

    One git call however many paths: they go in on stdin. None when git fails.
    """
    if not paths:
        return set()
    # macOS hands out decomposed names where git stores composed ones: ask for both.
    spec = "\n".join(sorted(paths | {_nfc(p) for p in paths}))
    out = _git(
        top, "--literal-pathspecs",
        # User settings that would change which commits or names are printed.
        "-c", "log.follow=false", "-c", "log.showRoot=true", "-c", "log.diffMerges=separate",
        "log", revs, "--stdin", "--format=", "--name-only", "-z", "--no-show-signature",
        "--no-renames",               # a rename must show its old name
        "--full-history", "-m",       # nor may a merge hide a side branch's commits
        stdin=b"--\n" + os.fsencode(spec) + b"\n")
    if out is None:
        return None
    seen = {_nfc(os.fsdecode(name.lstrip(b"\n"))) for name in out.split(b"\0")}
    return {p for p in paths if _nfc(p) in seen}


def _judge_by_history(repo_root: Path, top: Path, rels: set[str]) -> dict[str, Optional[Kept]]:
    """For each missing file: None when it was deleted on HEAD's line, else why it is kept."""
    sub = Path(repo_root).resolve().relative_to(top).as_posix()
    verdict: dict[str, Optional[Kept]] = {}
    in_repo: dict[str, str] = {}
    for rel in rels:
        path = posixpath.normpath(posixpath.join(sub, rel))
        if path.startswith(("/", "../")) or path in (".", "..") or "\n" in path:
            verdict[rel] = UNKNOWN_TO_GIT  # outside the repository, or not askable
        else:
            in_repo[rel] = path
    paths = set(in_repo.values())
    if not paths:
        return verdict
    tree = _git(top, "ls-tree", "-r", "-z", "--name-only", "--full-tree", "HEAD")
    deleted = _paths_in_history(top, "HEAD", paths)
    others = None if deleted is None else _paths_in_history(top, "--all", paths - deleted)
    if tree is None or deleted is None or others is None:
        return {**verdict, **{rel: GIT_FAILED for rel in in_repo}}
    current = {_nfc(os.fsdecode(name)) for name in tree.split(b"\0")}
    shallow = (_git(top, "rev-parse", "--is-shallow-repository") or b"").strip() != b"false"
    for rel, path in in_repo.items():
        if _nfc(path) in current:
            verdict[rel] = IN_HEAD
        elif path in deleted:
            verdict[rel] = None
        elif path in others:
            verdict[rel] = OTHER_BRANCH
        else:
            verdict[rel] = SHALLOW if shallow else UNKNOWN_TO_GIT
    return verdict


def has_sidecar(repo_root: Path, rel: str) -> bool:
    """Whether a sidecar file exists for ``rel``, readable or not."""
    try:
        return sidecar_path(Path(repo_root) / rel, repo_root).exists()
    except ValueError:  # a path outside the repo has no sidecar here
        return False


def split_missing(repo_root: Path, cfg: dict,
                  rels: Iterable[str]) -> tuple[set[str], dict[str, Kept]]:
    """``(gone, kept)`` for the source paths in ``rels`` that are missing here.

    See the module docstring for the rule. Paths that exist here are in neither.
    """
    missing = {r for r in rels if r and not (Path(repo_root) / r).exists()}
    if not missing:
        return set(), {}
    where = _find_checkouts(repo_root, cfg)
    kept = {r: OTHER_CHECKOUT for r in missing
            if any((root / r).exists() or has_sidecar(root, r) for root in where.roots)}
    rest = missing - set(kept)
    if not where.listed:
        kept.update(dict.fromkeys(rest, NO_WORKTREE_LIST))
    elif where.missing:
        names = ", ".join(str(p) for p in where.missing[:3])
        more = f" and {len(where.missing) - 3} more" if len(where.missing) > 3 else ""
        kept.update(dict.fromkeys(rest, Kept(
            f"git worktree not on disk: {names}{more} (mount it, or run "
            f"`git worktree prune` if it is gone for good)")))
    elif where.top is not None and rest:
        kept.update({r: k for r, k in _judge_by_history(repo_root, where.top, rest).items() if k})
    return missing - set(kept), kept


def kept_lines(reasons: Iterable[str]) -> list[str]:
    """``"3 — <reason>"`` lines, for a listing."""
    counts: dict[str, int] = {}
    for reason in reasons:
        counts[reason] = counts.get(reason, 0) + 1
    return [f"{n} — {reason}" for reason, n in counts.items()]
