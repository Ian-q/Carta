"""Helpers for the deferred visual-embedding queue stored in sidecar state.

A sidecar gains two lists of 1-indexed page numbers:
  visual_pending: pages awaiting glm-ocr text + ColPali visual embedding
  visual_done:    pages already visual-embedded
Per-page transitions make the visual pass resumable/interrupt-safe.
"""
from __future__ import annotations

VISUAL_PENDING_KEY = "visual_pending"
VISUAL_DONE_KEY = "visual_done"
# {page: n} — OCR/vision text chunks the drain stored in _doc for that page (#147).
# Kept apart from chunk_count (the text pass's count) so a re-drained page
# replaces its entry instead of adding to it. A sidecar without this key predates
# the field: the integrity scan does not count its drain points against it.
VISUAL_TEXT_CHUNKS_KEY = "visual_text_chunks"
# {page: [{"model", "image_index", "error"}]} — image descriptions / OCR calls that
# failed while the page was drained (#148). The page is still marked done (its
# other output was stored); `carta embed --visual --retry-failed` re-queues it.
# An entry with "degraded": <reason> is a call whose text was stored although it
# never finished properly (#229, carta/vision/stream_guard.py).
VISUAL_FAILED_KEY = "visual_failed"

# [page] — done pages that got OCR text but no ColPali page vector, because ColPali
# was off or not installed (#226). A later drain with ColPali on adds the vectors
# without redoing the OCR. Only entries also in visual_done count.
VISUAL_TEXT_ONLY_KEY = "visual_text_only"

# [page] — pages re-queued because their stored OCR text repeats itself (#229).
# Until the replacement is stored, their old text stays. Cleared by anything that
# re-queues the page for another reason (re-embed, `carta flag`, `--repair`).
VISUAL_REDO_KEY = "visual_redo"


def text_only_pages(sidecar: dict) -> list[int]:
    """Done pages still missing the ColPali vector an earlier drain skipped (#226)."""
    done = set(sidecar.get(VISUAL_DONE_KEY, []) or [])
    return sorted(p for p in sidecar.get(VISUAL_TEXT_ONLY_KEY, []) or [] if p in done)


def set_text_only(sidecar: dict, page: int, text_only: bool) -> bool:
    """Add or remove ``page`` in visual_text_only. Returns True when it changed."""
    cur = set(sidecar.get(VISUAL_TEXT_ONLY_KEY, []) or [])
    new = cur | {page} if text_only else cur - {page}
    if new == cur:
        return False
    sidecar[VISUAL_TEXT_ONLY_KEY] = sorted(new)
    return True


def add_pending_pages(sidecar: dict, pages: list[int]) -> None:
    """Add page numbers to visual_pending (deduped, sorted), excluding already-done."""
    done = set(sidecar.get(VISUAL_DONE_KEY, []) or [])
    cur = set(sidecar.get(VISUAL_PENDING_KEY, []) or [])
    cur.update(p for p in pages if p not in done)
    sidecar[VISUAL_PENDING_KEY] = sorted(cur)


def move_to_done(sidecar: dict, page: int) -> None:
    """Move one page from visual_pending to visual_done (idempotent)."""
    sidecar[VISUAL_PENDING_KEY] = [
        p for p in sidecar.get(VISUAL_PENDING_KEY, []) or [] if p != page
    ]
    done = sidecar.get(VISUAL_DONE_KEY, []) or []
    if page not in done:
        done = sorted(done + [page])
    sidecar[VISUAL_DONE_KEY] = done


def requeue_failed_pages(sidecar: dict) -> list[int]:
    """Move every page recorded in visual_failed back to visual_pending.

    The page leaves visual_done (add_pending_pages would otherwise skip it); its
    visual_failed entry stays until a drain of the page succeeds without failures.
    Returns the re-queued pages.
    """
    failed = sorted(int(p) for p in (sidecar.get(VISUAL_FAILED_KEY) or {}))
    if not failed:
        return []
    sidecar[VISUAL_DONE_KEY] = [
        p for p in sidecar.get(VISUAL_DONE_KEY, []) or [] if p not in failed
    ]
    add_pending_pages(sidecar, failed)
    return failed


def requeue_for_redo(sidecar: dict, pages: list[int]) -> list[int]:
    """Re-queue done ``pages`` and mark them visual_redo (#229). Returns those moved.

    A page that is not done is left alone: it is already queued, or not tracked.
    """
    done = set(sidecar.get(VISUAL_DONE_KEY, []) or [])
    moved = sorted(set(pages) & done)
    if moved:
        sidecar[VISUAL_DONE_KEY] = sorted(done - set(moved))
        add_pending_pages(sidecar, moved)
        sidecar[VISUAL_REDO_KEY] = sorted(set(sidecar.get(VISUAL_REDO_KEY) or []) | set(moved))
    return moved


def queue_summary(sidecars: list[dict]) -> dict:
    """Count files with >=1 pending page and total pending pages."""
    files = 0
    pages = 0
    for sc in sidecars:
        p = sc.get(VISUAL_PENDING_KEY, []) or []
        if p:
            files += 1
            pages += len(p)
    return {"files": files, "pages": pages}


def format_summary_line(summary: dict) -> str:
    """Human nudge printed at the end of pass-1; empty string when nothing queued."""
    if not summary.get("pages"):
        return ""
    return (
        f"Visual queue: {summary['pages']} page(s) across {summary['files']} file(s) "
        f"await visual embedding. Run `carta embed --visual` to process them."
    )
