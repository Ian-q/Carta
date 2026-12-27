"""Audit pipeline: detect inconsistencies across files, sidecars, and Qdrant.

This module provides structured detection of eight issue categories:
- orphaned_chunks: chunks in Qdrant with no matching sidecar
- missing_sidecars: files without .embed-meta.yaml but have chunks
- stale_sidecars: sidecars with mtime older than actual file
- hash_mismatches: file hash differs from sidecar record
- disconnected_files: files with no sidecar and no chunks
- qdrant_sidecar_mismatches: chunks don't align with sidecar metadata
- repeated_ocr_text: pages whose stored OCR text is one phrase repeated (#229)
- missing_source_sidecars: sidecars with no corresponding source file on disk

A sidecar and its points are matched by the repo-relative source path — the
sidecar's ``current_path`` and the payload's ``file_path`` — the same key
``carta/embed/integrity.py`` uses. Nothing in the embed pipeline writes a
``sidecar_id`` (#219).
"""

import hashlib
import os
from collections import Counter, defaultdict
from pathlib import Path
from datetime import datetime
from qdrant_client import QdrantClient

import yaml

from carta.config import collection_for_doc_type, collection_name
from carta.embed.discovery import _iter_inductable_files
from carta.embed.induct import iter_canonical_sidecars
from carta.embed.integrity import is_repeated_ocr
from carta.embed.lifecycle import compute_file_hash
from carta.scanner.scanner import is_excluded
from carta.embed.orphans import has_sidecar, split_missing
from carta.embed.containment import SourceGuard, docs_root_problem
from carta.embed.sidecar_walk import iter_sidecar_files
from carta.embed.visual_queue import VISUAL_TEXT_CHUNKS_KEY
from carta.qdrant import make_client

# Payload `source` of the visual drain's OCR points (see carta/embed/integrity.py):
# counted in the sidecar's visual_text_chunks, never in chunk_count (#147).
_DRAIN_SOURCE = "visual_drainer"


def _issue_id(prefix: str, rel: str) -> str:
    """A stable issue id for one source path (paths share long prefixes, so hash them)."""
    return f"{prefix}_{hashlib.sha1(rel.encode('utf-8')).hexdigest()[:8]}"


def _build_sidecar_registry(repo_root: Path, cfg: dict) -> dict:
    """Build registry of the canonical sidecars under .carta/sidecars/.

    Sidecars of excluded sources are left out.

    Returns:
        Dict mapping the source's repo-relative path (``current_path``) -> {
            "path": Path to sidecar file,
            "data": Parsed YAML content,
            "file_path": Path to source file if it exists, else None
        }
    """
    registry = {}
    for sc_path, data in iter_canonical_sidecars(repo_root, cfg):
        rel = data["current_path"]
        source_file = repo_root / rel
        if is_excluded(source_file, cfg, repo_root):
            continue
        registry[rel] = {
            "path": sc_path,
            "data": data,
            "file_path": source_file if source_file.exists() else None,
        }
    return registry


def _build_qdrant_chunk_index(client: QdrantClient, *collections: str) -> dict:
    """Index every point of the collections by its ``file_path`` payload.

    Points without a file_path (nothing to match them by) are skipped, and a
    collection that does not exist is empty. A failing scroll raises: a partial
    index would report every file it missed as a mismatch.

    Args:
        client: Connected Qdrant client
        collections: Collections to scan

    Returns:
        Dict mapping file_path -> [chunk_records with id, payload, collection]
    """
    index = {}
    for coll in collections:
        if not client.collection_exists(coll):
            continue
        # Page with Qdrant's returned cursor, never a point count: IDs are
        # UUIDs, so an integer offset truncates at the first batch (CA-17).
        offset = None
        while True:
            points, offset = client.scroll(
                collection_name=coll, limit=1000, offset=offset, with_vectors=False)
            for point in points:
                payload = point.payload or {}
                rel = payload.get("file_path")
                if not rel:
                    continue
                index.setdefault(rel, []).append({
                    "id": point.id,
                    "payload": payload,
                    "chunk_index": payload.get("chunk_index"),
                    "collection": coll,
                })
            if offset is None:
                break
    return index


