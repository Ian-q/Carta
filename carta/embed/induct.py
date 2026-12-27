"""Sidecar stub generation for carta embed induction."""

import hashlib
import re
from pathlib import Path
from typing import Iterator, Optional

import yaml

from carta.config import collection_name, collection_for_doc_type
from carta.embed.containment import SourceGuard
from carta.embed.filetypes import (
    AUDIO_SUFFIXES, EMBEDDABLE_SUFFIXES, MARKDOWN_SUFFIXES, SPREADSHEET_SUFFIXES,
)
from carta.embed.sidecar_io import write_yaml_atomic
from carta.embed.sidecar_walk import iter_sidecar_files


# Map parent directory names to doc_type values
_PATH_TYPE_MAP = {
    "datasheets": "datasheet",
    "manuals": "manual",
    "schematics": "schematic",
    "reference": "reference",
    "specs": "spec",
    "guides": "guide",
    "quirks": "quirk",
    "notes": "helpful-note",
}


# Sidecar filenames PRESERVE the source extension (docs/foo.md ->
# docs/foo.md.embed-meta.yaml), so same-stem sources (foo.md + foo.pdf) never
# share one sidecar (#89). Spreadsheets have always been named this way (#95);
# .md/.pdf (and audio) sidecars written before #89 carry the extension-stripped
# *legacy* name (docs/foo.embed-meta.yaml). Those keep working without a
# re-embed: :func:`sidecar_path` falls back to a legacy sidecar when its recorded
# ``current_path`` names this source, and ``carta embed`` / ``carta doctor --fix``
# rename them to the new name (carta/embed/sidecar_names.py). The suffix sets are
# single-sourced in carta/embed/filetypes.py (#97); SPREADSHEET_SUFFIXES is
# re-exported here because existing callers import it from induct.

SIDECAR_SUFFIX = ".embed-meta.yaml"


def sidecar_rel(rel: Path) -> Path:
    """Repo-relative source path -> its sidecar path under the sidecars root.

    Always extension-preserving: ``docs/foo.md`` -> ``docs/foo.md.embed-meta.yaml``.
    """
    rel = Path(rel)
    return rel.parent / (rel.name + SIDECAR_SUFFIX)


# Pre-#89 private name, still imported by the scanner and tests.
_sidecar_rel = sidecar_rel


def legacy_sidecar_rel(rel: Path) -> Optional[Path]:
    """The pre-#89 extension-stripped sidecar path for ``rel``, or None.

    None for spreadsheets (never named that way) and for extensionless sources
    (whose legacy name equals the new one).
    """
    rel = Path(rel)
    if not rel.suffix or rel.suffix.lower() in SPREADSHEET_SUFFIXES:
        return None
    return rel.with_suffix(SIDECAR_SUFFIX)


def _recorded_path(data: object) -> Optional[Path]:
    cp = data.get("current_path") if isinstance(data, dict) else None
    return Path(cp) if isinstance(cp, str) and cp else None


def legacy_sidecar_owner(sc_path: Path, repo_root: Path,
                         data: Optional[dict] = None) -> Optional[Path]:
    """Repo-relative source a legacy-named sidecar belongs to, or None.

    The recorded ``current_path`` decides when present: the sidecar belongs to
    it only if this sidecar sits at that path's legacy name. Without a recorded
    path (pre-lifecycle sidecars), it belongs to the one same-stem source beside
    its mirror location; none or several (``foo.md`` + ``foo.pdf``) -> None.
    """
    sidecars_root = Path(repo_root) / ".carta" / "sidecars"
    try:
        sc_rel = Path(sc_path).relative_to(sidecars_root)
    except ValueError:
        return None
    if data is None:
        data = read_sidecar(Path(sc_path))
    if not isinstance(data, dict):
        return None
    recorded = _recorded_path(data)
    if recorded is not None:
        return recorded if legacy_sidecar_rel(recorded) == sc_rel else None
    candidates = legacy_candidates(sc_rel, repo_root)
    return candidates[0] if len(candidates) == 1 else None


def legacy_candidates(sc_rel: Path, repo_root: Path) -> list[Path]:
    """Existing sources whose legacy sidecar name is ``sc_rel`` (repo-relative, sorted)."""
    name = Path(sc_rel).name
    if not name.endswith(SIDECAR_SUFFIX):
        return []
    stem = name[: -len(SIDECAR_SUFFIX)]
    src_dir = Path(repo_root) / Path(sc_rel).parent
    try:
        entries = sorted(src_dir.iterdir())
    except OSError:
        return []
    out = []
    for p in entries:
        if p.stem != stem or not p.is_file():
            continue
        rel = p.relative_to(repo_root)
        if legacy_sidecar_rel(rel) == Path(sc_rel):
            out.append(rel)
    return out


