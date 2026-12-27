"""The ``carta embed --visual`` drain (pass 2 of two-pass visual embedding).

Works through every sidecar's ``visual_pending`` pages one at a time: OCR/vision
text into the text collection and ColPali page embeddings into ``_visual``, with
a per-page no-progress watchdog, checkpointing each page as it finishes.
"""

import functools
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from qdrant_client.models import Filter

from carta.config import collection_for_doc_type
from carta.embed.colpali_scope import _colpali_path_in_scope
from carta.embed.embed import (
    UNEMBEDDABLE_KEY, upsert_chunks, upsert_visual_pages, _point_id_versioned,
    UPSERT_CLIENT_TIMEOUT_S,
)
from carta.embed.file_embed import _delete_visual_orphans, _split_vision_text
from carta.embed.containment import SourceGuard
from carta.embed.induct import checked_sidecar, read_sidecar, iter_canonical_sidecars
from carta.embed.lifecycle import delete_other_points
from carta.embed.sidecar_updates import _update_sidecar
from carta.embed.sidecar_walk import iter_sidecar_files
from carta.embed.status import StatusWriter
from carta.embed.visual_queue import (
    move_to_done, requeue_failed_pages, requeue_for_redo, set_text_only, text_only_pages, VISUAL_PENDING_KEY, VISUAL_DONE_KEY,
    VISUAL_TEXT_CHUNKS_KEY, VISUAL_FAILED_KEY, VISUAL_REDO_KEY,
    VISUAL_TEXT_ONLY_KEY,
)
from carta.qdrant import make_client


def _drain_sort_key(item: tuple, triage_paths: list[str]) -> tuple:
    """Drain order: flagged (oldest request first) -> triage-path prefixes -> FIFO.

    Ties are preserved via stable sort: files within the same tier remain in
    discovery order (no path-based alphabetization).
    """
    _sc_path, sc = item
    rel = str(sc.get("current_path") or "")
    if sc.get("priority") == "high":
        return (0, str(sc.get("deep_scan_requested_at") or ""))
    if any(rel.startswith(p) for p in triage_paths):
        return (1, "")
    return (2, "")


def _discover_visual_pending(repo_root: Path) -> list[tuple]:
    """Return [(sidecar_path, sidecar_dict)] for sidecars with non-empty visual_pending."""
    out = []
    sidecars_dir = repo_root / ".carta" / "sidecars"
    if not sidecars_dir.is_dir():
        return out
    for sc_path in iter_sidecar_files(repo_root):
        sc = read_sidecar(sc_path)
        if isinstance(sc, dict) and (sc.get(VISUAL_PENDING_KEY) or []):
            out.append((sc_path, sc))
    return out


def _visual_chunk_index_pass2(page: int, i: int) -> str:
    """Return the chunk_index token used for pass-2 visual/OCR text chunks.

    Pass-2 chunks set ``chunk_index`` to this string (e.g. ``"visual:1:0"``).
    ``upsert_chunks`` then derives the Qdrant point ID via
    ``_point_id_versioned(file_path, chunk_index, generation)``
    → ``md5("{file_path}:visual:{page}:{i}:g{gen}")``.

    This namespace is structurally disjoint from pass-1 text chunks, which
    always use integer chunk_index values (e.g. ``md5("{file_path}:0:g1")``).
    An integer can never equal the string ``"visual:{page}:{i}"``, so collision
    between pass-1 and pass-2 chunks for the same file is impossible by
    construction.
    """
    return f"visual:{page}:{i}"


