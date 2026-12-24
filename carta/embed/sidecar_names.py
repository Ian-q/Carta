"""Rename legacy extension-stripped sidecars to extension-preserving names (#89).

Before #89, ``docs/foo.md`` and ``docs/foo.pdf`` both mapped to
``.carta/sidecars/docs/foo.embed-meta.yaml``. New sidecars are named
``foo.md.embed-meta.yaml`` / ``foo.pdf.embed-meta.yaml``. Readers fall back to a
legacy name that belongs to the file (``carta.embed.induct.sidecar_path``), so
nothing needs a re-embed; this migration only tidies the names.

It is a rename and nothing else: the sidecar's contents (``sidecar_id``,
``slug``, hashes) are untouched, so Qdrant point ids and payloads do not change.
It is idempotent, never deletes and never overwrites:

* a sidecar is renamed only when its owner is unambiguous — its recorded
  ``current_path`` names a source whose legacy name it carries, or (no recorded
  path) exactly one same-stem source sits at its mirror location;
* with several same-stem sources and no recorded path it is left in place and
  reported as *ambiguous*;
* when the new name is already taken it is left in place and reported as a
  *conflict* (readers use the new-name sidecar).
"""

import os
from pathlib import Path

from carta.embed.filetypes import AUDIO_SUFFIXES, EMBEDDABLE_SUFFIXES
from carta.embed.induct import (
    SIDECAR_SUFFIX,
    legacy_candidates,
    legacy_sidecar_rel,
    read_sidecar,
    sidecar_rel,
)
from carta.embed.sidecar_walk import iter_sidecar_files, sidecars_root

_SOURCE_SUFFIXES = EMBEDDABLE_SUFFIXES | AUDIO_SUFFIXES


def _plan(repo_root: Path) -> dict:
    """Classify every legacy-named sidecar: ``renames`` / ``ambiguous`` / ``conflicts``."""
    root = sidecars_root(repo_root)
    renames: list[tuple[Path, Path]] = []
    ambiguous: list[tuple[Path, list[Path]]] = []
    conflicts: list[tuple[Path, Path]] = []
    for sc in iter_sidecar_files(repo_root):
        sc_rel = sc.relative_to(root)
        data = read_sidecar(sc)
        if not isinstance(data, dict):
            continue  # corrupt: not ours to move
        cp = data.get("current_path")
        if isinstance(cp, str) and cp:
            owner = Path(cp)
            if sc_rel == sidecar_rel(owner) or legacy_sidecar_rel(owner) != sc_rel:
                continue  # already new-style, or a misplaced copy
        else:
            stem = sc.name[: -len(SIDECAR_SUFFIX)]
            if (Path(stem).suffix.lower() in _SOURCE_SUFFIXES
                    and (Path(repo_root) / sc_rel.parent / stem).is_file()):
                continue  # extension-preserving name for an existing source
            candidates = legacy_candidates(sc_rel, repo_root)
            if not candidates:
                continue  # no source: an orphan, not a naming problem
            if len(candidates) > 1:
                ambiguous.append((sc, candidates))
                continue
            owner = candidates[0]
        target = root / sidecar_rel(owner)
        if target.exists():
            conflicts.append((sc, target))
        else:
            renames.append((sc, target))
    return {"renames": renames, "ambiguous": ambiguous, "conflicts": conflicts}


def _rename_no_clobber(src: Path, dst: Path) -> bool:
    """Move ``src`` to ``dst`` unless ``dst`` exists. True when moved."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)  # fails if dst exists: no window to overwrite it
    except FileExistsError:
        return False
    except OSError:
        if dst.exists():
            return False
        os.rename(src, dst)  # filesystem without hard links
        return True
    os.unlink(src)
    return True


def migrate_sidecar_names(repo_root: Path, dry_run: bool = False,
                          verbose: bool = False) -> dict:
    """Rename unambiguous legacy-named sidecars; report the rest.

    Returns ``{"renamed": [(old, new)], "ambiguous": [(sidecar, [sources])],
    "conflicts": [(legacy, existing_new)]}`` with absolute paths. With
    ``dry_run`` nothing moves and ``renamed`` lists what would be renamed.
    """
    repo_root = Path(repo_root)
    plan = _plan(repo_root)
    renamed: list[tuple[Path, Path]] = []
    conflicts = list(plan["conflicts"])
    for old, new in plan["renames"]:
        if dry_run:
            renamed.append((old, new))
            continue
        try:
            moved = _rename_no_clobber(old, new)
        except OSError as e:
            if verbose:
                print(f"  sidecar rename failed ({e}): {old.relative_to(repo_root)}",
                      flush=True)
            continue
        if moved:
            renamed.append((old, new))
        else:
            conflicts.append((old, new))
    if verbose and renamed and not dry_run:
        print(f"carta embed: renamed {len(renamed)} sidecar(s) to extension-preserving "
              f"names (#89)", flush=True)
    return {"renamed": renamed, "ambiguous": plan["ambiguous"], "conflicts": conflicts}