def sidecar_path(file_path: Path, repo_root: Path) -> Path:
    """Return the ``.carta/sidecars/`` path holding a source file's sidecar.

    The extension-preserving name, unless only a legacy-named sidecar exists and
    it belongs to this file (see :func:`legacy_sidecar_owner`) — then that one,
    so state written before #89 is read and updated in place until it is
    renamed. Use :func:`canonical_sidecar_path` for the new name unconditionally.
    """
    repo_root = Path(repo_root)
    rel = Path(file_path).relative_to(repo_root)
    sidecars_root = repo_root / ".carta" / "sidecars"
    new = sidecars_root / sidecar_rel(rel)
    if new.exists():
        return new
    legacy_rel = legacy_sidecar_rel(rel)
    if legacy_rel is not None:
        legacy = sidecars_root / legacy_rel
        if legacy.is_file() and legacy_sidecar_owner(legacy, repo_root) == rel:
            return legacy
    return new


def canonical_sidecar_path(file_path: Path, repo_root: Path) -> Path:
    """The extension-preserving sidecar path for a source file (no legacy fallback)."""
    repo_root = Path(repo_root)
    return repo_root / ".carta" / "sidecars" / sidecar_rel(Path(file_path).relative_to(repo_root))


def is_canonical_sidecar(sc_path: Path, current_path: str, repo_root: Path) -> bool:
    """Whether ``sc_path`` is the sidecar of record for ``current_path``.

    True at the extension-preserving name, or at the legacy name while no
    extension-preserving sidecar exists for that source. False for misplaced
    copies (e.g. a nested ``.carta/sidecars/.worktrees/...`` tree).
    """
    sidecars_root = Path(repo_root) / ".carta" / "sidecars"
    try:
        actual = Path(sc_path).relative_to(sidecars_root)
    except ValueError:
        return False
    cp = Path(current_path)
    new_rel = sidecar_rel(cp)
    if actual == new_rel:
        return True
    return actual == legacy_sidecar_rel(cp) and not (sidecars_root / new_rel).exists()


_SLUG_TEXT_MAX = 63  # readable part; total slug is at most this + 9 ("-" + 8 hex)


def slug_for_path(rel_path: Path) -> str:
    """Unique, stable slug for a repo-relative source path (#89).

    ``<kebab-cased path incl. extension>-<first 8 hex of sha1(posix path)>``,
    e.g. ``docs/v2/overview.md`` -> ``docs-v2-overview-md-1a2b3c4d``. The readable
    part keeps the tail of long paths (the filename is the informative end); the
    hash keeps apart paths that kebab-case to the same text (``a_b.md`` /
    ``a-b.md``) or are cut short by the cap.

    Only newly inducted sidecars use it. A sidecar is located by its source path,
    never by slug, so existing sidecars keep their stored slug and keep resolving.
    """
    posix = Path(rel_path).as_posix()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", posix).strip("-").lower()
    if len(text) > _SLUG_TEXT_MAX:
        text = text[-_SLUG_TEXT_MAX:].lstrip("-")
    digest = hashlib.sha1(posix.encode("utf-8")).hexdigest()[:8]
    return f"{text}-{digest}" if text else digest


def infer_doc_type(file_path: Path) -> str:
    """Infer doc_type from the file's parent directory name."""
    for parent in file_path.parents:
        if parent.name in _PATH_TYPE_MAP:
            return _PATH_TYPE_MAP[parent.name]
    return "unknown"


def resolve_doc_type(file_path: Path, rel_path: Path) -> str:
    """Resolve a file's doc_type: explicit frontmatter wins, else parent-dir inference.

    Args:
        file_path: absolute path (read for frontmatter when markdown).
        rel_path: repo-relative path (parent names drive inference).
    """
    if file_path.suffix.lower() in MARKDOWN_SUFFIXES:
        from carta.scanner.scanner import parse_frontmatter
        try:
            # parse_frontmatter handles malformed YAML itself (returns None);
            # the except is fail-open for unreadable/binary/non-UTF-8 files,
            # which fall through to path inference like any other file.
            fm = parse_frontmatter(file_path) or {}
        except Exception:
            fm = {}
        fm_type = fm.get("doc_type")
        if isinstance(fm_type, str) and fm_type.strip():
            return fm_type.strip()
    return infer_doc_type(rel_path)