def _visual_embed_one_page(
    sidecar: dict,
    page: int,
    cfg: dict,
    client,
    repo_root: Path,
    router,
    embedder,
    verbose: bool = False,
    deep: bool = False,
    watch: Optional["_PageWatch"] = None,
    redo: bool = False,
) -> bool:
    """OCR text + ColPali for a single 1-indexed page. Raise on failure.

    (a) glm-ocr text for the page via SmartRouter → upsert_chunks (hybrid text index).
        Pass-2 chunks receive a pass-2-specific chunk_index token so their point
        IDs are disjoint from pass-1 text chunks for the same file. Runs
        unconditionally — the OCR/vision drain is not scoped by colpali_scoped_paths.
        A file flagged for deep scan (``deep=True``) or a page that classifies
        VECTOR_DRAWING routes through ``router.extract_page_deep`` (high-DPI
        tiled two-prompt extraction) instead of the normal ``router._route``.
    (b) ColPali for the page via ColPaliEmbedder.embed_pdf_pages(page_nums=[page])
        → upsert_visual_pages (_visual collection). Gated by colpali_scoped_paths
        (_colpali_path_in_scope) — the only step in this function that scope gates.
        Skipped when ``embedder`` is None: ColPali is off or not installed (#226).

    ``router`` and ``embedder`` are constructed ONCE by run_visual_embed and
    passed in; this function must NOT re-construct them.

    NOTE: the PDF is opened twice per page (once for OCR, once for ColPali
    rasterisation) — a known inefficiency acceptable for this slow pass.

    Raises on any failure so the caller leaves the page in visual_pending.

    ``watch`` (#183) is the drain's per-page watchdog handle: progress is
    reported through it (every deep-tier model call, the OCR step, the ColPali
    step), and once its cancel event is set the page stops before its next
    write or model step, raising ``_PageCancelled``, so an abandoned page never
    runs alongside the next one.

    ``redo`` (#229): the page is redone because its stored text repeats itself.
    That text stays unless a replacement is stored: a failed model call raises
    (the page stays pending), and a redo without any text only records that.

    Returns ``{"text_chunks": n, "failed_descriptions": [...]}`` (#147, #148):
    ``text_chunks`` is the number of OCR/vision text points this page now has in
    the text collection — or None when every model call for the page failed and
    nothing was replaced, so the page's previous points and count stand.
    ``failed_descriptions`` lists the router's failed model calls for the page.
    """
    try:
        import fitz as _fitz
    except ImportError as e:
        raise RuntimeError("PyMuPDF (fitz) is required for visual drainer") from e

    current_path = sidecar.get("current_path", "")
    file_path = repo_root / current_path
    slug = sidecar.get("slug", file_path.stem)
    chunking = cfg.get("embed", {}).get("chunking", {}) or {}
    max_tokens = chunking.get("max_tokens", 400)

    # ── (a) GLM-OCR text → hybrid text index ─────────────────────────────────
    from carta.mupdf_util import mupdf_quiet
    with mupdf_quiet():
        try:
            doc = _fitz.open(str(file_path))
        except Exception as exc:
            raise RuntimeError(f"Cannot open PDF {file_path}: {exc}") from exc
        try:
            if page < 1 or page > len(doc):
                raise RuntimeError(
                    f"Page {page} out of range (PDF has {len(doc)} pages)"
                )
            fitz_page = doc[page - 1]

            from carta.vision.classifier import PageClass

            if watch is not None:
                router.cancel_event = watch.cancel  # stops _route's model calls too
            profile = router.analyzer.analyze(fitz_page)
            _pop_router_failures(router, page)  # drop leftovers from an earlier attempt
            if deep or profile.page_class is PageClass.VECTOR_DRAWING:
                if watch is not None:
                    chunks = router.extract_page_deep(
                        fitz_page, page, cancel_event=watch.cancel, on_progress=watch.beat)
                else:
                    chunks = router.extract_page_deep(fitz_page, page)
            else:
                chunks = router._route(fitz_page, page, profile, doc)
        finally:
            doc.close()
    failed_descriptions = _pop_router_failures(router, page)
    if watch is not None:
        watch.check()  # timed out during OCR: write nothing for this page
        watch.beat()

    if redo:
        broken = [f for f in failed_descriptions if not f.get("degraded")]
        if broken:
            raise RuntimeError(f"redo incomplete ({len(broken)} model call(s) failed: "
                               f"{broken[0].get('error')}); its stored text is kept")
        if not any((c.get("text") or "").strip() for c in chunks):
            chunks = []
            failed_descriptions = failed_descriptions or [{
                "model": "", "image_index": 0, "degraded": "no_text",
                "error": "the redo found no text; the old repeated text is kept"}]

    text_coll = collection_for_doc_type(cfg, "image_description")
    text_chunks: Optional[int] = None
    if not chunks and not failed_descriptions:
        # The page genuinely yields no text now: drop any OCR points an earlier
        # drain stored for it, so the sidecar's count of 0 is true.
        _replace_page_ocr_points(client, text_coll, current_path, page, keep_ids=[])
        text_chunks = 0
    if chunks:
        image_chunks = []
        # Stamp the sidecar's current generation onto every pass-2 chunk
        # (observability metadata). Cleanup is ID-set-based: a text re-embed
        # deletes these points and re-queues the pages for re-drain.
        doc_generation = int(sidecar.get("generation") or 1)
        for chunk in chunks:
            for part_text in _split_vision_text(chunk.get("text", ""), max_tokens):
                i = len(image_chunks)
                entry = {
                    "slug": slug,
                    "file_path": current_path,
                    "doc_type": "image_description",
                    "doc_generation": doc_generation,
                    "page_num": page,
                    "image_index": chunk.get("image_index", 0),
                    # Use a pass-2-specific chunk_index token so the Qdrant point
                    # ID (derived by upsert_chunks as md5("{file_path}:{chunk_index}:g{gen}"))
                    # is disjoint from pass-1 text chunks (which use integer indices).
                    "chunk_index": _visual_chunk_index_pass2(page, i),
                    "text": part_text,
                    "model_used": chunk.get("model_used", "glm-ocr"),
                    "content_type": chunk.get("content_type", "visual"),
                    "source": VISUAL_DRAIN_SOURCE,
                }
                # Deep-tier chunks (router.extract_page_deep) carry tile/extraction —
                # pass them through so they land in the Qdrant payload for free
                # (build_point copies every non-text chunk key).
                if "tile" in chunk:
                    entry["tile"] = chunk["tile"]
                if "extraction" in chunk:
                    entry["extraction"] = chunk["extraction"]
                image_chunks.append(entry)
        # Honour the docstring contract: a short upsert (Qdrant/Ollama hiccup)
        # must raise so the page stays in visual_pending, never be silently
        # marked done with its OCR text lost. upsert_chunks legitimately drops
        # empty-text chunks, so compare against the non-empty expected count.
        expected_text = sum(1 for c in image_chunks if (c.get("text") or "").strip())
        stored_text = upsert_chunks(image_chunks, cfg, client=client)
        if stored_text < expected_text:
            raise RuntimeError(
                f"OCR upsert incomplete for page {page} of {current_path}: "
                f"stored {stored_text}/{expected_text} chunk(s) — leaving page pending"
            )
        # Point IDs are idempotent per (file, page, i, generation), so a re-drain
        # overwrites in place — but a re-drain that yields fewer chunks, or runs
        # under a newer generation, would leave the old extras behind. Sweep this
        # page's other drain points so the page holds exactly what was just
        # written and the sidecar count below stays true (#147).
        keep_ids = [
            _point_id_versioned(c["file_path"], c["chunk_index"], c["doc_generation"])
            for c in image_chunks
            if (c.get("text") or "").strip() and not c.get(UNEMBEDDABLE_KEY)
        ]
        _replace_page_ocr_points(client, text_coll, current_path, page, keep_ids=keep_ids)
        text_chunks = len(keep_ids)
        if watch is not None:
            watch.beat()
        if verbose:
            print(
                f"    visual: page {page} OCR → {len(image_chunks)} chunk(s)",
                flush=True,
            )

    # ── (b) ColPali → _visual collection ─────────────────────────────────────
    if embedder is not None and _in_colpali_scope(cfg, current_path):
        _colpali_one_page(sidecar, page, cfg, client, repo_root, embedder, verbose, watch)

    return {"text_chunks": text_chunks, "failed_descriptions": failed_descriptions}