def _without_sidecar(repo_root: Path, sidecar_registry: dict, qdrant_index: dict) -> list[str]:
    """Indexed files with no sidecar — counting the ones the registry leaves out
    (excluded source, unreadable YAML) as having one."""
    return [rel for rel in qdrant_index
            if rel not in sidecar_registry and not has_sidecar(repo_root, rel)]


def detect_orphaned_chunks(client: QdrantClient, cfg: dict, sidecar_registry: dict, qdrant_index: dict, repo_root: Path) -> list[dict]:
    """Detect chunks in Qdrant with neither a sidecar nor a source on disk.

    Missing files that another checkout or branch may have are not orphans (#221);
    run_audit counts them in ``summary.missing_kept_files``.

    Args:
        client: Qdrant client (for fetching chunk text if needed)
        cfg: Config dict
        sidecar_registry: Registry of sidecars from _build_sidecar_registry
        qdrant_index: Chunk index from _build_qdrant_chunk_index

    Returns:
        List of issue dicts with category="orphaned_chunks"
    """
    issues = []

    # A missing sidecar whose SOURCE still exists on disk is recoverable by
    # re-embedding — detect_missing_sidecars owns that case. "Orphaned" is
    # reserved for chunks with no live source file (deleted source; purge).
    gone, _kept = split_missing(
        repo_root, cfg, _without_sidecar(repo_root, sidecar_registry, qdrant_index))
    for rel in sorted(gone):
        chunks = qdrant_index[rel]

        # Orphaned: chunks exist but no sidecar and no live source file
        chunk_ids = [c["id"] for c in chunks]
        first_text = ""
        if chunks and chunks[0].get("payload", {}).get("text"):
            first_text = chunks[0]["payload"]["text"][:100]

        issues.append({
            "id": _issue_id("orphaned", rel),
            "category": "orphaned_chunks",
            "severity": "warning",
            "file_path": rel,
            "chunk_ids": chunk_ids,
            "chunk_count": len(chunks),
            "first_chunk_text": first_text,
            "fix": "carta embed --purge-orphans",
            "metadata": {
                "doc_type": chunks[0].get("payload", {}).get("doc_type", "unknown") if chunks else "unknown",
                "collection": chunks[0].get("collection") if chunks else None,
            }
        })

    return issues


def detect_missing_sidecars(repo_root: Path, cfg: dict, sidecar_registry: dict, qdrant_index: dict) -> list[dict]:
    """Detect files with chunks in Qdrant but no sidecar on disk.

    This indicates a partial failure or manual deletion of sidecar.

    Args:
        repo_root: Repository root
        cfg: Config dict
        sidecar_registry: Sidecars from _build_sidecar_registry
        qdrant_index: Chunks from _build_qdrant_chunk_index

    Returns:
        List of issue dicts with category="missing_sidecars"
    """
    issues = []

    for file_path, chunks in qdrant_index.items():
        if file_path in sidecar_registry or has_sidecar(repo_root, file_path):
            continue
        # Only a "missing sidecar" if the SOURCE still exists (re-embeddable).
        # Chunks with no live source are orphaned — detect_orphaned_chunks owns them.
        if not (repo_root / file_path).exists():
            continue

        issues.append({
            "id": _issue_id("missing_sidecar", file_path),
            "category": "missing_sidecars",
            "severity": "warning",
            "file_path": file_path,
            "chunk_count": len(chunks),
            "expected_sidecar_path": f".carta/sidecars/{file_path}.embed-meta.yaml",
        })

    return issues


