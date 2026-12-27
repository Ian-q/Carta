"""Carta documentation structural scanner."""

import json
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Optional

import yaml

from carta.embed.filetypes import AUDIO_SUFFIXES, INDUCTION_CHECK_SUFFIXES
from carta.graph.paths import ALWAYS_EXCLUDED_DIRS, is_excluded_rel
from carta.embed.containment import (
    SourceGuard, docs_root_problem, inside_repo, require_writable,
)
from carta.embed.sidecar_walk import iter_sidecar_files


# ---------------------------------------------------------------------------
# Frontmatter
# ---------------------------------------------------------------------------

def parse_frontmatter(doc_path: Path) -> Optional[dict]:
    """Return parsed YAML frontmatter dict, or None if none present."""
    try:
        # utf-8-sig strips a BOM (which would defeat the leading '---' check);
        # errors="replace" stops a stray non-UTF8 byte from crashing the whole
        # scan + graph build, which call this unguarded over every doc.
        text = doc_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    if end == -1:
        return None
    yaml_block = text[3:end].strip()
    try:
        data = yaml.safe_load(yaml_block)
        if not isinstance(data, dict):
            return None
        # Normalize date objects to ISO strings so callers always get strings
        for key, value in data.items():
            if isinstance(value, (date, datetime)):
                data[key] = value.isoformat()
        return data
    except yaml.YAMLError:
        return None


# ---------------------------------------------------------------------------
# Exclusion helpers
# ---------------------------------------------------------------------------

# Machine/tooling dirs that are never valid scan targets — excluded regardless
# of user config, like .git (skipped in _iter_md_files). Existing repos carry a
# config.yaml whose excluded_paths replaces DEFAULTS wholesale (_deep_merge does
# not merge lists), so DEFAULTS alone would never reach them. The list and the
# matching rule live in carta.graph.paths (stdlib-only, so the graph arm can use
# them without loading the vector stack); this alias keeps the old name.
_ALWAYS_EXCLUDED_DIRS = ALWAYS_EXCLUDED_DIRS


def is_excluded(file_path: Path, cfg: dict, repo_root: Path) -> bool:
    """Return True if file_path matches any excluded_paths pattern in cfg, falls
    under an always-excluded machine/tooling dir, or has a junk name (``~$*``,
    ``._*``, ...). Delegates to ``carta.graph.paths.is_excluded_rel``."""
    try:
        rel = file_path.relative_to(repo_root).as_posix()
    except ValueError:
        rel = file_path.as_posix()
    return is_excluded_rel(rel, cfg.get("excluded_paths", []) or [])


# ---------------------------------------------------------------------------
# File discovery helpers
# ---------------------------------------------------------------------------

def _iter_md_files(repo_root: Path):
    """Yield all .md files under repo_root, skipping .git."""
    for p in repo_root.rglob("*.md"):
        if ".git" in p.parts:
            continue
        yield p


# ---------------------------------------------------------------------------
# Structural checks
# ---------------------------------------------------------------------------

# Standard root-level markdown / convention files — never flagged as homeless_doc.
DEFAULT_HOMELESS_ROOT_WHITELIST = frozenset({
    "README.md",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "LICENSE.md",
    "CLAUDE.md",
    "AGENTS.md",
    "GEMINI.md",
    "BUGS.md",
    ".cursorrules",
    "CODEOWNERS",
})

# Directory prefixes whose markdown is an intentional home, not homeless_doc.
# Skills live as `skills/<name>/SKILL.md` (and the bundled `carta/skills/` mirror)
# by convention — outside docs/ on purpose.
DEFAULT_HOMELESS_DIR_WHITELIST = ("skills/", "carta/skills/")


def _anchor_basenames(cfg: dict) -> set[str]:
    """Basenames for anchor_doc / anchor_docs (paths like ./CLAUDE.md → CLAUDE.md)."""
    names: set[str] = set()
    anchor_doc = cfg.get("anchor_doc")
    if anchor_doc:
        names.add(Path(anchor_doc).name)
    for item in cfg.get("anchor_docs", []) or []:
        names.add(Path(item).name)
    return names


def check_homeless_docs(repo_root: Path, cfg: dict) -> list:
    """Flag .md files outside docs/ that aren't README.md, anchor_doc, or excluded."""
    issues = []
    docs_root = repo_root / cfg.get("docs_root", "docs/").rstrip("/")
    anchor_names = _anchor_basenames(cfg)
    for p in _iter_md_files(repo_root):
        if p.name == "README.md":
            continue
        if p.name in DEFAULT_HOMELESS_ROOT_WHITELIST:
            continue
        if p.name in anchor_names:
            continue
        if is_excluded(p, cfg, repo_root):
            continue
        rel = str(p.relative_to(repo_root))
        if any(rel.startswith(prefix) for prefix in DEFAULT_HOMELESS_DIR_WHITELIST):
            continue  # intentional skill home — not homeless
        try:
            p.relative_to(docs_root)
            continue  # inside docs/ — fine
        except ValueError:
            pass
        issues.append({
            "type": "homeless_doc",
            "severity": "warning",
            "doc": rel,
            "detail": f"{rel} is outside docs/ and is not a README",
        })
    return issues