def _in_colpali_scope(cfg: dict, rel_path: str) -> bool:
    scopes = (cfg.get("embed", {}) or {}).get("colpali_scoped_paths", []) or []
    return _colpali_path_in_scope(rel_path, scopes)


def _colpali_one_page(sidecar: dict, page: int, cfg: dict, client, repo_root: Path,
                      embedder, verbose: bool = False,
                      watch: Optional["_PageWatch"] = None) -> None:
    """ColPali-embed one page into ``_visual``. Raises on a short upsert.

    Also run on its own for pages drained earlier without ColPali (#226).
    """
    embed_cfg = cfg.get("embed", {}) or {}
    model_name = embed_cfg.get("colpali_model", "vidore/colqwen2-v1.0-hf")
    current_path = sidecar.get("current_path", "")
    file_path = repo_root / current_path
    if watch is not None:
        watch.check()
    page_results = embedder.embed_pdf_pages(file_path, page_nums=[page])
    if watch is not None:
        watch.check()  # timed out during the ColPali pass: do not upsert
        watch.beat()
    if not page_results:
        return
    result = page_results[0]
    png_path = embedder.save_page_cache(file_path, page, result["png_bytes"])
    try:
        png_rel = str(png_path.relative_to(repo_root))
    except ValueError:
        png_rel = str(png_path)
    visual_pages = [{
        "slug": sidecar.get("slug", file_path.stem),
        "file_path": current_path,
        "page_num": page,
        "vectors": result["vectors"],
        "png_path": png_rel,
        "doc_type": "visual_page",
        "extraction_model": model_name,
        "source": "visual_drainer",
    }]
    # ColPali vectors are the expensive, irreplaceable artifact of this pass;
    # a short upsert must raise so the page is retried, not marked done empty.
    stored_visual = upsert_visual_pages(visual_pages, cfg, client=client)
    if stored_visual < len(visual_pages):
        raise RuntimeError(
            f"ColPali upsert incomplete for page {page} of {current_path}: "
            f"stored {stored_visual}/{len(visual_pages)} page(s) — leaving page pending"
        )
    if verbose:
        print(f"    visual: page {page} ColPali → upserted", flush=True)


VISUAL_DRAIN_SOURCE = "visual_drainer"  # payload `source` of every drain point


