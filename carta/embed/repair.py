"""carta embed --repair: fix corpus-integrity issues found by integrity.scan.

Per affected file: delete ALL of its points from the _doc collection (any
generation, any legacy ID), then force re-embed through the fixed pipeline.
Files that no longer exist on disk, or whose extraction yields nothing, end up
purged + flagged rather than re-upserted; a missing file's sidecar is set back to
``pending``, so it is embedded again if the file returns (#221). Stuck-stale sidecars get their status
corrected in place.

For the _visual collection (#38 part 2): orphaned visual points (source gone)
are purged, while count mismatches for live files are re-queued for the
`--visual` drain rather than deleted — ColPali embeddings can't be re-created
deterministically, but the visual point IDs are idempotent so a re-drain
overwrites in place. The one exception is a live file whose only visual points
are for pages it no longer has: there is nothing to drain, so they are removed.

Text points of a deleted document that has no sidecar either are not touched by
``--repair``: ``carta embed --purge-orphans`` (:func:`purge_orphaned_points`) is
the only thing that deletes them.

Sidecars written before ``visual_text_chunks`` existed (#147) get the map filled
in from the drain's points already in Qdrant — a sidecar write, no re-embed and
no model call.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Callable

from qdrant_client.models import FieldCondition, Filter, MatchValue

from carta.config import collection_for_doc_type, collection_name
from carta.embed.induct import read_sidecar, sidecar_path
from carta.embed.integrity import scan_corpus_integrity
from carta.embed.orchestrator import run_embed_file
from carta.embed.orphans import has_sidecar, kept_lines, split_missing
from carta.embed.visual_queue import VISUAL_TEXT_CHUNKS_KEY
from carta.embed.containment import SourceGuard
from carta.qdrant import make_client
from carta.registry import unavailable_projects


def _delete_file_points(client, coll: str, rel_path: str) -> None:
    selector = Filter(
        must=[FieldCondition(key="file_path", match=MatchValue(value=rel_path))]
    )
    client.delete(collection_name=coll, points_selector=selector)


def _pages_to_requeue(src: Path, sc: dict, mismatch: dict) -> list[int] | None:
    """The pages to drain again for one visual mismatch; None when that is unknowable.

    The recorded pages plus any that have a point but no record. Pages past the
    end of the PDF are left out: draining one can only fail. With nothing but
    points that carry no page number, every page. [] means every point is for a
    page the file no longer has.
    """
    pages = {*(sc.get("visual_done") or []), *(sc.get("visual_pending") or []),
             *(mismatch.get("extra_pages") or [])}
    try:
        from carta.embed.flags import _pdf_page_count
        n_pages = _pdf_page_count(src)
    except Exception:
        return sorted(pages) or None
    if not pages:
        return list(range(1, n_pages + 1))
    return sorted(p for p in pages if 1 <= p <= n_pages)


def purge_orphaned_points(repo_root: Path, cfg: dict,
                          confirm: Callable[[int, int], bool],
                          include_unverified: bool = False) -> dict:
    """Delete the text points of documents with neither a source nor a sidecar (#221).

    Prints the files, then deletes only if ``confirm(n_files, n_points)`` is true,
    checking each file again after the answer. ``include_unverified`` adds the files
    git knows nothing about, with their ``_visual`` points (``--repair`` leaves those).
    Returns ``{"files", "points", "failed"}`` for what was deleted.
    """
    client = make_client(url=cfg["qdrant_url"], timeout=30)
    report = scan_corpus_integrity(cfg, repo_root, client=client)
    orphans = dict(report["orphaned_text_files"])
    kept = report["missing_kept_files"]
    if include_unverified:
        orphans |= {rel: k["points"] for rel, k in kept.items()
                    if k["unverified"] and not has_sidecar(repo_root, rel)}
        kept = {rel: k for rel, k in kept.items() if rel not in orphans}
    out = {"files": 0, "points": 0, "failed": 0}
    if kept:
        print(f"Leaving {len(kept)} missing file(s) alone:")
        for line in kept_lines(k["reason"] for k in kept.values()):
            print(f"  {line}")
        if any(k["unverified"] and not has_sidecar(repo_root, rel) for rel, k in kept.items()):
            print("  Those git cannot vouch for are deleted only with --include-unverified.")
    if not orphans:
        print("No orphaned text points.", flush=True)
        return out
    n_points = sum(sum(counts.values()) for counts in orphans.values())
    print(f"{len(orphans)} file(s) with no source and no sidecar, {n_points} point(s):")
    for rel, counts in orphans.items():
        print(f"  {rel}  ({', '.join(f'{n} in {coll}' for coll, n in counts.items())})")
    dead = unavailable_projects(cfg["project_name"])
    if dead:
        print(f"Registered checkouts of this project that are not on disk now, so not "
              f"checked ({len(dead)}):")
        for path in dead[:10]:
            print(f"  {path}")
        if len(dead) > 10:
            print(f"  … and {len(dead) - 10} more")
    sys.stdout.flush()
    if not confirm(len(orphans), n_points):
        return out
    # The question can stay open for hours: a file, its sidecar or a worktree may be back.
    gone, kept_now = split_missing(repo_root, cfg, orphans)
    if include_unverified:
        gone |= {rel for rel, k in kept_now.items() if k.unverified}
    for rel, counts in orphans.items():
        if rel not in gone or has_sidecar(repo_root, rel):
            print(f"  kept {rel}: no longer orphaned", flush=True)
            continue
        try:
            for coll in counts:
                _delete_file_points(client, coll, rel)
        except Exception as e:
            out["failed"] += 1
            print(f"  Warning: could not purge points for {rel} — {e}", flush=True)
            continue
        out["files"] += 1
        out["points"] += sum(counts.values())
    print(f"Purged {out['points']} point(s) of {out['files']} file(s).", flush=True)
    return out


def run_repair(repo_root: Path, cfg: dict, verbose: bool = True) -> dict:
    """Detect and repair corpus-integrity issues. Returns a summary dict."""
    client = make_client(url=cfg["qdrant_url"], timeout=30)
    report = scan_corpus_integrity(cfg, repo_root, client=client)
    # These names come from the index, not only from sidecars.
    guard = SourceGuard(repo_root, cfg)
    report["affected_files"] = [r for r in report["affected_files"]
                                if r == "" or guard.source(r) is not None]

    # Record per-page drain counts for sidecars that predate the field (#147).
    # Only a sidecar write: the points are already there and correct, so this
    # needs no re-embed, no OCR and no GPU. Files re-embedded below are skipped —
    # their purge empties the map anyway.
    affected_set = set(report["affected_files"])
    visual_text_recorded = 0
    if report.get("visual_text_untracked"):
        from carta.embed.sidecar_updates import _update_sidecar
        for rel, pages in report["visual_text_untracked"].items():
            if rel in affected_set:
                continue
            sc_path = sidecar_path(repo_root / rel, repo_root)
            if not sc_path.exists():
                continue
            _update_sidecar(sc_path, {
                VISUAL_TEXT_CHUNKS_KEY: {int(p): int(n) for p, n in sorted(pages.items())},
            })
            visual_text_recorded += 1
        if verbose and visual_text_recorded:
            print(
                f"  recorded visual OCR chunk counts for {visual_text_recorded} "
                f"sidecar(s) written before they were tracked (no re-embed)",
                flush=True,
            )

    if (not report["affected_files"] and not report["stuck_stale"]
            and not report.get("orphaned_visual_files")
            and not report.get("visual_count_mismatches")):
        if verbose and not visual_text_recorded:
            print("Corpus integrity: nothing to repair.", flush=True)
        return {"affected": 0, "repaired": 0, "purged_only": 0,
                "flagged": 0, "queued_visual": 0, "failed": 0, "stale_fixed": 0,
                "visual_purged": 0, "visual_requeued": 0,
                "visual_text_recorded": visual_text_recorded}

    repaired = purged_only = flagged = queued_visual = failed = 0
    for rel in report["affected_files"]:
        src = repo_root / rel
        if verbose:
            print(f"  repairing {rel}...", flush=True)
        try:
            # A note's points are in _notes, not _doc.
            doc_type = (read_sidecar(sidecar_path(src, repo_root)) or {}).get("doc_type")
            _delete_file_points(client, collection_for_doc_type(cfg, doc_type or "unknown"), rel)
        except Exception as e:
            print(f"  Warning: could not purge points for {rel} — {e}", flush=True)
        else:
            # The purge took the drain's OCR points too: restart their count, so a
            # re-embed that writes no text (pages queued for OCR) leaves a true map.
            sc_file = sidecar_path(src, repo_root)
            if sc_file.exists():
                from carta.embed.sidecar_updates import _update_sidecar
                updates = {VISUAL_TEXT_CHUNKS_KEY: {}}
                if not src.exists():
                    # Nothing re-embeds this one below, and a kept chunk_count would
                    # be a mismatch forever (#221). `carta doctor --fix` quarantines
                    # the orphan sidecar.
                    updates |= {"status": "pending", "chunk_count": 0,
                                "file_hash": None, "file_mtime": None}
                _update_sidecar(sc_file, updates)
        if not src.exists():
            purged_only += 1
            if verbose:
                print("    purged (file no longer on disk)", flush=True)
            continue
        try:
            result = run_embed_file(src, cfg, force=True)
            if result.get("chunks", 0) > 0:
                repaired += 1
            else:
                # Zero chunks: distinguish a genuine extraction failure from a
                # healthy two-pass-visual PDF whose pages were queued for the
                # --visual drainer (sidecar stays "embedded" in that case).
                sc = read_sidecar(sidecar_path(src, repo_root)) or {}
                # Both are terminal zero-chunk verdicts, not queued-visual PDFs.
                if sc.get("status") in ("extraction_failed", "no_text_content"):
                    flagged += 1
                else:
                    queued_visual += 1
                    if verbose:
                        print(
                            "    re-embedded; visual pages queued for pass-2 "
                            "(run `carta embed --visual` to drain)",
                            flush=True,
                        )
        except Exception as e:
            failed += 1
            print(f"  Error: re-embed failed for {rel} — {e}", flush=True)

    # Stuck-stale sidecars not otherwise affected: fix status in place.
    stale_fixed = 0
    affected = set(report["affected_files"])
    if report["stuck_stale"]:
        from carta.embed.sidecar_updates import _update_sidecar
        for rel in report["stuck_stale"]:
            if rel in affected:
                continue  # re-embed above already rewrote it
            sc = sidecar_path(repo_root / rel, repo_root)
            if sc.exists():
                _update_sidecar(sc, {"status": "embedded", "stale_as_of": None})
                stale_fixed += 1

    # _visual collection repair (#38 part 2).
    visual_coll = collection_name(cfg, "visual")
    visual_purged = visual_requeued = 0

    # Orphaned visual points (source gone): safe to purge — nothing to re-create.
    for rel in report.get("orphaned_visual_files", []):
        try:
            _delete_file_points(client, visual_coll, rel)
            visual_purged += 1
            if verbose:
                print(f"  purged orphaned _visual points for {rel}", flush=True)
        except Exception as e:
            print(f"  Warning: could not purge _visual points for {rel} — {e}", flush=True)

    # Count mismatches (source present): re-queue for re-drain, NEVER delete.
    # ColPali embeddings aren't deterministically reproducible, but the visual
    # point IDs are idempotent, so `carta embed --visual` overwrites in place.
    if report.get("visual_count_mismatches"):
        from carta.embed.sidecar_updates import _update_sidecar
        for rel, mismatch in report["visual_count_mismatches"].items():
            sc_path = sidecar_path(repo_root / rel, repo_root)
            sc = read_sidecar(sc_path) or {}
            pages = _pages_to_requeue(repo_root / rel, sc, mismatch)
            if not sc_path.exists():
                continue
            if pages is None:
                print(f"  Warning: {rel} has visual points but no recorded pages, and its "
                      f"pages cannot be read — left as is. Fix or replace the file, then "
                      f"run `carta flag {rel} --reason repair` and `carta embed --visual`",
                      flush=True)
                continue
            if not pages:
                from carta.embed.file_embed import _delete_visual_orphans
                _delete_visual_orphans(client, cfg, rel, [])
                # The record names those pages too: kept, it is a mismatch forever.
                _update_sidecar(sc_path, {"visual_pending": [], "visual_done": [], "visual_redo": []})
                visual_purged += 1
                if verbose:
                    print(f"  purged _visual points for pages {rel} no longer has", flush=True)
                continue
            _update_sidecar(sc_path, {"visual_pending": pages, "visual_done": [], "visual_redo": []})
            visual_requeued += 1
            if verbose:
                print(
                    f"  re-queued {len(pages)} visual page(s) for {rel}; "
                    f"run `carta embed --visual` to re-drain",
                    flush=True,
                )

    summary = {
        "affected": len(report["affected_files"]),
        "repaired": repaired,
        "purged_only": purged_only,
        "flagged": flagged,
        "queued_visual": queued_visual,
        "failed": failed,
        "stale_fixed": stale_fixed,
        "visual_purged": visual_purged,
        "visual_requeued": visual_requeued,
        "visual_text_recorded": visual_text_recorded,
    }
    if verbose:
        print(
            f"Repair complete: {repaired} re-embedded, {purged_only} purged, "
            f"{flagged} flagged extraction_failed, {queued_visual} queued for "
            f"visual pass, {failed} failed, "
            f"{stale_fixed} stale sidecar(s) corrected, "
            f"{visual_requeued} visual re-queued, {visual_purged} visual purged.",
            flush=True,
        )
    return summary