def check_broken_related(doc_path: Path, frontmatter: dict, repo_root: Path, doc_index: dict | None = None) -> list:
    """Flag related: entries that are truly unresolvable (no resolver tier can find them).

    When *doc_index* is provided the check delegates to :func:`~carta.search.graph.resolve_entry`
    so that non-canonical-but-resolvable entries (e.g. bare ids) are *not* flagged here —
    those are the responsibility of :func:`check_noncanonical_related`.  When *doc_index*
    is ``None`` the legacy behaviour (literal path existence check) is preserved so that
    call sites that don't have an index available still work.
    """
    from carta.search.graph import resolve_entry  # local import — avoids circular import

    issues = []
    for rel_path in frontmatter.get("related") or []:
        if not isinstance(rel_path, str) or not rel_path.strip():
            continue
        if inside_repo(repo_root, rel_path) and (repo_root / rel_path).exists():
            continue
        # With a doc_index use the resolver: only flag if NO tier resolves it.
        if doc_index is not None:
            if resolve_entry(rel_path, doc_index, repo_root) is not None:
                continue  # resolvable (but non-canonical) — check_noncanonical_related handles it
        rel_doc = str(doc_path.relative_to(repo_root))
        issues.append({
            "type": "broken_related",
            "severity": "error",
            "doc": rel_doc,
            "detail": f"related: entry '{rel_path}' does not exist",
            "related_file": rel_path,
        })
    return issues


def check_noncanonical_related(doc_path: Path, frontmatter: dict, doc_index: dict, repo_root: Path) -> list:
    """Flag related: entries that resolve only via a fallback tier (non-canonical —
    e.g. a bare id or a missing-docs/-prefix path).

    A canonical entry (an exact, existing repo-root path) produces no finding.
    A truly-unresolvable entry also produces no finding here — that case is
    owned solely by :func:`check_broken_related` to avoid double-reporting.
    This feeds the linking sweep so entries get rewritten to canonical paths
    over time; search itself resolves them regardless via resolve_entry.
    """
    from carta.search.graph import resolve_entry  # local import — avoids circular import
    issues = []
    rel_doc = str(doc_path.relative_to(repo_root))
    for entry in frontmatter.get("related") or []:
        if not isinstance(entry, str) or not entry.strip():
            continue
        if (repo_root / entry).exists():
            continue  # already canonical — no finding
        resolved = resolve_entry(entry, doc_index, repo_root)
        if resolved is not None:
            issues.append({
                "type": "noncanonical_related",
                "severity": "warning",
                "doc": rel_doc,
                "detail": f"related: entry '{entry}' is non-canonical; use '{resolved}'",
                "related_file": entry,
                "suggested": resolved,
                "resolves": True,
            })
        # resolved is None → truly broken; check_broken_related handles it — no finding here
    return issues


def check_one_way_links(
    doc_path: Path,
    frontmatter: dict,
    docs_with_frontmatter: dict,
    repo_root: Path,
) -> list:
    """Flag related: entries that are not reciprocated by the target document.

    When doc A lists doc B in its related: field, this check verifies that
    doc B also lists doc A in its own related: field.  If the back-link is
    absent a ``one_way_link`` warning is emitted for doc A so that humans (or
    agents) know the graph edge is not bidirectional.

    Only docs that *exist* and have parseable frontmatter are checked — broken
    or missing-frontmatter targets are already flagged by other checks.

    Args:
        doc_path: Absolute path of the document being checked.
        frontmatter: Parsed frontmatter dict for doc_path.
        docs_with_frontmatter: Mapping of ``str(relative_path)`` → frontmatter
            dict (or None) for every tracked document in the repo.
        repo_root: Repository root used to compute relative paths.

    Returns:
        List of issue dicts with type ``one_way_link``.
    """
    issues = []
    rel_doc = str(doc_path.relative_to(repo_root))
    for rel_path in frontmatter.get("related") or []:
        target = repo_root / rel_path
        if not target.exists():
            continue  # already handled by check_broken_related
        target_fm = docs_with_frontmatter.get(rel_path)
        if target_fm is None:
            continue  # target has no frontmatter — not a structural error here
        back_links = [str(r) for r in (target_fm.get("related") or [])]
        if rel_doc not in back_links:
            issues.append({
                "type": "one_way_link",
                "severity": "warning",
                "doc": rel_doc,
                "detail": (
                    f"{rel_doc} lists '{rel_path}' in related:, "
                    f"but '{rel_path}' does not list {rel_doc} back"
                ),
                "related_file": rel_path,
            })
    return issues


def check_missing_frontmatter(doc_path: Path, frontmatter) -> Optional[dict]:
    """Return an issue if a tracked doc has no frontmatter."""
    if frontmatter is None:
        return {
            "type": "missing_frontmatter",
            "severity": "info",
            "doc": str(doc_path),
            "detail": "No YAML frontmatter block found",
        }
    return None


def check_prototype_doc(doc_path: Path, frontmatter: dict, repo_root: Path) -> Optional[dict]:
    """Return an info issue for docs with status: prototype."""
    if frontmatter.get("status") == "prototype":
        return {
            "type": "prototype_doc",
            "severity": "info",
            "doc": str(doc_path.relative_to(repo_root)),
            "detail": "Prototype-scoped doc — set status: archived when no longer current.",
        }
    return None