def _pop_router_failures(router, page: int) -> list[dict]:
    """The router's failed model calls for ``page`` (empty for a router without them)."""
    pop = getattr(router, "pop_failures", None)
    if pop is None:
        return []
    try:
        out = pop(page)
    except Exception:
        return []
    return list(out) if isinstance(out, list) else []


def _replace_page_ocr_points(client, coll: str, rel_path: str, page: int,
                             keep_ids: list[str]) -> None:
    """Delete the drain's text points for one page except ``keep_ids`` (#147)."""
    from qdrant_client.models import FieldCondition, MatchValue
    delete_other_points(
        client, coll, rel_path=rel_path, keep_ids=keep_ids,
        extra_must=[
            FieldCondition(key="page_num", match=MatchValue(value=int(page))),
            FieldCondition(key="source", match=MatchValue(value=VISUAL_DRAIN_SOURCE)),
        ],
    )


def visual_text_counts_from_qdrant(client, cfg: dict, rel_path: str) -> dict[int, int]:
    """Count the drain's OCR/vision text points per page for one file (#147).

    Used to give a sidecar written before ``visual_text_chunks`` existed its
    per-page counts from what Qdrant actually holds, without re-running OCR.
    Raises on a Qdrant error so the caller can leave the sidecar untouched.
    """
    from qdrant_client.models import FieldCondition, MatchValue
    coll = collection_for_doc_type(cfg, "image_description")
    if not client.collection_exists(coll):
        return {}
    flt = Filter(must=[
        FieldCondition(key="file_path", match=MatchValue(value=rel_path)),
        FieldCondition(key="source", match=MatchValue(value=VISUAL_DRAIN_SOURCE)),
    ])
    counts: dict[int, int] = {}
    offset = None
    while True:
        points, offset = client.scroll(
            coll, scroll_filter=flt, limit=1000, offset=offset,
            with_payload=["page_num"], with_vectors=False,
        )
        for p in points:
            page = (p.payload or {}).get("page_num")
            if isinstance(page, int):
                counts[page] = counts.get(page, 0) + 1
        if offset is None:
            return counts


# Extra seconds, beyond one vision call's read timeout, that a timed-out page's
# worker gets to notice its cancel event and stop before the drain moves on.
_CANCEL_GRACE_EXTRA_S = 60


class _PageTimeout(Exception):
    """A visual-drain page made no progress for ``embed.visual_timeout_s`` (#183)."""


class _PageCancelled(Exception):
    """Raised inside an abandoned page's worker once its cancel event is set."""


class _DrainStopped(Exception):
    """A timed-out page's worker did not stop within the grace period."""


class _PageWatch:
    """Cancel signal and progress clock shared by a page's worker and its watchdog.

    The worker calls :meth:`beat` after each finished step (every deep-tier
    model call, the OCR step, the ColPali step) and :meth:`check` before each
    write; the watchdog times the page by the time since the last beat, so a
    long deep page that keeps finishing tiles is never cut off (#183).
    """

    def __init__(self) -> None:
        self.cancel = threading.Event()
        self._last = time.monotonic()

    def beat(self) -> None:
        self._last = time.monotonic()

    def idle_s(self) -> float:
        return time.monotonic() - self._last

    def check(self) -> None:
        if self.cancel.is_set():
            raise _PageCancelled("page timed out; abandoned")


def _run_page_with_timeout(fn, timeout_s, watch: Optional[_PageWatch] = None,
                           grace_s: float = 0):
    """Run ``fn()`` on a daemon thread; fail it after ``timeout_s`` of no progress.

    Progress is ``watch.beat()`` (the clock starts when the page starts).
    Returns ``fn``'s result or re-raises its exception. When the page has been
    idle for ``timeout_s``, the watchdog sets ``watch.cancel`` and waits up to
    ``grace_s`` for the worker to stop — the worker checks the event between
    model calls and before every write, and a streamed model call stops at its
    next line — then raises :class:`_PageTimeout`. If the worker is still
    running after the grace, it raises :class:`_DrainStopped` instead, so the
    caller never starts another page beside it (concurrent Ollama streams,
    PyMuPDF from two threads, two ColPali passes). A ``timeout_s`` of
    0/None/negative means unbounded.
    """
    if not timeout_s or timeout_s <= 0:
        return fn()
    watch = watch or _PageWatch()
    watch.beat()
    holder: dict = {}

    def _worker():
        try:
            holder["value"] = fn()
        except BaseException as exc:  # re-raised on the caller's thread
            holder["error"] = exc

    worker = threading.Thread(target=_worker, daemon=True, name="carta-visual-page")
    worker.start()
    while True:
        remaining = timeout_s - watch.idle_s()
        if remaining <= 0:
            break
        worker.join(timeout=remaining)
        if not worker.is_alive():
            break
    if worker.is_alive():
        watch.cancel.set()
        worker.join(timeout=grace_s)
        if worker.is_alive():
            raise _DrainStopped(f"no progress for {timeout_s}s and did not stop "
                                f"within {grace_s}s of being cancelled")
        raise _PageTimeout(f"no progress for {timeout_s}s")
    if "error" in holder:
        raise holder["error"]
    return holder.get("value")