def detect_stale_sidecars(repo_root: Path, cfg: dict, sidecar_registry: dict) -> list[dict]:
    """Detect sidecars where file mtime is newer than recorded mtime.

    Indicates file changed after embedding. A file whose content still has the
    recorded hash was only touched (a git checkout does that to every file), so
    it is not reported.

    Args:
        repo_root: Repository root
        cfg: Config dict
        sidecar_registry: Sidecars from _build_sidecar_registry

    Returns:
        List of issue dicts with category="stale_sidecars"
    """
    issues = []

    for rel, sidecar_info in sidecar_registry.items():
        file_path = sidecar_info.get("file_path")
        if not file_path or not file_path.exists():
            continue

        sidecar_data = sidecar_info["data"]
        recorded_mtime = sidecar_data.get("file_mtime")
        last_embedded = sidecar_data.get("last_embedded") or sidecar_data.get("indexed_at")

        if recorded_mtime is None:
            continue

        actual_mtime = os.path.getmtime(file_path)

        if actual_mtime > recorded_mtime:
            recorded_hash = sidecar_data.get("file_hash")
            if recorded_hash and compute_file_hash(file_path) == recorded_hash:
                continue
            # Compute how many days stale (indexed_at carries a timezone)
            embedded_dt = (datetime.fromisoformat(str(last_embedded)) if last_embedded
                           else datetime.fromtimestamp(recorded_mtime))
            days_stale = (datetime.now(embedded_dt.tzinfo) - embedded_dt).days

            issue = {
                "id": _issue_id("stale", rel),
                "category": "stale_sidecars",
                "severity": "info",
                "file_path": str(file_path.relative_to(repo_root)),
                "sidecar_path": str(sidecar_info["path"].relative_to(repo_root)),
                "last_embedded": str(last_embedded) if last_embedded else None,
                "file_mtime": datetime.fromtimestamp(actual_mtime).isoformat(),
                "days_stale": max(0, days_stale)
            }
            issues.append(issue)

    return issues


def detect_hash_mismatches(repo_root: Path, cfg: dict, sidecar_registry: dict) -> list[dict]:
    """Detect files where computed hash differs from sidecar record.

    Indicates file content changed (even if mtime same due to touch/clock skew).

    Args:
        repo_root: Repository root
        cfg: Config dict
        sidecar_registry: Sidecars from _build_sidecar_registry

    Returns:
        List of issue dicts with category="hash_mismatches"
    """
    issues = []

    for rel, sidecar_info in sidecar_registry.items():
        file_path = sidecar_info.get("file_path")
        if not file_path or not file_path.exists():
            continue

        sidecar_data = sidecar_info["data"]
        recorded_hash = sidecar_data.get("file_hash")

        if recorded_hash is None:
            continue

        actual_hash = compute_file_hash(file_path)

        if actual_hash != recorded_hash:
            issue = {
                "id": _issue_id("hash_mismatch", rel),
                "category": "hash_mismatches",
                "severity": "warning",
                "file_path": str(file_path.relative_to(repo_root)),
                "sidecar_path": str(sidecar_info["path"].relative_to(repo_root)),
                "recorded_hash": recorded_hash,
                "actual_hash": actual_hash
            }
            issues.append(issue)

    return issues


def detect_disconnected_files(repo_root: Path, cfg: dict, sidecar_registry: dict, qdrant_index: dict) -> list[dict]:
    """Detect discoverable files with no sidecar and no chunks in Qdrant.

    These files were never embedded or were removed from Qdrant only.

    Args:
        repo_root: Repository root
        cfg: Config dict with docs_root and excluded_paths
        sidecar_registry: Sidecars from _build_sidecar_registry
        qdrant_index: Chunks from _build_qdrant_chunk_index

    Returns:
        List of issue dicts with category="disconnected_files"
    """
    issues = []

    docs_root = repo_root / cfg.get("docs_root", "docs")

    if docs_root_problem(repo_root, str(docs_root)) or not docs_root.exists():
        return issues

    # Collect all files with sidecars or chunks
    covered_files = set()

    for sidecar_info in sidecar_registry.values():
        if sidecar_info.get("file_path"):
            covered_files.add(sidecar_info["file_path"])

    for chunks in qdrant_index.values():
        for chunk in chunks:
            file_path_str = chunk.get("payload", {}).get("file_path")
            if file_path_str:
                # Chunk payload file_path is repo-relative; discoverable_files and
                # sidecar coverage are absolute. Normalise to absolute so a file
                # that has chunks is recognised as covered (else it is wrongly
                # double-reported as disconnected "no sidecar, no chunks").
                covered_files.add(repo_root / file_path_str)

    # The files auto-induction would pick up: same suffixes (#97), same exclusions.
    guard = SourceGuard(repo_root, cfg)
    discoverable_files = [
        f for f in _iter_inductable_files(
            docs_root, repo_root=repo_root, excluded_paths=cfg.get("excluded_paths", []))
        if guard.problem(f) is None]

    # A folder whose letter case changed is the same folder on a case-insensitive
    # filesystem, while sidecars and points keep the old spelling.
    covered_by_folded = defaultdict(list)
    for covered in covered_files:
        covered_by_folded[str(covered).casefold()].append(covered)

    def is_covered(path: Path) -> bool:
        return path in covered_files or any(
            c.exists() and os.path.samefile(c, path)
            for c in covered_by_folded.get(str(path).casefold(), ()))

    # Find disconnected files
    for file_path in discoverable_files:
        if not is_covered(file_path):
            rel_path = file_path.relative_to(repo_root)
            issue = {
                "id": _issue_id("disconnected", rel_path.as_posix()),
                "category": "disconnected_files",
                "severity": "info",
                "file_path": str(rel_path),
                "reason": "File exists, no sidecar, no chunks in Qdrant"
            }
            issues.append(issue)

    return issues


