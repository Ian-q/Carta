"""Corpus-integrity scanning: detect point-ID collisions, empty-text points,
sidecar/Qdrant count mismatches, and stuck-stale sidecars.

Read-only — used by `carta doctor` (report) and `carta embed --repair`
(which re-embeds/purges what this module finds).
"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path


from carta.config import collection_name, collection_for_doc_type
from carta.embed.lifecycle import compute_file_hash
from carta.embed.induct import iter_canonical_sidecars
from carta.embed.enrichment import enrichment_is_stale
from carta.embed.orphans import has_sidecar, split_missing
from carta.embed.staleness import (
    REEMBED_KINDS, UNHASHED_CHANGED, UNHASHED_UNCHANGED, scan_staleness,
)
from carta.embed.visual_queue import VISUAL_FAILED_KEY, VISUAL_TEXT_CHUNKS_KEY, text_only_pages
from carta.qdrant import make_client
from carta.vision.repetition import looks_runaway

# Payload `source` of the points the `--visual` drain writes (visual_drain.VISUAL_DRAIN_SOURCE;
# not imported from there — integrity must not pull in the embed pipeline).
_DRAIN_SOURCE = "visual_drainer"


def _scroll_all(client, coll: str, scroll_filter=None):
    """Yield every point payload in a collection (no vectors)."""
    offset = None
    extra = {"scroll_filter": scroll_filter} if scroll_filter is not None else {}
    while True:
        points, offset = client.scroll(
            coll, limit=1000, offset=offset, with_payload=True, with_vectors=False, **extra
        )
        for p in points:
            yield p.payload or {}
        if offset is None:
            return


def is_repeated_ocr(payload: dict) -> bool:
    """True for a visual-drain text point holding a runaway repetition (#229) or Carta's
    own OCR instructions (#240)."""
    if payload.get("source") != _DRAIN_SOURCE:
        return False
    text = payload.get("text") or ""
    return looks_runaway(text) or is_prompt_echo(text)


def is_prompt_echo(text: str) -> bool:
    """Whether stored OCR text contains Carta's own OCR instructions (#240)."""
    from carta.vision.prompt_echo import has_prompt_echo
    from carta.vision.router import GLM_OCR_PROMPT
    return has_prompt_echo(text, GLM_OCR_PROMPT)


def find_repeated_ocr_pages(client, cfg: dict) -> dict[str, list[int]]:
    """{file_path: [page]} whose stored OCR text repeats itself. Read-only."""
    from qdrant_client.models import FieldCondition, Filter, MatchValue
    coll = collection_name(cfg, "doc")
    if not client.collection_exists(coll):
        return {}
    pages: dict[str, set] = defaultdict(set)
    only_drain = Filter(must=[
        FieldCondition(key="source", match=MatchValue(value=_DRAIN_SOURCE))])
    for payload in _scroll_all(client, coll, only_drain):
        if isinstance(payload.get("page_num"), int) and is_repeated_ocr(payload):
            pages[payload.get("file_path", "")].add(payload["page_num"])
    return {fp: sorted(p) for fp, p in sorted(pages.items())}


def _visual_page_drift(sc: dict, rel: str, n_points: int, point_pages: set,
                       colpali_in_scope: bool) -> dict | None:
    """The visual_count_mismatches entry for one live file, or None when in sync (#93).

    Whatever clears ``visual_done`` (re-embed, ``carta flag``, ``--repair``)
    moves those pages to ``visual_pending`` and leaves their ``_visual`` points
    for the re-drain to overwrite in place (stable per-page IDs) — deleting them
    would throw away the only ColPali vectors until the slow drain reruns. So a
    pending page may or may not have a point; only these are drift:

    * a done page with no point (``missing_pages``) — unless the file is outside
      ``colpali_scoped_paths``, where the drain never writes one, or the page
      was drained with ColPali off or not installed (``visual_text_only``, #226);
    * a point for a page neither done nor pending (``extra_pages``);
    * more points than distinct pages (duplicate/legacy IDs, or no page_num).
    """
    done = {p for p in (sc.get("visual_done") or []) if isinstance(p, int)}
    pending = {p for p in (sc.get("visual_pending") or []) if isinstance(p, int)}
    missing = sorted(done - point_pages - set(text_only_pages(sc))) if colpali_in_scope else []
    extra = sorted(point_pages - done - pending)
    if not missing and not extra and n_points == len(point_pages):
        return None
    return {
        "sidecar": len(sc.get("visual_done") or []),
        "qdrant": n_points,
        "missing_pages": missing,
        "extra_pages": extra,
        # Points beyond one per page: duplicate/legacy IDs, or points without
        # a page_num — explains a count gap with no missing/extra page.
        "duplicate_points": max(0, n_points - len(point_pages)),
    }


def scan_corpus_integrity(cfg: dict, repo_root: Path, client=None) -> dict:
    """Scan the project's _doc collection and sidecars for integrity issues.

    Args:
        cfg:       Carta config dict (must contain project_name, qdrant_url).
        repo_root: Absolute path to the repository root.
        client:    Optional pre-built QdrantClient (for testing / injection).

    Returns a dict with keys:
        slug_collisions:      {slug: [file_path, ...]} — slugs with >1 file_path
                              (informational; path-based IDs make this harmless)
        empty_files:          [file_path] — every point for the file has empty text
        partial_empty_files:  {file_path: n_empty} — some (not all) points empty
        count_mismatches:     {file_path: {"sidecar": n, "qdrant": n, ...}} — n
                              counts text-pass chunks plus the visual drain's
                              OCR chunks; when the file has drain chunks the
                              breakdown is in "text" and "visual_text"
                              ({"sidecar", "qdrant"} each).
                              Text-pass chunks are compared with chunk_count;
                              drain chunks (payload source "visual_drainer")
                              with the sum of visual_text_chunks (#147). A
                              sidecar written before that key existed has its
                              drain chunks left out of the comparison.
        visual_text_untracked: {file_path: {page: n}} — sidecars with drain
                              chunks in Qdrant but no visual_text_chunks map;
                              `--repair` records these counts (no re-embed)
        visual_failed_pages:  {file_path: n_pages} — pages whose drain recorded
                              failed image descriptions (#148); retried by
                              `carta embed --visual --retry-failed`
        repeated_ocr_pages:   {file_path: [page]} — pages whose stored OCR text is
                              a runaway repetition (#229); redone only by
                              `carta embed --visual --redo-repeated`
        stuck_stale:          [rel_path] — status="stale" but file hash matches disk
        affected_files:       sorted union of _doc files needing re-embed/purge
                              (empty + partial + count mismatches; slug collisions
                               and stuck_stale excluded)
        visual_count_mismatches: {file_path: {"sidecar": n_done, "qdrant": n,
                              "missing_pages": [...], "extra_pages": [...],
                              "duplicate_points": n}} —
                              real drift between the sidecar and the _visual
                              collection, reconciled per page (#93): a done page
                              with no point, a point for a page neither done nor
                              pending, or more points than pages. A pending
                              page's old point is NOT drift — re-embed, `carta
                              flag` and `--repair` requeue pages and the re-drain
                              overwrites those points in place.
        orphaned_visual_files: [file_path] — _visual points whose source is gone
        orphaned_text_files:  {file_path: {collection: n_points}} — _doc/_notes
                              points with neither a source nor a sidecar: a
                              deleted document that is still searchable (#221).
                              Only `carta embed --purge-orphans` removes them.
        missing_kept_files:   {file_path: {"points": {collection: n}, "reason": str,
                              "unverified": bool}} — points whose source is
                              missing here but not known to be deleted: another
                              checkout or branch has it, or that could not be
                              settled (carta/embed/orphans.py). Left out of every
                              bucket above. "unverified" ones git knows nothing
                              about: `--purge-orphans --include-unverified`
        stale_enrichments:    [file_path] — source files whose enrichment_source_hash
                              no longer matches their current file_hash (source
                              still exists — a missing source is orphaned instead)
        changed_since_embed:  [rel_path] — sources whose indexed content may not
                              match the file: hash differs from the sidecar's
                              file_hash, or no file_hash and touched since
                              embed (#152). Plain `carta embed` re-embeds them.
        unhashed_sidecars:    [rel_path] — sidecars with no file_hash (written
                              before #152). `carta embed` backfills the hash
                              (untouched) or re-embeds once (touched/unknown).
        orphaned_enrichments: [{"current_path", "enrichment_path"}] — sidecars
                              carrying enrichment_path whose SOURCE is missing/
                              renamed. Not repairable by re-embedding; the
                              extraction needs relocating or re-authoring.
    """
    if client is None:
        client = make_client(url=cfg["qdrant_url"], timeout=30)

    coll = collection_name(cfg, "doc")

    # Per-file tallies gathered from Qdrant payloads
    slug_files: dict[str, set] = defaultdict(set)
    per_file_counts: dict[str, int] = defaultdict(int)
    per_file_empty: dict[str, int] = defaultdict(int)
    # Visual-drain OCR points, per file and per page (#147).
    per_file_drain: dict[str, int] = defaultdict(int)
    per_file_drain_pages: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    repeated_ocr: dict[str, set] = defaultdict(set)

    if client.collection_exists(coll):
        for payload in _scroll_all(client, coll):
            fp = payload.get("file_path", "")
            slug = payload.get("slug", "")
            slug_files[slug].add(fp)
            per_file_counts[fp] += 1
            if payload.get("source") == _DRAIN_SOURCE:
                per_file_drain[fp] += 1
                page = payload.get("page_num")
                if isinstance(page, int):
                    per_file_drain_pages[fp][page] += 1
                    if is_repeated_ocr(payload):
                        repeated_ocr[fp].add(page)
            if not (payload.get("text") or "").strip():
                per_file_empty[fp] += 1

    # Slug collisions: same slug mapped to more than one file_path
    slug_collisions = {
        slug: sorted(files)
        for slug, files in slug_files.items()
        if len(files) > 1
    }

    # Files where every point has empty text
    empty_files = sorted(
        fp for fp, n in per_file_empty.items() if n == per_file_counts[fp]
    )

    # Files where some (but not all) points have empty text
    partial_empty_files = {
        fp: n
        for fp, n in sorted(per_file_empty.items())
        if 0 < n < per_file_counts[fp]
    }

    # _visual collection tallies: point count per file_path (#38 part 2).
    visual_coll = collection_name(cfg, "visual")
    visual_per_file_counts: dict[str, int] = defaultdict(int)
    visual_per_file_pages: dict[str, set] = defaultdict(set)
    if client.collection_exists(visual_coll):
        for payload in _scroll_all(client, visual_coll):
            fp = payload.get("file_path", "")
            visual_per_file_counts[fp] += 1
            page = payload.get("page_num")
            if isinstance(page, int):
                visual_per_file_pages[fp].add(page)

    # _notes collection tallies (CA-15): note doc_types (quirk/bug-note/helpful-note)
    # route to {project}_notes via collection_for_doc_type, NOT _doc. Counting their
    # sidecar chunk_count against _doc made every embedded note a false count-mismatch.
    notes_coll = collection_name(cfg, "notes")
    notes_per_file_counts: dict[str, int] = defaultdict(int)
    if notes_coll != coll and client.collection_exists(notes_coll):
        for payload in _scroll_all(client, notes_coll):
            notes_per_file_counts[payload.get("file_path", "")] += 1

    # Files with points but no source here: deleted, or kept because another checkout
    # or branch may have them (#221). No bucket that `--repair` or `--purge-orphans`
    # deletes from may list a kept one.
    text_tallies = {coll: per_file_counts, notes_coll: notes_per_file_counts}
    all_tallies = {**text_tallies, visual_coll: visual_per_file_counts}
    gone, kept = split_missing(
        repo_root, cfg, {fp for tally in all_tallies.values() for fp in tally})

    def by_collection(fp: str, tallies: dict) -> dict[str, int]:
        return {c: tally[fp] for c, tally in tallies.items() if tally.get(fp)}

    orphaned_visual_files = sorted(gone & set(visual_per_file_counts))
    orphaned_text_files = {
        fp: counts for fp in sorted(gone)
        if (counts := by_collection(fp, text_tallies)) and not has_sidecar(repo_root, fp)
    }
    missing_kept_files = {
        fp: {"points": by_collection(fp, all_tallies), "reason": kept[fp].reason,
             "unverified": kept[fp].unverified}
        for fp in sorted(kept)
    }
    # A deleted document's points hold real text too: `--repair` must not take them.
    # All-empty files stay with `--repair`, which has always purged them.
    empty_files = [fp for fp in empty_files if fp not in kept]
    partial_empty_files = {fp: n for fp, n in partial_empty_files.items()
                           if fp not in kept and fp not in orphaned_text_files}

    # Sidecar-side checks. iter_canonical_sidecars skips corrupt/non-dict
    # sidecars, those without a current_path, and misplaced/nested junk copies
    # (e.g. an accidental .carta/sidecars/.worktrees/.../.carta/sidecars/... tree)
    # whose current_path resolves to a real file they do not own (#40).
    count_mismatches: dict[str, dict] = {}
    visual_count_mismatches: dict[str, dict] = {}
    visual_text_untracked: dict[str, dict] = {}
    visual_failed_pages: dict[str, int] = {}
    stuck_stale: list[str] = []
    stale_enrichments: list[str] = []
    orphaned_enrichments: list[dict] = []

    from carta.embed.colpali_scope import _colpali_path_in_scope
    colpali_scopes = list((cfg.get("embed", {}) or {}).get("colpali_scoped_paths") or [])

    def colpali_scopes_match(rel: str) -> bool:
        return _colpali_path_in_scope(rel, colpali_scopes)

    for _sc_path, sc in iter_canonical_sidecars(repo_root, cfg):
        rel = sc["current_path"]

        status = sc.get("status")
        # Route the count comparison to the collection this sidecar's doc_type
        # actually lands in (notes -> _notes, everything else -> _doc), so notes
        # are not falsely flagged as "sidecar N vs qdrant 0" (CA-15).
        routed_counts = (
            notes_per_file_counts
            if collection_for_doc_type(cfg, sc.get("doc_type", "unknown")) == notes_coll
            else per_file_counts
        )
        # Missing entry means ZERO surviving points — a fully-lost file
        # (e.g. every chunk shadowed by a legacy ID collision) is the
        # strongest mismatch of all, not an exemption.
        qdrant_count = routed_counts.get(rel, 0)
        sidecar_count = sc.get("chunk_count")
        # Split off the visual drain's OCR points (#147): chunk_count is the
        # text pass's count, and the drain records its own per page.
        qdrant_drain = per_file_drain.get(rel, 0) if routed_counts is per_file_counts else 0
        drain_map = sc.get(VISUAL_TEXT_CHUNKS_KEY)
        if isinstance(drain_map, dict):
            sidecar_drain = sum(int(v or 0) for v in drain_map.values())
        else:
            # Written before the map existed: nothing to compare the drain's
            # points with, so leave them out rather than flag every drained PDF.
            sidecar_drain = qdrant_drain
            if qdrant_drain:
                visual_text_untracked[rel] = dict(sorted(per_file_drain_pages.get(rel, {}).items()))
        if sc.get(VISUAL_FAILED_KEY):
            visual_failed_pages[rel] = len(sc[VISUAL_FAILED_KEY])

        # Stuck-stale: status is "stale" but file hash matches disk — a bug
        # artifact, not a pending re-embed.
        is_stuck = False
        if status == "stale":
            src = repo_root / rel
            if src.exists():
                try:
                    if compute_file_hash(src) == sc.get("file_hash"):
                        is_stuck = True
                        stuck_stale.append(rel)
                except OSError:
                    pass

        # Count mismatch: sidecar chunk_count differs from Qdrant point count.
        # Checked for "embedded" sidecars AND stuck-stale ones (their counts
        # should agree with Qdrant — nothing is pending). Genuinely-stale
        # sidecars (hash differs) are expected to be out of sync and exempt.
        qdrant_text = qdrant_count - qdrant_drain
        if (
            (status == "embedded" or is_stuck)
            and sidecar_count is not None
            and rel not in kept
            and (sidecar_count != qdrant_text or sidecar_drain != qdrant_drain)
        ):
            entry = {"sidecar": sidecar_count + sidecar_drain, "qdrant": qdrant_count}
            if sidecar_drain or qdrant_drain:
                entry["text"] = {"sidecar": sidecar_count, "qdrant": qdrant_text}
                entry["visual_text"] = {"sidecar": sidecar_drain, "qdrant": qdrant_drain}
            count_mismatches[rel] = entry

        # Visual drift, reconciled per page against Qdrant (#93). Files no
        # longer on disk surface as orphaned_visual_files instead (#38).
        if (repo_root / rel).exists():
            mismatch = _visual_page_drift(
                sc, rel, visual_per_file_counts.get(rel, 0),
                visual_per_file_pages.get(rel, set()), colpali_scopes_match(rel))
            if mismatch:
                visual_count_mismatches[rel] = mismatch

        # Enrichment attribution: a sidecar with enrichment_path set is tracked
        # against its SOURCE. If the source is gone/renamed, that's an orphaned
        # enrichment — repair can't fix a missing source by re-embedding, a
        # human/Claude needs to relocate or re-author the extraction — mirroring
        # the sibling _visual orphan routing above. Only when the source still
        # exists does a hash mismatch mean genuinely stale (the extraction
        # predates a real content change to the source).
        if sc.get("enrichment_path"):
            if (repo_root / rel).exists():
                if enrichment_is_stale(sc):
                    stale_enrichments.append(rel)
            else:
                orphaned_enrichments.append({
                    "current_path": rel,
                    "enrichment_path": sc["enrichment_path"],
                })

    # affected_files: union of everything needing re-embed or purge.
    # Slug collisions are intentionally EXCLUDED — with path-based point IDs
    # same-slug files coexist safely; genuine legacy-collision damage (chunks
    # shadowed by an old slug-keyed ID) still surfaces as a count_mismatch (#40).
    # (stuck_stale also excluded — repair marks them pending without full re-embed.)
    affected: set[str] = set(empty_files) | set(partial_empty_files) | set(count_mismatches)

    # Changed-since-embed (#152): the same classifier `carta embed` acts on.
    staleness = scan_staleness(repo_root, cfg)
    changed_since_embed = sorted(e.rel for e in staleness if e.kind in REEMBED_KINDS)
    unhashed_sidecars = sorted(
        e.rel for e in staleness if e.kind in (UNHASHED_CHANGED, UNHASHED_UNCHANGED))

    return {
        "slug_collisions": slug_collisions,
        "empty_files": empty_files,
        "partial_empty_files": partial_empty_files,
        "count_mismatches": count_mismatches,
        "stuck_stale": sorted(stuck_stale),
        "affected_files": sorted(affected),
        "visual_count_mismatches": visual_count_mismatches,
        "orphaned_visual_files": orphaned_visual_files,
        "orphaned_text_files": orphaned_text_files,
        "missing_kept_files": missing_kept_files,
        "visual_text_untracked": visual_text_untracked,
        "visual_failed_pages": visual_failed_pages,
        "repeated_ocr_pages": {fp: sorted(p) for fp, p in sorted(repeated_ocr.items())},
        "stale_enrichments": sorted(stale_enrichments),
        "changed_since_embed": changed_since_embed,
        "unhashed_sidecars": unhashed_sidecars,
        "orphaned_enrichments": sorted(orphaned_enrichments, key=lambda d: d["current_path"]),
    }