def generate_sidecar_stub(
    file_path: Path,
    repo_root: Path,
    cfg: dict,
    notes: Optional[str] = None,
) -> dict:
    """Generate a sidecar stub dict for a file awaiting induction.

    Args:
        file_path: absolute path to the source file.
        repo_root: absolute path to the repo root.
        cfg: carta config dict (used to derive the collection name).
        notes: optional free-text notes.
    """
    rel_path = file_path.relative_to(repo_root)
    doc_type = resolve_doc_type(file_path, rel_path)
    slug = slug_for_path(rel_path)
    suffix = file_path.suffix.lower()
    if suffix in MARKDOWN_SUFFIXES:
        file_type = "markdown"
    elif suffix in SPREADSHEET_SUFFIXES:
        file_type = "spreadsheet"
    else:
        file_type = "pdf"

    stub = {
        "slug": slug,
        "doc_type": doc_type,
        "file_type": file_type,
        "current_path": str(rel_path),
        "status": "pending",
        "indexed_at": None,
        "chunk_count": None,
        "image_count": None,
        "image_chunks": None,
        "file_mtime": None,
        "collection": collection_for_doc_type(cfg, doc_type),
        "spec_summary": None,
        "notes": notes or "",
        # Lifecycle fields (Plan 999.1-02)
        "file_hash": None,
        "hash_algorithm": "sha256",
        "generation": 0,
        "last_hash_check_at": None,
        "version_history": [],
        # Vision extraction metadata (Plan 999.4-04)
        "vision": {
            "enabled": False,
            "pages_analyzed": 0,
            "extraction_summary": {
                "glm_ocr_pages": 0,
                "llava_pages": 0,
                "hybrid_pages": 0,
            },
            "page_details": [],  # List of per-page extraction info
        },
    }

    return stub


def write_sidecar(file_path: Path, stub: dict, repo_root: Path) -> Path:
    """Write sidecar YAML to .carta/sidecars/ mirroring repo structure. Returns the sidecar path.

    Atomic (temp file + ``os.replace``, #182): a crash mid-write leaves the
    previous sidecar, never a truncated one.
    """
    return write_yaml_atomic(sidecar_path(file_path, repo_root), stub)


def read_sidecar(sidecar_path: Path) -> Optional[dict]:
    """Read and parse a .embed-meta.yaml sidecar. Returns None on error, or when it
    holds something other than a mapping."""
    try:
        with open(sidecar_path) as f:
            data = yaml.safe_load(f)
    except (OSError, ValueError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def safe_slug(slug: object, rel_path: Path) -> str:
    """``slug`` when it is plain text, else the slug derived from the source path.

    Files are named after it, so it may not be a path."""
    if (isinstance(slug, str) and slug and slug not in (".", "..")
            and not any(c in slug for c in "/\\\0")):
        return slug
    return slug_for_path(rel_path)


def checked_sidecar(guard: SourceGuard, data: dict) -> Optional[tuple[Path, dict]]:
    """``(source file, data)`` for a sidecar, or None when its source must not be read.

    The one place where fields of a sidecar, which may come from a cloned repository,
    become names: ``current_path`` is made repo-relative (it is also the key for index
    updates), ``slug`` is a plain name, and ``doc_type`` (which picks the collection)
    and ``status`` are text.
    """
    source = guard.source(data.get("current_path"))
    if source is None:
        return None
    if source.suffix.lower() not in EMBEDDABLE_SUFFIXES | AUDIO_SUFFIXES:
        guard.warn(data["current_path"], "its source is not a file type Carta embeds")
        return None
    rel = source.relative_to(guard.repo_root)
    data = {**data, "current_path": str(rel)}
    if "slug" in data:
        data["slug"] = safe_slug(data["slug"], rel)
    for key, default in (("doc_type", "unknown"), ("status", None)):
        if key in data and not isinstance(data[key], str):
            data[key] = default
    return source, data


def iter_canonical_sidecars(repo_root: Path, cfg: Optional[dict] = None
                            ) -> Iterator[tuple[Path, dict]]:
    """Yield ``(sidecar_path, data)`` for every canonically-located sidecar.

    Walks ``.carta/sidecars/`` and yields only sidecars that:
      - parse to a mapping (corrupt/non-dict files are skipped),
      - carry a ``current_path``, and
      - sit at the canonical location their ``current_path`` maps to (see
        :func:`is_canonical_sidecar`: the extension-preserving name, or the
        legacy name while no extension-preserving one exists), and
      - name a source this repository may read (:class:`SourceGuard`, which warns
        about the others; ``cfg`` gives it ``docs_root``).

    The data yielded went through :func:`checked_sidecar`.

    This skips misplaced/nested junk copies (e.g. an accidental
    ``.carta/sidecars/.worktrees/x/.carta/sidecars/foo.embed-meta.yaml`` whose
    ``current_path`` resolves to a real repo file it does not own), which would
    otherwise produce phantom duplicate entries in any sidecar scan.
    """
    guard = SourceGuard(repo_root, cfg)
    for sc_path in iter_sidecar_files(repo_root):
        data = read_sidecar(sc_path)
        if not isinstance(data, dict):
            continue
        current_path = data.get("current_path")
        if current_path is None or current_path == "":
            continue
        checked = checked_sidecar(guard, data)
        if checked is None:
            continue
        data = checked[1]
        if not is_canonical_sidecar(sc_path, data["current_path"], repo_root):
            continue
        yield sc_path, data