def _skip_missing_sources(repo_root: Path, queued: list[tuple], summary: dict,
                          cfg: Optional[dict] = None) -> list[tuple]:
    """Drop queued sidecars whose source file is gone, reporting each once (#173).

    A sidecar can outlive its source (deleted, or not checked out on this
    branch). Its pages cannot be drained, so they are neither attempted nor
    counted as failures; they stay pending in the sidecar until the source
    returns or ``carta doctor --fix`` quarantines the orphan sidecar. A sidecar
    naming a file outside the repository is dropped too (``SourceGuard`` warns).
    """
    kept = []
    guard = SourceGuard(repo_root, cfg)
    for sc_path, sc in queued:
        rel = sc.get("current_path") or ""
        if rel:
            checked = checked_sidecar(guard, sc)
            if checked is None:
                continue
            sc.update(checked[1])  # in place: the drain records progress on it
            rel = sc["current_path"]
        if rel and (Path(repo_root) / rel).is_file():
            kept.append((sc_path, sc))
            continue
        n = len(sc.get(VISUAL_PENDING_KEY) or [])
        summary["files_missing"].append(rel or str(sc_path))
        print(
            f"  visual: skipping {rel or sc_path} — source file not found "
            f"({n} pending page(s) left queued; `carta doctor` lists orphan "
            f"sidecars)",
            flush=True,
        )
    return kept


def _colpali_mode(cfg: dict) -> str:
    """``"on"``, ``"off"`` or ``"unavailable"``, from the tri-state setting (#226).

    ``embed.colpali_enabled``: False = off; None (auto) = on when the extra is
    installed; True = the same, with a warning when it is not.
    """
    enabled = (cfg.get("embed", {}) or {}).get("colpali_enabled", None)
    if enabled is False:
        print("carta embed --visual: ColPali is off (embed.colpali_enabled: false) — "
              "OCR and descriptions only.", flush=True)
        return "off"
    from carta.embed.colpali import is_colpali_available
    if is_colpali_available():
        return "on"
    print(
        ("Warning: embed.colpali_enabled is true, but the" if enabled is True
         else "carta embed --visual: the")
        + " [visual] extra (torch+transformers) is not installed — OCR and descriptions "
        "only. To add page vectors: pip install 'carta-cc[visual]' (may require a Python "
        "3.12 venv), then run this again.",
        flush=True,
    )
    return "unavailable"


def _make_colpali_embedder(cfg: dict, repo_root: Path):
    """The drain's one ColPaliEmbedder (its model loads on first use)."""
    from carta.embed.colpali import ColPaliEmbedder
    # Pin torch to one thread: ColPali matmuls otherwise crash Apple's multithreaded
    # Accelerate BLAS on macOS (belt-and-suspenders with the env-var pin in carta._compat).
    try:
        import torch
        torch.set_num_threads(1)
    except Exception:
        pass
    embed_cfg = cfg.get("embed", {}) or {}
    cache_dir = Path(embed_cfg.get("colpali_sidecar_path", ".carta/visual_cache/"))
    if not cache_dir.is_absolute():
        cache_dir = repo_root / cache_dir
    return ColPaliEmbedder(
        model_name=embed_cfg.get("colpali_model", "vidore/colqwen2-v1.0-hf"),
        device=embed_cfg.get("colpali_device", "cpu"),
        batch_size=embed_cfg.get("colpali_batch_size", 1),
        cache_dir=str(cache_dir),
    )


def _has_visual_collection(client, cfg: dict) -> bool:
    """False when no page vector was ever stored, so there is nothing to sweep (#226)."""
    try:
        return bool(client.collection_exists(f"{cfg.get('project_name')}_visual"))
    except Exception:
        return False


def _discover_missing_vectors(repo_root: Path, cfg: dict) -> list[tuple]:
    """[(sidecar_path, sidecar, [page])] for done pages still without a vector (#226)."""
    out = []
    for sc_path, sc in iter_canonical_sidecars(repo_root, cfg):
        rel = sc.get("current_path") or ""
        pages = text_only_pages(sc)
        if pages and (repo_root / rel).is_file() and _in_colpali_scope(cfg, rel):
            out.append((sc_path, sc, pages))
    return out