def detect_qdrant_sidecar_mismatches(client: QdrantClient, cfg: dict, sidecar_registry: dict, qdrant_index: dict) -> list[dict]:
    """Detect chunks in Qdrant that don't match sidecar metadata.

    Compares the points in the collection the sidecar's doc_type routes to with
    ``chunk_count``, plus the visual drain's OCR points with ``visual_text_chunks``
    — left out for a sidecar written before that map existed (#147). Only finished
    sidecars are compared; a pending or failed file is expected to be out of step.

    Args:
        client: Qdrant client
        cfg: Config dict
        sidecar_registry: Sidecars from _build_sidecar_registry
        qdrant_index: Chunks from _build_qdrant_chunk_index

    Returns:
        List of issue dicts with category="qdrant_sidecar_mismatches"
    """
    issues = []

    for rel, sidecar_info in sidecar_registry.items():
        sidecar_data = sidecar_info["data"]
        if sidecar_data.get("status", "embedded") != "embedded":
            continue
        recorded_count = sidecar_data.get("chunk_count")
        coll = collection_for_doc_type(cfg, sidecar_data.get("doc_type", "unknown"))
        chunks = [c for c in qdrant_index.get(rel, []) if c["collection"] == coll]
        drain_map = sidecar_data.get(VISUAL_TEXT_CHUNKS_KEY)
        if not isinstance(drain_map, dict):
            chunks = [c for c in chunks if c["payload"].get("source") != _DRAIN_SOURCE]
        elif recorded_count is not None:
            recorded_count += sum(int(v or 0) for v in drain_map.values())
        actual_count = len(chunks)

        if recorded_count is not None and actual_count != recorded_count:
            issue = {
                "id": _issue_id("mismatch", rel),
                "category": "qdrant_sidecar_mismatches",
                "severity": "error",
                "file_path": rel,
                "recorded_chunk_count": recorded_count,
                "actual_chunk_count": actual_count,
                "chunk_ids": [c["id"] for c in chunks],
                "reason": f"Sidecar expects {recorded_count} chunks, Qdrant has {actual_count}"
            }
            issues.append(issue)

    return issues


def detect_missing_source_sidecars(repo_root: Path, cfg: dict, sidecar_registry: dict) -> list[dict]:
    """Detect sidecars in .carta/sidecars/ whose source file no longer exists.

    Args:
        repo_root: Repository root
        cfg: Config dict
        sidecar_registry: Sidecars from _build_sidecar_registry

    Returns:
        List of issue dicts with category="missing_source_sidecars"
    """
    issues = []
    sidecars_root = repo_root / ".carta" / "sidecars"
    if not sidecars_root.exists():
        return issues
    guard = SourceGuard(repo_root, cfg)
    for sc_path in iter_sidecar_files(repo_root):
        try:
            sidecar_data = yaml.safe_load(sc_path.read_text())
        except Exception:
            continue
        if not sidecar_data:
            continue
        current_path = sidecar_data.get("current_path")
        if not current_path:
            continue  # pre-lifecycle sidecar — skip
        if guard.source(current_path) is None:
            continue
        if is_excluded(repo_root / current_path, cfg, repo_root):
            continue
        if not (repo_root / current_path).exists():
            issues.append({
                "id": _issue_id("missing_source", current_path),
                "category": "missing_source_sidecars",
                "severity": "warning",
                "sidecar_path": str(sc_path.relative_to(repo_root)),
                "missing_source": current_path,
            })
    return issues