# Statuses that skip time-based checks — doc is intentionally static
_STATIC_STATUSES = frozenset(["prototype", "archived"])


def check_stale_last_reviewed(
    doc_path: Path, frontmatter: dict, threshold_days: int, reference_date: date
) -> list:
    """Flag docs where last_reviewed is older than threshold_days."""
    if frontmatter.get("status") in _STATIC_STATUSES:
        return []
    lr = frontmatter.get("last_reviewed")
    if not lr:
        return []
    if isinstance(lr, str):
        try:
            reviewed = date.fromisoformat(lr)
        except ValueError:
            return []
    elif isinstance(lr, date):
        reviewed = lr
    else:
        return []

    delta = (reference_date - reviewed).days
    if delta > threshold_days:
        return [{
            "type": "stale_last_reviewed",
            "severity": "warning",
            "doc": str(doc_path),
            "detail": f"last_reviewed {lr} is {delta} days ago (threshold: {threshold_days})",
        }]
    return []


def get_file_last_commit_date(repo_root: Path, file_path: Path) -> Optional[date]:
    """Return the date of the most recent git commit touching file_path, or None."""
    result = subprocess.run(
        ["git", "log", "-1", "--format=%as", "--", str(file_path)],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    stdout = result.stdout.strip()
    if not stdout:
        return None
    try:
        return date.fromisoformat(stdout)
    except ValueError:
        return None


def check_related_drift(doc_path: Path, frontmatter: dict, repo_root: Path) -> list:
    """Flag when a related: file was git-committed after this doc's last_reviewed."""
    if frontmatter.get("status") in _STATIC_STATUSES:
        return []
    lr = frontmatter.get("last_reviewed")
    if not lr:
        return []
    if isinstance(lr, str):
        try:
            reviewed = date.fromisoformat(str(lr))
        except ValueError:
            return []
    elif isinstance(lr, date):
        reviewed = lr
    else:
        return []

    issues = []
    rel_doc = str(doc_path.relative_to(repo_root))
    for rel_path in frontmatter.get("related") or []:
        last_commit = get_file_last_commit_date(repo_root, Path(rel_path))
        if last_commit and last_commit > reviewed:
            issues.append({
                "type": "stale_related",
                "severity": "warning",
                "doc": rel_doc,
                "detail": f"{rel_path} modified {last_commit} but last_reviewed {lr}",
                "related_file": rel_path,
                "related_git_hash": None,
            })
    return issues


def build_inverted_index(docs_with_frontmatter: dict) -> dict:
    """Build inverted index: related_path -> set of docs that list it in related:."""
    idx: dict = {}
    for doc_path, fm in docs_with_frontmatter.items():
        if not fm:
            continue
        for rel in fm.get("related") or []:
            idx.setdefault(rel, set()).add(doc_path)
    return idx


# ---------------------------------------------------------------------------
# Related auto-suggest (semantic similarity)
# ---------------------------------------------------------------------------

_SUGGEST_SIMILARITY_THRESHOLD = 0.85

# Module-level aliases so tests can patch carta.scanner.scanner.QdrantClient etc.
try:
    from qdrant_client import QdrantClient
except ImportError:
    QdrantClient = None  # type: ignore[assignment,misc]

try:
    from carta.embed.embed import get_embedding
    from carta.config import collection_name
except Exception:
    get_embedding = None  # type: ignore[assignment]
    collection_name = None  # type: ignore[assignment]

from carta.embed.induct import sidecar_path as get_sidecar_path, is_canonical_sidecar


class RelatedSuggestUnavailable(Exception):
    """The vector backend is not there to ask: Ollama or Qdrant unreachable, or the
    doc collection does not exist yet. Benign — related suggestions are optional."""


def _is_backend_unavailable(exc: BaseException) -> bool:
    """True for "nothing to ask" failures; False for real ones that must be reported."""
    import requests
    from carta.trust import UntrustedServer
    if isinstance(exc, (requests.ConnectionError, requests.Timeout, UntrustedServer)):
        return True
    try:
        import httpx
        if isinstance(exc, httpx.TransportError):
            return True
    except ImportError:  # pragma: no cover - httpx ships with qdrant-client
        pass
    try:
        from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
    except ImportError:  # pragma: no cover
        return False
    if isinstance(exc, ResponseHandlingException):
        # qdrant-client wraps transport failures (connect refused, timeout) in this.
        return True
    if isinstance(exc, UnexpectedResponse) and exc.status_code == 404:
        return True  # collection not created yet: nothing embedded, nothing to suggest
    return False


def _query_related(
    doc_path: Path,
    frontmatter: dict,
    repo_root: Path,
    cfg: dict,
    threshold: float,
) -> list[dict]:
    """Core of :func:`suggest_related_for_doc`.

    Raises :class:`RelatedSuggestUnavailable` when the backend is not there to ask;
    any other failure propagates so the caller can report it (#178).
    """
    if frontmatter.get("related"):
        return []
    if QdrantClient is None or get_embedding is None or collection_name is None:
        raise RelatedSuggestUnavailable("qdrant-client or the embed pipeline is not importable")

    rel_doc = str(doc_path.relative_to(repo_root))
    try:
        doc_text = doc_path.read_text(encoding="utf-8", errors="ignore")[:2000]
    except OSError:
        return []  # one unreadable doc is not a failed check
    if not doc_text.strip():
        return []

    # A lookup against the index, not ingest: the query endpoint (#116).
    from carta.config import query_ollama_url
    from carta.embed.embed import query_dense
    ollama_url = query_ollama_url(cfg)
    model = cfg.get("embed", {}).get("ollama_model", "nomic-embed-text:latest")
    coll = collection_name(cfg, "doc")

    try:
        vec = get_embedding(doc_text, ollama_url=ollama_url, model=model)
        # Not carta.qdrant.make_client: this path treats qdrant-client as optional
        # (QdrantClient is None when it is missing, checked above), and tests
        # patch carta.scanner.scanner.QdrantClient.
        from carta.qdrant import client_kwargs
        client = QdrantClient(**client_kwargs(
            url=cfg.get("qdrant_url", "http://localhost:6333"), timeout=5))
        # query_dense passes using="dense" on named-vector (hybrid) collections, which
        # Qdrant requires there; without it every query 400'd and was swallowed (#178).
        hits = query_dense(client, coll, vec, limit=6, with_payload=True)
    except Exception as e:
        if _is_backend_unavailable(e):
            raise RelatedSuggestUnavailable(str(e)) from e
        raise

    suggestions = []
    for hit in hits.points:
        if hit.score < threshold:
            continue
        payload = hit.payload or {}
        source = payload.get("file_path", payload.get("slug", ""))
        if not source or source == rel_doc:
            continue
        suggestions.append({
            "doc": rel_doc,
            "suggested": source,
            "score": round(hit.score, 4),
        })
    return suggestions


def suggest_related_for_doc(
    doc_path: Path,
    frontmatter: dict,
    repo_root: Path,
    cfg: dict,
    threshold: float = _SUGGEST_SIMILARITY_THRESHOLD,
) -> list[dict]:
    """Return semantic-similarity-based related: suggestions for a doc with no links.

    Only runs when the doc has no existing related: entries. Returns [] when
    Qdrant/Ollama are unreachable or the doc collection does not exist yet; any
    other failure (a rejected query, a broken model) is raised, not hidden (#178).

    Returns list of suggestion dicts::

        [{"doc": "docs/widgets/FLOW.md", "suggested": "docs/widgets/TOPOLOGY.md", "score": 0.91}]
    """
    try:
        return _query_related(doc_path, frontmatter, repo_root, cfg, threshold)
    except RelatedSuggestUnavailable:
        return []


def suggest_related_for_all(
    tracked_docs: list,
    frontmatters: dict,
    repo_root: Path,
    cfg: dict,
    threshold: float = _SUGGEST_SIMILARITY_THRESHOLD,
    stats: dict | None = None,
) -> list[dict]:
    """Run suggest_related_for_doc over all docs that have no related: links.

    Stops at the first "backend unavailable" answer rather than asking again per
    doc. When *stats* is given, sets ``stats["related_suggest_check"]`` to ``ok``
    or ``unavailable``. Any other failure propagates.
    """
    if stats is not None:
        stats["related_suggest_check"] = "ok"
    all_suggestions: list[dict] = []
    for doc_path in tracked_docs:
        rel = str(doc_path.relative_to(repo_root))
        fm = frontmatters.get(rel) or {}
        try:
            all_suggestions.extend(_query_related(doc_path, fm, repo_root, cfg, threshold))
        except RelatedSuggestUnavailable:
            if stats is not None:
                stats["related_suggest_check"] = "unavailable"
            return all_suggestions
    return all_suggestions


def check_orphaned_doc(
    doc_path: Path, frontmatter, inverted_index: dict, repo_root: Path
) -> Optional[dict]:
    """Flag docs not referenced by any other doc's related: AND with no folder siblings.

    READMEs are exempt: a directory README is a navigational index / front-door,
    discoverable by structure rather than by graph edges, so having no inbound
    related: links is expected, not a problem (parallels check_homeless_docs'
    README skip). Without this, sole-README section indexes get false-flagged.
    """
    if doc_path.name == "README.md":
        return None
    rel = str(doc_path.relative_to(repo_root))
    if rel in inverted_index:
        return None
    siblings = [
        p for p in doc_path.parent.iterdir()
        if p.is_file() and p.suffix == ".md" and p != doc_path
    ]
    if siblings:
        return None
    return {
        "type": "orphaned_doc",
        "severity": "info",
        "doc": rel,
        "detail": f"{rel} has no inbound related: links and no folder siblings",
    }


def check_nested_docs_folders(repo_root: Path, cfg: dict = None) -> list:
    """Flag any */docs/ directory that isn't the root docs/."""
    cfg = cfg or {}
    issues = []
    docs_root = repo_root / cfg.get("docs_root", "docs/").rstrip("/")
    for p in repo_root.rglob("docs"):
        if not p.is_dir():
            continue
        if ".git" in p.parts:
            continue
        if p == docs_root:
            continue
        nested_dir = p
        rel = str(nested_dir.relative_to(repo_root))
        if is_excluded(nested_dir, cfg, repo_root):
            continue
        issues.append({
            "type": "nested_docs_folder",
            "severity": "warning",
            "doc": rel,
            "detail": f"Subdirectory {rel} is a docs/ folder — consolidate into root docs/",
        })
    return issues


# ---------------------------------------------------------------------------
# Sidecar (.embed-meta.yaml) support
# ---------------------------------------------------------------------------

def _iter_sidecar_files(repo_root: Path, cfg: dict):
    """Yield .embed-meta.yaml files under .carta/sidecars/ whose source isn't excluded.

    excluded_paths is interpreted against the sidecar's current_path (the source it
    references), not the sidecar's literal location. Otherwise an excluded_paths
    entry of '.carta/' (common in user configs predating the sidecar relocation)
    would silently filter every sidecar. Sidecars without current_path
    (pre-lifecycle) are yielded unconditionally.

    Non-canonical copies are skipped: a sidecar carrying a current_path whose
    location under sidecars_root does not equal where that current_path maps to is
    a stray duplicate — e.g. a whole sidecar tree replicated into
    ``.carta/sidecars/.worktrees/<wt>/.carta/sidecars/...`` by a worktree checkout
    or import. Scanning such a copy emits phantom sidecar_path_drift /
    broken_related findings for a source it does not own. (Mirrors the canonical
    check in ``carta.embed.induct.iter_canonical_sidecars``.)
    """
    sidecars_root = repo_root / ".carta" / "sidecars"
    if not sidecars_root.exists():
        return
    guard = SourceGuard(repo_root, cfg)
    for p in iter_sidecar_files(repo_root):  # nested/junk copies skipped
        data = parse_sidecar(p)
        current_path = data.get("current_path") if data else None
        if current_path:
            if guard.source(current_path) is None:
                continue
            if is_excluded(repo_root / current_path, cfg, repo_root):
                continue
            if not is_canonical_sidecar(p, current_path, repo_root):
                continue  # stray/nested junk copy, not this source's canonical sidecar
        yield p


def parse_sidecar(sidecar_path: Path) -> Optional[dict]:
    """Return parsed sidecar YAML dict, or None on error."""
    try:
        data = yaml.safe_load(sidecar_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (yaml.YAMLError, OSError):
        return None


def check_sidecar_path_drift(
    sidecar_path: Path, sidecar_data: dict, repo_root: Path
) -> Optional[dict]:
    """Flag if current_path in sidecar is missing or points to a non-existent file."""
    rel_sidecar = str(sidecar_path.relative_to(repo_root))
    current_path = sidecar_data.get("current_path")
    if not current_path:
        return {
            "type": "sidecar_missing_current_path",
            "severity": "info",
            "doc": rel_sidecar,
            "detail": "sidecar has no current_path field — cannot verify target file exists",
        }
    target = repo_root / current_path
    if not target.exists():
        return {
            "type": "sidecar_path_drift",
            "severity": "warning",
            "doc": rel_sidecar,
            "detail": f"current_path '{current_path}' does not exist — file may have moved or been deleted",
            "expected_path": current_path,
        }
    return None


def check_sidecar_broken_related(
    sidecar_path: Path, sidecar_data: dict, repo_root: Path
) -> list:
    """Flag related_docs entries in sidecar that don't resolve to real files."""
    issues = []
    rel_sidecar = str(sidecar_path.relative_to(repo_root))
    related = sidecar_data.get("related_docs")
    for rel_path in related if isinstance(related, list) else []:
        if (not isinstance(rel_path, str) or "\0" in rel_path
                or not inside_repo(repo_root, rel_path)
                or not (repo_root / rel_path).exists()):
            issues.append({
                "type": "sidecar_broken_related",
                "severity": "warning",
                "doc": rel_sidecar,
                "detail": f"related_docs entry '{rel_path}' does not exist",
                "related_file": rel_path,
            })
    return issues


# ---------------------------------------------------------------------------
# Embed file type checks (config-driven scan dirs)
# ---------------------------------------------------------------------------

# Derived from the single source in carta/embed/filetypes.py (#97).
_EMBED_EXTENSIONS = INDUCTION_CHECK_SUFFIXES


def _get_embed_scan_dirs(cfg: dict) -> list:
    """Return embed scan dirs from config, falling back to standard locations."""
    embed_cfg = cfg.get("embed", {})
    dirs = []
    ref = embed_cfg.get("reference_docs_path", "docs/reference/").rstrip("/")
    audio = embed_cfg.get("audio_path", "docs/audio/").rstrip("/")
    dirs.append(ref)
    dirs.append(f"{audio}/inputs")
    return dirs


def check_embed_induction_needed(repo_root: Path, cfg: dict = None) -> list:
    """Flag embeddable files (PDFs, audio) with no sidecar or an unfinished one."""
    from carta.embed.staleness import REPICKABLE_STATUSES
    issues = []
    scan_dirs = _get_embed_scan_dirs(cfg or {})
    guard = SourceGuard(repo_root, cfg)
    for scan_dir in scan_dirs:
        dir_path = repo_root / scan_dir
        if not dir_path.exists():
            continue
        for f in dir_path.rglob("*"):
            if f.suffix.lower() not in _EMBED_EXTENSIONS:
                continue
            if f.name.startswith("."):
                continue
            if guard.problem(f) is not None:
                continue  # `carta embed` will not read it
            rel = str(f.relative_to(repo_root))
            sidecar = get_sidecar_path(f, repo_root)
            if not sidecar.exists():
                issues.append({
                    "type": "embed_induction_needed",
                    "severity": "warning",
                    "doc": rel,
                    "detail": "Embeddable file has no .embed-meta.yaml sidecar.",
                })
            else:
                data = parse_sidecar(sidecar)
                if data and data.get("status") in REPICKABLE_STATUSES:
                    issues.append({
                        "type": "embed_induction_needed",
                        "severity": "warning",
                        "doc": rel,
                        "detail": f"Sidecar exists but status is '{data['status']}' — "
                                  f"not yet embedded.",
                    })
    return issues


def check_embed_drift(repo_root: Path, cfg: dict = None) -> list:
    """Flag embedded files whose mtime is newer than the sidecar's file_mtime.

    Only checks sidecars with status='embedded' and a file_mtime field.
    Returns list of issue dicts with type='embed_drift'.
    """
    import os
    issues = []
    scan_dirs = _get_embed_scan_dirs(cfg or {})
    guard = SourceGuard(repo_root, cfg)
    for scan_dir in scan_dirs:
        dir_path = repo_root / scan_dir
        if not dir_path.exists():
            continue
        for f in dir_path.rglob("*"):
            if f.suffix.lower() not in _EMBED_EXTENSIONS:
                continue
            if f.name.startswith("."):
                continue
            if guard.problem(f) is not None:
                continue  # `carta embed` will not read it
            sidecar = get_sidecar_path(f, repo_root)
            if not sidecar.exists():
                continue  # no sidecar = pending, not drift
            data = parse_sidecar(sidecar)
            if not data:
                continue
            if data.get("status") != "embedded":
                continue  # only check embedded files
            stored_mtime = data.get("file_mtime")
            if stored_mtime is None:
                continue  # legacy sidecar without mtime
            try:
                current_mtime = os.path.getmtime(str(f))
            except OSError:
                continue
            if current_mtime > stored_mtime:
                rel = str(f.relative_to(repo_root))
                issues.append({
                    "type": "embed_drift",
                    "severity": "warning",
                    "doc": rel,
                    "detail": f"File modified since last embed (mtime {current_mtime:.0f} > stored {stored_mtime:.0f})",
                })
    return issues


def check_embed_lfs_not_pulled(repo_root: Path, cfg: dict = None) -> list:
    """Flag embeddable files that are Git LFS pointers (content not pulled)."""
    issues = []
    scan_dirs = _get_embed_scan_dirs(cfg or {})
    guard = SourceGuard(repo_root, cfg)
    for scan_dir in scan_dirs:
        dir_path = repo_root / scan_dir
        if not dir_path.exists():
            continue
        for f in dir_path.rglob("*"):
            if f.suffix.lower() not in _EMBED_EXTENSIONS:
                continue
            if f.name.startswith("."):
                continue
            if guard.problem(f) is not None:
                continue
            try:
                head = f.read_bytes()[:128]
                if head.startswith(b"version https://git-lfs.github.com/spec/v1"):
                    rel = str(f.relative_to(repo_root))
                    issues.append({
                        "type": "embed_lfs_not_pulled",
                        "severity": "info",
                        "doc": rel,
                        "detail": "File is a Git LFS pointer — pull content before embedding.",
                    })
            except OSError:
                pass
    return issues


def check_embed_transcript_unprocessed(repo_root: Path, cfg: dict = None) -> list:
    """Flag audio files that have a transcript but no processed summary."""
    issues = []
    audio_base = (cfg or {}).get("embed", {}).get("audio_path", "docs/audio/").rstrip("/")
    transcripts_dir = repo_root / audio_base / "transcripts"
    processed_dir = repo_root / audio_base / "processed"
    inputs_dir = repo_root / audio_base / "inputs"

    if not transcripts_dir.exists() or not inputs_dir.exists():
        return issues

    guard = SourceGuard(repo_root, cfg)
    for transcript in transcripts_dir.glob("*.txt"):
        if guard.problem(transcript, typed=True) is not None:
            continue
        stem = transcript.stem
        summary = processed_dir / f"{stem}-summary.md" if processed_dir.exists() else None
        if summary and summary.exists():
            continue

        # The audio input's sidecar: extension-preserving (#89) for each same-stem
        # input, plus the legacy extension-stripped name.
        sc_dir = repo_root / ".carta" / "sidecars" / inputs_dir.relative_to(repo_root)
        sidecars = [get_sidecar_path(a, repo_root) for a in sorted(inputs_dir.iterdir())
                    if a.stem == stem and a.suffix.lower() in AUDIO_SUFFIXES and a.is_file()]
        sidecars.append(sc_dir / f"{stem}.embed-meta.yaml")
        if any((d := parse_sidecar(sc)) and d.get("status") in ("integrated", "fulfilled")
               for sc in sidecars if sc.exists()):
            continue

        rel = str(transcript.relative_to(repo_root))
        issues.append({
            "type": "embed_transcript_unprocessed",
            "severity": "warning",
            "doc": rel,
            "detail": "Transcript exists but no processed summary found.",
        })

    return issues


# ---------------------------------------------------------------------------
# Git hash utilities
# ---------------------------------------------------------------------------

def get_current_git_hash(repo_root: Path) -> Optional[str]:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root, capture_output=True, text=True
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    return result.stdout.strip()


def get_changed_since_hash(repo_root: Path, previous_hash: str, cfg: dict) -> list[str]:
    """Return .md and .embed-meta.yaml files changed since previous_hash, excluding excluded_paths."""
    changed: list[str] = []
    for pattern in ("*.md", "*.embed-meta.yaml"):
        result = subprocess.run(
            ["git", "diff", "--name-only", previous_hash, "HEAD", "--", pattern],
            cwd=repo_root, capture_output=True, text=True,
        )
        if result.returncode == 0:
            files = [f.strip() for f in result.stdout.splitlines() if f.strip()]
            changed.extend(f for f in files if not is_excluded(repo_root / f, cfg, repo_root))
    return changed


def _load_previous_scan(scan_output_path: Path) -> Optional[dict]:
    if scan_output_path.exists():
        try:
            return json.loads(scan_output_path.read_text())
        except (json.JSONDecodeError, OSError):
            return None
    return None


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def run_scan(
    repo_root: Path,
    cfg: dict,
    output_path: Optional[Path] = None,
    reference_date: Optional[date] = None,
    verbose: bool = False,
    progress=None,
) -> dict:
    """Run all structural checks and return the results dict.

    Args:
        repo_root: Root of the repository to scan.
        cfg: Config dict (from carta.config.load_config or a minimal dict for tests).
        output_path: Where to write scan-results.json. If None, written to repo_root/scan-results.json.
        reference_date: Override today's date for stale checks (useful in tests).

    Returns:
        JSON-serialisable dict with keys: scan_time, issues, stats, ...
    """
    import time
    t0 = time.monotonic()
    ref_date = reference_date or date.today()

    effective_output = output_path if output_path is not None else repo_root / "scan-results.json"

    if inside_repo(repo_root, str(effective_output)):
        require_writable(repo_root, effective_output, cfg)

    # Load previous scan for baseline hash
    previous_scan = _load_previous_scan(effective_output)
    previous_hash = previous_scan.get("run_at_git_hash") if previous_scan else None

    current_hash = get_current_git_hash(repo_root) or ""
    git_branch_result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=repo_root, capture_output=True, text=True
    )
    git_branch = git_branch_result.stdout.strip()

    # Collect all tracked docs (inside docs_root, not excluded)
    docs_root_rel = cfg.get("docs_root", "docs/").rstrip("/")
    docs_root = repo_root / docs_root_rel
    tracked_docs: list[Path] = []
    docs_problem = docs_root_problem(repo_root, str(cfg.get("docs_root") or "docs/"))
    if docs_problem:
        print(f"Warning: docs not scanned: {docs_problem}. Fix docs_root in "
              f".carta/config.yaml.", file=sys.stderr, flush=True)
    elif docs_root.exists():
        # Their text is sent to the embedding server (_query_related), so each file is
        # checked: a link may lead outside the repository.
        guard = SourceGuard(repo_root, cfg)
        for p in docs_root.rglob("*.md"):
            if not is_excluded(p, cfg, repo_root) and guard.problem(p) is None:
                tracked_docs.append(p)

    # Parse frontmatter for all tracked docs
    frontmatters = {str(p.relative_to(repo_root)): parse_frontmatter(p) for p in tracked_docs}

    # Build inverted index
    inverted_index = build_inverted_index(frontmatters)

    # Changed since last audit
    if previous_hash:
        changed = get_changed_since_hash(repo_root, previous_hash, cfg)
    else:
        # First run: list all .md / .embed-meta.yaml files tracked by git so that
        # changed_since_last_audit covers the entire repo (not just docs_root).
        result = subprocess.run(
            ["git", "ls-files"],
            cwd=repo_root, capture_output=True, text=True,
        )
        if result.returncode == 0:
            all_tracked = [f.strip() for f in result.stdout.splitlines() if f.strip()]
            changed = [
                f for f in all_tracked
                if (f.endswith(".md") or f.endswith(".embed-meta.yaml"))
                and not is_excluded(repo_root / f, cfg, repo_root)
            ]
        else:
            # Not a git repo — fall back to tracked_docs inside docs_root
            changed = [str(p.relative_to(repo_root)) for p in tracked_docs]

    # Run all checks
    issues: list[dict] = []
    if progress:
        progress.scan_step("checking structure")
    issues.extend(check_homeless_docs(repo_root, cfg))
    issues.extend(check_nested_docs_folders(repo_root, cfg))

    if progress:
        progress.scan_step(f"checking frontmatter and links ({len(tracked_docs)} docs)")
    threshold = cfg.get("stale_threshold_days", 30)
    from carta.search.graph import build_doc_index
    doc_index = build_doc_index(repo_root)
    for doc_path in tracked_docs:
        rel = str(doc_path.relative_to(repo_root))
        fm = frontmatters.get(rel)
        if fm is None:
            issue = check_missing_frontmatter(doc_path, fm)
            if issue:
                issue["doc"] = rel
                issues.append(issue)
            continue
        prototype = check_prototype_doc(doc_path, fm, repo_root)
        if prototype:
            issues.append(prototype)
        issues.extend(check_broken_related(doc_path, fm, repo_root, doc_index))
        issues.extend(check_noncanonical_related(doc_path, fm, doc_index, repo_root))
        issues.extend(check_one_way_links(doc_path, fm, frontmatters, repo_root))
        issues.extend(check_stale_last_reviewed(doc_path, fm, threshold, ref_date))
        issues.extend(check_related_drift(doc_path, fm, repo_root))
        orphan = check_orphaned_doc(doc_path, fm, inverted_index, repo_root)
        if orphan:
            issues.append(orphan)

    # Embed file type checks
    if progress:
        progress.scan_step("checking embeddable files")
    issues.extend(check_embed_induction_needed(repo_root, cfg))
    issues.extend(check_embed_lfs_not_pulled(repo_root, cfg))
    issues.extend(check_embed_transcript_unprocessed(repo_root, cfg))

    # Sidecar checks
    sidecar_files = list(_iter_sidecar_files(repo_root, cfg))
    if progress:
        progress.scan_step(f"checking sidecars ({len(sidecar_files)} files)")
    for sidecar_path in sidecar_files:
        data = parse_sidecar(sidecar_path)
        if data is None:
            rel = str(sidecar_path.relative_to(repo_root))
            issues.append({
                "type": "sidecar_parse_error",
                "severity": "error",
                "doc": rel,
                "detail": "Failed to parse sidecar YAML — check for syntax errors",
            })
            continue
        drift = check_sidecar_path_drift(sidecar_path, data, repo_root)
        if drift:
            issues.append(drift)
        issues.extend(check_sidecar_broken_related(sidecar_path, data, repo_root))

    # Graph arm: docs that name a repo path which no longer exists. Imported
    # lazily and fail-open: no git, a locked store or a bad pattern must never
    # fail the scan.
    if progress:
        progress.scan_step("checking mentioned paths")
    missing_mentions: list[dict] = []
    # "failed" is recorded: a check that could not run finds nothing, and
    # that must not read as a repository with nothing to find.
    missing_check = "ok"
    try:
        from carta.graph import scan as graph_scan
        missing_mentions = graph_scan.missing_path_findings(repo_root, cfg)
    except Exception:
        missing_mentions = []
        missing_check = "failed"
    issues.extend(missing_mentions)

    # Graph arm: identifiers a doc names that left the code, or that are
    # defined in too many places to resolve (#131). Both off by default; same
    # lazy import and the same rule that a check which failed says so.
    symbol_stats = {"symbol_check": "off", "dangling_symbols": 0, "ambiguous_symbols": 0}
    try:
        from carta.graph import symbol_scan
        symbol_issues, symbol_stats = symbol_scan.symbol_findings(repo_root, cfg)
        issues.extend(symbol_issues)
    except Exception:
        symbol_stats["symbol_check"] = "failed"

    # Related auto-suggest (semantic; degrades gracefully when Qdrant/Ollama unavailable)
    if progress:
        progress.scan_step("computing related: suggestions")
    # "unavailable" (Qdrant/Ollama down, nothing embedded) is benign; a real failure is
    # reported as "failed" and on stderr instead of reading as "no suggestions" (#178).
    related_stats = {"related_suggest_check": "ok"}
    try:
        related_suggestions = suggest_related_for_all(
            tracked_docs, frontmatters, repo_root, cfg, stats=related_stats)
    except Exception as e:
        related_suggestions = []
        related_stats["related_suggest_check"] = "failed"
        print(f"Warning: related: suggestions failed: {type(e).__name__}: {e}",
              file=sys.stderr)

    # Build stats
    by_severity = {"error": 0, "warning": 0, "info": 0}
    for i in issues:
        sev = i.get("severity", "info")
        by_severity[sev] = by_severity.get(sev, 0) + 1

    now = datetime.now()
    result = {
        "scan_time": now.isoformat(timespec="seconds"),
        # Legacy alias kept for compatibility
        "run_at": now.isoformat(timespec="seconds"),
        "run_at_git_hash": current_hash,
        "git_branch": git_branch,
        "issues": issues,
        "related_suggestions": related_suggestions,
        "changed_since_last_audit": changed,
        "stats": {
            "docs_scanned": len(tracked_docs),
            "with_frontmatter": sum(1 for fm in frontmatters.values() if fm is not None),
            "with_id": sum(1 for fm in frontmatters.values() if fm and fm.get("id")),
            "sidecars": len(sidecar_files),
            "homeless": sum(1 for i in issues if i["type"] == "homeless_doc"),
            "missing_path_mentions": len(missing_mentions),
            "missing_path_check": missing_check,
            "dangling_symbols": symbol_stats.get("dangling_symbols", 0),
            "ambiguous_symbols": symbol_stats.get("ambiguous_symbols", 0),
            "symbol_check": symbol_stats.get("symbol_check", "off"),
            "related_suggest_check": related_stats["related_suggest_check"],
            "by_status": {
                s: sum(1 for fm in frontmatters.values() if fm and fm.get("status") == s)
                for s in ("active", "prototype", "archived")
            },
            "issues_by_severity": by_severity,
        },
    }

    # Write output
    effective_output.parent.mkdir(parents=True, exist_ok=True)
    effective_output.write_text(json.dumps(result, indent=2, default=str))

    if progress:
        progress.scan_done(elapsed=time.monotonic() - t0, issue_count=len(issues))
    return result