def run_visual_embed(
    repo_root: Path,
    cfg: dict,
    verbose: bool = False,
    progress=None,
    retry_failed: bool = False,
    redo_repeated: bool = False,
) -> dict:
    """Drain the visual_pending queue: OCR text + ColPali per page, one at a time.

    Discovers every sidecar with a non-empty ``visual_pending`` list, then for
    each pending page runs (a) glm-ocr text extraction → hybrid text index and
    (b) ColPali page-image embedding → ``_visual`` collection.  Each page is
    checkpointed immediately after success (``visual_pending → visual_done``);
    a page that errors, or makes no progress for ``embed.visual_timeout_s``
    (#183), is cancelled and left pending for the next run. Sidecars whose source file is missing are skipped
    and listed in ``files_missing`` (#173), not counted as failures.

    Args:
        repo_root: Repo root (``Path``).
        cfg: Carta config dict.
        verbose: Print per-page progress when True.
        progress: Optional Progress UI object (unused; reserved for future TUI).
        retry_failed: Re-queue every page whose sidecar records failed image
            descriptions (``visual_failed``, #148) before draining.
        redo_repeated: Re-queue every page whose stored OCR text is a runaway
            repetition (#229) before draining. Nothing is deleted for matching:
            a page's old text goes only once its replacement is stored.

    Each drained page also writes its OCR text-chunk count to the sidecar's
    ``visual_text_chunks`` map (#147) and its failed model calls, if any, to
    ``visual_failed`` (#148).

    Returns:
        Summary dict: ``{"pages_embedded": int, "pages_failed": int, "files": int,
        "descriptions_failed": int, "pages_with_failed_descriptions": int,
        "pages_requeued": int, "pages_degraded": int (text kept from a call that
        did not finish, #229), "files_missing": [rel], "pages_timed_out":
        ["rel:page"]}``, plus ``"stopped_early": reason`` when a timed-out
        page did not stop in time and the drain ended early. ``descriptions_failed`` counts failed model
        calls on pages that were otherwise stored (so still marked done).
        ``colpali`` says whether page vectors were made: ``"on"``, ``"off"``
        (``embed.colpali_enabled: false``) or ``"unavailable"`` (the ``visual``
        extra is not installed). Without ColPali the drain still does OCR and
        descriptions, never loads the model, and lists the pages in
        ``visual_text_only``; the next drain with ColPali on adds their vectors
        (``"vectors_added"``) without redoing the OCR (#226).
    """
    summary: dict = {"pages_embedded": 0, "pages_failed": 0, "files": 0,
                     "descriptions_failed": 0, "pages_with_failed_descriptions": 0,
                     "pages_requeued": 0, "files_missing": [], "pages_timed_out": [], "vectors_added": 0,
                     "pages_degraded": 0}

    colpali = summary["colpali"] = _colpali_mode(cfg)

    client = make_client(url=cfg["qdrant_url"], timeout=UPSERT_CLIENT_TIMEOUT_S)
    if retry_failed:
        summary["pages_requeued"] = _requeue_failed_descriptions(repo_root, cfg, verbose=verbose)
    if redo_repeated:
        summary["pages_requeued"] += _requeue_repeated_ocr(client, cfg, repo_root)
    queued = _skip_missing_sources(repo_root, _discover_visual_pending(repo_root), summary, cfg)
    # colpali_scoped_paths is NOT applied here: the drain OCRs every queued file
    # regardless of scope — only the ColPali embed step inside
    # _visual_embed_one_page honors colpali_scoped_paths (via _colpali_path_in_scope).

    # Sort: flagged files (high priority, oldest first), then triage paths, then FIFO
    triage_paths = (cfg.get("embed", {}) or {}).get("visual_triage_paths", []) or []
    queued.sort(key=lambda it: _drain_sort_key(it, triage_paths))

    summary["files"] = len(queued)
    # Listed before the queue is drained: pages finished by this run need no backfill.
    backfill = _discover_missing_vectors(repo_root, cfg) if colpali == "on" else []
    total_pages = (sum(len(sc.get(VISUAL_PENDING_KEY, []) or []) for _, sc in queued)
                   + sum(len(pages) for _, _, pages in backfill))

    # Status-line widget: track the --visual drain too (not just `carta embed`).
    status = StatusWriter(repo_root, enabled=cfg.get("embed", {}).get("status_file", True))
    status.start(total_pages)

    # Construct router and embedder ONCE for the entire drain — not per page.
    from carta.vision.router import SmartRouter
    embed_cfg = cfg.get("embed", {}) or {}
    router = SmartRouter(cfg)
    embedder = _make_colpali_embedder(cfg, repo_root) if colpali == "on" else None

    from carta.config import DEFAULTS
    page_timeout_s = embed_cfg.get("visual_timeout_s", DEFAULTS["embed"]["visual_timeout_s"])
    # How long a timed-out page's worker gets to stop: its blocking step is at
    # most one vision read (vision_call_timeout_s), a ColPali pass or an upsert.
    cancel_grace_s = float(embed_cfg.get(
        "vision_call_timeout_s", DEFAULTS["embed"].get("vision_call_timeout_s", 300))
    ) + _CANCEL_GRACE_EXTRA_S

    def timed_out(exc: Exception, rel_path: str, page: int, left: str) -> None:
        """Report a page that hung; re-raise when its worker is still running."""
        summary["pages_failed"] += 1
        summary["pages_timed_out"].append(f"{rel_path}:{page}")
        status.file_done(errors=1)
        print(
            f"  visual: page {page} of {rel_path} timed out: no progress for "
            f"{page_timeout_s}s (embed.visual_timeout_s) — {left}",
            flush=True,
        )
        if isinstance(exc, _DrainStopped):
            summary["stopped_early"] = (
                f"page {page} of {rel_path} did not stop within "
                f"{cancel_grace_s:g}s of timing out")
            print(
                f"  visual: that page is still running after "
                f"{cancel_grace_s:g}s; stopping the drain so two pages never "
                f"run at once (the remaining pages stay pending)",
                flush=True,
            )
            raise exc

    idx = 0
    try:
        for sc_path, sc in queued:
            rel_path = sc.get("current_path") or ""
            file_failed = False
            deep = sc.get("deep_scan") == "requested"
            text_counts = _drain_text_counts(sc, client, cfg, rel_path)
            for page in list(sc.get(VISUAL_PENDING_KEY, []) or []):
                idx += 1
                status.file_start(idx, f"page {page} of {rel_path}")
                watch = _PageWatch()
                redo = page in (sc.get(VISUAL_REDO_KEY) or [])
                # A redo replaces text only: the page image has not changed, so its
                # ColPali vector stands unless it never had one.
                has_vector = redo and page not in (sc.get(VISUAL_TEXT_ONLY_KEY) or [])
                page_kwargs = {"deep": deep, "watch": watch}
                if redo:
                    page_kwargs.update(redo=True, deep=deep or sc.get("deep_scan") == "done")
                try:
                    result = _run_page_with_timeout(
                        functools.partial(
                            _visual_embed_one_page,
                            sc, page, cfg, client, repo_root, router,
                            None if has_vector else embedder, verbose, **page_kwargs),
                        page_timeout_s, watch=watch, grace_s=cancel_grace_s,
                    )
                    move_to_done(sc, page)
                    updates = {
                        VISUAL_PENDING_KEY: sc[VISUAL_PENDING_KEY],
                        VISUAL_DONE_KEY: sc[VISUAL_DONE_KEY],
                    }
                    info = result if isinstance(result, dict) else {}
                    n_text = info.get("text_chunks")
                    if text_counts is not None and isinstance(n_text, int):
                        if n_text:
                            text_counts[page] = n_text
                        else:
                            text_counts.pop(page, None)
                        sc[VISUAL_TEXT_CHUNKS_KEY] = dict(sorted(text_counts.items()))
                        updates[VISUAL_TEXT_CHUNKS_KEY] = sc[VISUAL_TEXT_CHUNKS_KEY]
                    failed_calls = list(info.get("failed_descriptions") or [])
                    prior_failed = dict(sc.get(VISUAL_FAILED_KEY) or {})
                    if failed_calls:
                        prior_failed[page] = failed_calls
                        n_failed = sum(1 for f in failed_calls if not f.get("degraded"))
                        summary["descriptions_failed"] += n_failed
                        summary["pages_with_failed_descriptions"] += bool(n_failed)
                        summary["pages_degraded"] += n_failed < len(failed_calls)
                    else:
                        prior_failed.pop(page, None)
                    if failed_calls or VISUAL_FAILED_KEY in sc:
                        sc[VISUAL_FAILED_KEY] = dict(sorted(prior_failed.items()))
                        updates[VISUAL_FAILED_KEY] = sc[VISUAL_FAILED_KEY]
                    if redo:
                        sc[VISUAL_REDO_KEY] = [p for p in sc[VISUAL_REDO_KEY] if p != page]
                        updates[VISUAL_REDO_KEY] = sc[VISUAL_REDO_KEY]
                    if not has_vector and set_text_only(sc, page, embedder is None):
                        updates[VISUAL_TEXT_ONLY_KEY] = sc[VISUAL_TEXT_ONLY_KEY]
                    _update_sidecar(sc_path, updates)
                    summary["pages_embedded"] += 1
                    status.file_done(embedded=1)
                except (_PageTimeout, _DrainStopped) as e:
                    file_failed = True
                    timed_out(e, rel_path, page, "left pending")
                except Exception as e:
                    file_failed = True
                    summary["pages_failed"] += 1
                    status.file_done(errors=1)
                    print(
                        f"  visual: page {page} of {sc.get('current_path')} failed: {e} "
                        f"(left pending)",
                        flush=True,
                    )
            # Sweep the file's stale visual points only after a clean drain — never
            # delete a page that's going to be retried (mirrors the text lane's
            # "clean up only after complete success" guard after upsert_chunks).
            if rel_path and not file_failed and sc.get(VISUAL_DONE_KEY):
                if embedder is not None or _has_visual_collection(client, cfg):
                    _delete_visual_orphans(client, cfg, rel_path, list(sc[VISUAL_DONE_KEY]))
                if sc.get("deep_scan") == "requested":
                    _update_sidecar(sc_path, {"deep_scan": "done"})
        # Pages drained while ColPali was off or missing: add only their vectors (#226).
        for sc_path, sc, pages in backfill:
            rel_path = sc["current_path"]
            for page in pages:
                idx += 1
                status.file_start(idx, f"page {page} of {rel_path}")
                watch = _PageWatch()
                try:
                    _run_page_with_timeout(
                        functools.partial(_colpali_one_page, sc, page, cfg, client,
                                          repo_root, embedder, verbose, watch),
                        page_timeout_s, watch=watch, grace_s=cancel_grace_s,
                    )
                    set_text_only(sc, page, False)
                    _update_sidecar(sc_path, {VISUAL_TEXT_ONLY_KEY: sc[VISUAL_TEXT_ONLY_KEY]})
                    summary["vectors_added"] += 1
                    status.file_done(embedded=1)
                except (_PageTimeout, _DrainStopped) as e:
                    timed_out(e, rel_path, page, "its page vector is still missing")
                except Exception as e:
                    summary["pages_failed"] += 1
                    status.file_done(errors=1)
                    print(f"  visual: page vector for page {page} of {rel_path} failed: {e} "
                          f"(retried by the next --visual)", flush=True)
    except _DrainStopped:
        status.finish("failed")
        return summary
    except BaseException:
        status.finish("failed")
        raise

    status.finish("done")
    return summary