def detect_repeated_ocr(qdrant_index: dict) -> list[dict]:
    """Detect pages whose stored OCR text is a runaway repetition (#229).

    Only reported: `carta embed --visual --redo-repeated` redoes the pages.
    """
    issues = []
    for rel, chunks in sorted(qdrant_index.items()):
        bad = [c["payload"] for c in chunks if is_repeated_ocr(c.get("payload") or {})]
        if bad:
            issues.append({
                "id": _issue_id("repeated_ocr", rel),
                "category": "repeated_ocr_text",
                "severity": "warning",
                "file_path": rel,
                "chunk_count": len(bad),
                "pages": sorted({p["page_num"] for p in bad if isinstance(p.get("page_num"), int)}),
                "suggestion": "carta embed --visual --redo-repeated",
            })
    return issues


def run_audit(cfg: dict, repo_root: Path, verbose: bool = False) -> dict:
    """Run full audit and return results dict matching JSON schema.

    Args:
        cfg: Carta config dict
        repo_root: Repository root path
        verbose: Print progress to stdout

    Returns:
        Dict with summary and issues list matching JSON schema
    """
    start_time = datetime.now()

    if verbose:
        print("Audit: building sidecar registry...", flush=True)

    sidecar_registry = _build_sidecar_registry(repo_root, cfg)

    if verbose:
        print(f"Audit: found {len(sidecar_registry)} sidecars", flush=True)

    # Connect to Qdrant
    try:
        client = make_client(url=cfg.get("qdrant_url", "http://localhost:6333"), timeout=5)
        client.get_collections()
    except Exception as e:
        return {
            "summary": {
                "total_issues": -1,
                "error": f"Qdrant unreachable: {e}",
                "scanned_at": start_time.isoformat(),
                "repo_root": str(repo_root)
            },
            "issues": []
        }

    if verbose:
        print("Audit: building qdrant chunk index...", flush=True)

    # Curated notes route to {project}_notes; everything else to {project}_doc.
    collections = [collection_name(cfg, "doc"), collection_name(cfg, "notes")]
    try:
        qdrant_index = _build_qdrant_chunk_index(client, *collections)
    except Exception as e:
        return {
            "summary": {
                "total_issues": -1,
                "error": f"Qdrant scan failed: {e}",
                "scanned_at": start_time.isoformat(),
                "repo_root": str(repo_root)
            },
            "issues": []
        }

    if verbose:
        print(f"Audit: scanning for issues...", flush=True)

    # Run all detection functions
    all_issues = []
    all_issues.extend(detect_orphaned_chunks(client, cfg, sidecar_registry, qdrant_index, repo_root))
    all_issues.extend(detect_missing_sidecars(repo_root, cfg, sidecar_registry, qdrant_index))
    all_issues.extend(detect_stale_sidecars(repo_root, cfg, sidecar_registry))
    all_issues.extend(detect_hash_mismatches(repo_root, cfg, sidecar_registry))
    all_issues.extend(detect_disconnected_files(repo_root, cfg, sidecar_registry, qdrant_index))
    all_issues.extend(detect_qdrant_sidecar_mismatches(client, cfg, sidecar_registry, qdrant_index))
    all_issues.extend(detect_missing_source_sidecars(repo_root, cfg, sidecar_registry))
    all_issues.extend(detect_repeated_ocr(qdrant_index))

    _gone, kept = split_missing(
        repo_root, cfg, _without_sidecar(repo_root, sidecar_registry, qdrant_index))

    # Tally by category
    by_category = {}
    for issue in all_issues:
        cat = issue["category"]
        by_category[cat] = by_category.get(cat, 0) + 1

    result = {
        "summary": {
            "total_issues": len(all_issues),
            "by_category": by_category,
            "scanned_at": start_time.isoformat(),
            "repo_root": str(repo_root),
            "project_name": cfg.get("project_name", "unknown"),
            "collection_scanned": collections[0],
            "collections_scanned": collections,
            "missing_kept_files": len(kept),
            "missing_kept_reasons": dict(Counter(k.reason for k in kept.values())),
        },
        "issues": all_issues
    }

    if verbose:
        print(f"Audit complete: {len(all_issues)} issues found", flush=True)

    return result