def _drain_text_counts(sc: dict, client, cfg: dict, rel_path: str) -> Optional[dict]:
    """The per-page OCR text counts the drain keeps up to date for one file (#147).

    A sidecar written before ``visual_text_chunks`` existed has none: its counts
    are read from Qdrant first, so the map covers every page drained earlier and
    not just the pages drained now. None when that read fails — the drain then
    leaves the key unwritten rather than record a map that undercounts.
    """
    existing = sc.get(VISUAL_TEXT_CHUNKS_KEY)
    if isinstance(existing, dict):
        return {int(k): int(v) for k, v in existing.items()}
    if not rel_path:
        return None
    try:
        counts = visual_text_counts_from_qdrant(client, cfg, rel_path)
    except Exception as exc:
        print(
            f"Warning: could not read existing OCR point counts for {rel_path}: {exc} "
            f"— its visual_text_chunks stay unrecorded (`carta embed --repair` records them)",
            file=sys.stderr, flush=True,
        )
        return None
    return counts if isinstance(counts, dict) else None


def _requeue_repeated_ocr(client, cfg: dict, repo_root: Path) -> int:
    """Re-queue the done pages whose stored OCR text repeats itself (#229)."""
    from carta.embed.integrity import find_repeated_ocr_pages
    found = find_repeated_ocr_pages(client, cfg)
    total = files = 0
    for sc_path, sc in iter_canonical_sidecars(repo_root, cfg):
        rel = sc.get("current_path") or ""
        if rel not in found or not (repo_root / rel).is_file():
            continue
        moved = requeue_for_redo(sc, found[rel])
        if moved:
            _update_sidecar(sc_path, {k: sc[k] for k in (
                VISUAL_PENDING_KEY, VISUAL_DONE_KEY, VISUAL_REDO_KEY)})
            total += len(moved)
            files += 1
    print(f"  visual: re-queued {total} page(s) in {files} file(s) whose stored OCR text "
          f"repeats itself; each keeps its old text until the new text is stored", flush=True)
    return total


def _requeue_failed_descriptions(repo_root: Path, cfg: Optional[dict] = None,
                                 verbose: bool = False) -> int:
    """Move pages with recorded failed descriptions back to visual_pending (#148)."""
    total = 0
    for sc_path, sc in iter_canonical_sidecars(repo_root, cfg):
        if not sc.get(VISUAL_FAILED_KEY):
            continue
        pages = requeue_failed_pages(sc)
        if not pages:
            continue
        _update_sidecar(sc_path, {
            VISUAL_PENDING_KEY: sc[VISUAL_PENDING_KEY],
            VISUAL_DONE_KEY: sc[VISUAL_DONE_KEY],
        })
        total += len(pages)
        if verbose:
            print(
                f"  re-queued {len(pages)} page(s) with failed descriptions: "
                f"{sc.get('current_path')}",
                flush=True,
            )
    return total
