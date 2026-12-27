"""Embed one file: extract, chunk, embed, upsert, sweep and report.

``_embed_one_file`` runs the per-file stages (text extraction, chunking with
contextual headers, the text upsert, two-pass visual queueing or inline vision,
the post-upsert sweep and honest status accounting) and returns the sidecar
updates for the caller to write.
"""

import os
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from carta.config import collection_for_doc_type
from carta.embed.cancel import check_cancel
from carta.embed.colpali_scope import _colpali_path_in_scope
from carta.embed.containment import inside_carta_dir
from carta.embed.embed import (
    UNEMBEDDABLE_KEY, upsert_chunks, upsert_visual_pages, _point_id_versioned,
    _visual_point_id,
)
from carta.embed.induct import read_sidecar, sidecar_path, SPREADSHEET_SUFFIXES
from carta.embed.lifecycle import delete_other_points
from carta.embed.parse import (
    extract_pdf_text, extract_pdf_text_and_classify, extract_markdown_text, chunk_text,
    _estimate_tokens, resolve_doc_title, apply_contextual_headers,
)
from carta.embed.sidecar_io import SidecarUnreadable
from carta.embed.tabular import (
    extract_spreadsheet_text, write_companion, companion_rel_path, OpenpyxlMissing,
)
from carta.embed.visual_queue import add_pending_pages, VISUAL_FAILED_KEY, VISUAL_PENDING_KEY, VISUAL_TEXT_CHUNKS_KEY
from carta.vision.classifier import PageClass, PageAnalyzer


_IMAGE_HEAVY = {PageClass.TEXT_WITH_IMAGES, PageClass.FLATTENED, PageClass.VECTOR_DRAWING}


def _mark_or_collect_visual_pages(page_classes: list, cfg: dict, rel_path: str = "") -> dict:
    """Return sidecar updates queuing 1-indexed image-heavy pages when two_pass_visual is on.

    Deliberately independent of colpali_scoped_paths: ColPali scoping gates the
    ColPali embedder only (see _visual_embed_one_page) — the OCR/vision drain
    covers every file. The old scope gate here silently left out-of-scope PDFs
    with zero visual coverage (2026-07 dark-corpus incident).

    Args:
        page_classes: List of PageClass values, one per page (0-indexed position = page-1).
        cfg: Carta config dict. Reads embed.two_pass_visual.
        rel_path: Repo-relative path of the source file. Accepted for call-site
            compatibility but not used to gate queueing (see above).

    Returns:
        Dict with VISUAL_PENDING_KEY → sorted list of 1-indexed page numbers, or {} when
        two_pass_visual is off or no image-heavy pages exist.
    """
    if not cfg.get("embed", {}).get("two_pass_visual", True):
        return {}
    pending = [i + 1 for i, pc in enumerate(page_classes) if pc in _IMAGE_HEAVY]
    updates: dict = {}
    if pending:
        add_pending_pages(updates, pending)  # writes updates[VISUAL_PENDING_KEY]
    return updates


def _vision_checkpoint_path(repo_root: Path, slug: str) -> Optional[Path]:
    """Path used to persist mid-PDF vision-extraction progress for resume.

    Cleared on full file completion; left in place when a run is interrupted
    (timeout, error, ^C) so the next ``carta embed`` can pick up where it
    stopped instead of redoing every already-OCR'd page. None (no resume) when the
    file would not be inside ``.carta/checkpoints``: it gets overwritten and deleted.
    """
    path = repo_root / ".carta" / "checkpoints" / f"{slug}.json"
    return path if inside_carta_dir(repo_root, "checkpoints", path) else None


def _split_vision_text(text: str, max_tokens: int) -> list[str]:
    """Split oversized vision chunk text into word-window parts.

    GLM-OCR can produce very large extractions from dense table pages. Rather
    than truncating (losing data) or sending the full blob to Ollama (triggering
    retry loops), split into multiple chunks of <= max_tokens each.

    Args:
        text: The extracted vision text.
        max_tokens: Target max tokens per chunk (uses same estimate as chunk_text).

    Returns:
        List of text parts; length 1 if text fits in one chunk.
    """
    if _estimate_tokens(text) <= max_tokens:
        return [text]
    word_limit = max(1, int(max_tokens / 1.3))
    words = text.split()
    return [" ".join(words[i:i + word_limit]) for i in range(0, len(words), word_limit)]


@dataclass
class _VisualOutcome:
    """What the PDF visual stage of ``_embed_one_file`` produced for one file."""

    image_count: int = 0
    image_chunk_count: int = 0
    # Image chunks attempted; must equal image_chunk_count for the cleanup gate.
    expected_images: int = 0
    # Non-empty image chunks actually upserted (for point-ID derivation).
    kept_image_chunks: list = field(default_factory=list)
    vision_metadata: Optional[dict] = None
    visual_pages_count: int = 0  # pages embedded via ColPali
    # Two-pass visual pass-1 sidecar updates (visual_pending pages) for PDFs.
    visual_queue_updates: dict = field(default_factory=dict)
    # {page: [record]} of inline OCR/description calls that failed or never finished (#229).
    failed_pages: dict = field(default_factory=dict)


def _embed_one_file(
    file_path: Path,
    file_info: dict,
    cfg: dict,
    client,
    repo_root: Path,
    max_tokens: int,
    overlap_fraction: float,
    verbose: bool = False,
    progress=None,
    cancel_event: Optional[threading.Event] = None,
) -> tuple[int, dict]:
    """Extract, chunk, embed, and upsert a single file.

    Args:
        file_path: absolute path to the source file.
        file_info: sidecar data dict (slug, doc_type, etc.).
        cfg: carta config dict.
        client: connected QdrantClient.
        repo_root: repo root for relative path computation.
        max_tokens: chunking parameter.
        overlap_fraction: chunking parameter.
        verbose: if True, print progress to stdout.

    Returns:
        Tuple of (chunk_count: int, sidecar_updates: dict).

    Raises:
        EmbedCancelled: ``cancel_event`` was set (the file timed out). Checked
            between stages and before every Qdrant write, so an abandoned
            worker stops writing instead of racing a later embed (#181).

    Stages, in order: ``_extract_pages`` → ``_chunk_pages`` → ``_chunk_metadata``
    → the text upsert → ``_pdf_visual_stage`` (PDFs only) →
    ``_file_sidecar_updates`` → ``_queue_unextractable_for_ocr`` →
    ``_sweep_previous_points`` → ``_downgrade_incomplete_status`` →
    ``_record_enrichment_on_source``.
    """
    check_cancel(cancel_event)
    if progress:
        progress.step(f"extracting {file_path.suffix} text")
    elif verbose:
        print(f"    extracting {file_path.suffix} text...", flush=True)
    suffix = file_path.suffix.lower()
    extracted = _extract_pages(file_path, suffix, cfg, repo_root, cancel_event)
    if extracted is None:
        # Leave the sidecar re-pickable: the file is retried once openpyxl
        # is installed. No mtime/hash fields are stamped.
        return 0, {"status": "pending"}
    pages, frontmatter_meta, page_classes = extracted
    check_cancel(cancel_event)
    if progress:
        progress.step(f"chunking {len(pages)} page(s)")
    elif verbose:
        print(f"    extracted {len(pages)} page(s); chunking...", flush=True)
    raw_chunks = _chunk_pages(pages, frontmatter_meta, file_path, cfg,
                              max_tokens, overlap_fraction)
    if progress:
        progress.step(f"embedding {len(raw_chunks)} chunks → Qdrant")
    elif verbose:
        print(f"    built {len(raw_chunks)} chunk(s); embedding + upserting...", flush=True)

    slug = file_info.get("slug", file_path.stem)
    generation = int(file_info.get("generation") or 1)
    metadata = _chunk_metadata(file_path, file_info, cfg, repo_root, slug, generation,
                               frontmatter_meta, suffix)

    enriched = [{**metadata, **chunk} for chunk in raw_chunks]
    # expected_text counts only non-empty chunks — upsert_chunks drops empty ones
    # before embedding, so the cleanup gate must compare against the same set.
    # kept_text_chunks mirrors the same filter so we can derive their point IDs.
    kept_text_chunks = [c for c in enriched if (c.get("text") or "").strip()]
    expected_text = len(kept_text_chunks)

    # Zero usable text: for non-PDF files there's no image-chunk rescue path, so
    # flag immediately. PDFs may still produce content via the vision path below.
    if expected_text == 0 and suffix != ".pdf":
        return _zero_text_result(file_path, suffix)

    count = upsert_chunks(enriched, cfg, client=client, cancel_event=cancel_event)

    # A chunk the model cannot take even at the truncation floor will fail the
    # same way on every run (#103). Count it out of the expected set — so the
    # doc can finish instead of sitting 'partial' and re-embedding forever —
    # and record the gap in the sidecar. Transient failures are NOT marked and
    # still downgrade the doc to a re-pickable status below.
    unembeddable = [c for c in kept_text_chunks if c.get(UNEMBEDDABLE_KEY)]
    if unembeddable:
        kept_text_chunks = [c for c in kept_text_chunks if not c.get(UNEMBEDDABLE_KEY)]
        expected_text = len(kept_text_chunks)

    # Vision progress tracking — events collected by callback, passed to caller via sidecar_updates
    page_events: list[dict] = []
    visual = _VisualOutcome()
    if suffix == ".pdf":
        _pdf_visual_stage(
            visual, unembeddable, page_events, file_path, file_info, cfg, client,
            repo_root, slug, generation, len(raw_chunks), max_tokens, page_classes,
            verbose, progress, cancel_event,
        )

    sidecar_updates = _file_sidecar_updates(file_path, generation, count, visual,
                                            page_events, unembeddable)

    # Nothing extractable anywhere: no text was attempted, no image chunks were
    # attempted, and no pages are queued for pass-2 visual embedding.
    if (expected_text == 0 and visual.expected_images == 0
            and not (visual.visual_queue_updates.get(VISUAL_PENDING_KEY) or [])):
        _queue_unextractable_for_ocr(sidecar_updates, file_path, suffix, pages, cfg, verbose)

    # Last check before the destructive steps: a cancelled (timed-out) file must
    # not sweep points or stamp sidecars after the watchdog moved on (#181).
    check_cancel(cancel_event)

    # File fully embedded — clear any per-page resume checkpoint.
    if suffix == ".pdf":
        cp = _vision_checkpoint_path(repo_root, slug)
        try:
            if cp is not None:
                cp.unlink(missing_ok=True)
        except OSError:
            pass

    _sweep_previous_points(sidecar_updates, file_path, file_info, cfg, client, repo_root,
                           count, expected_text, kept_text_chunks, visual, cancel_event)
    _downgrade_incomplete_status(sidecar_updates, count, expected_text, visual)

    # This file IS an enrichment doc (metadata["enriches"] was set above): stamp
    # the SOURCE's sidecar (enrichment_path, enrichment_source_hash, deep_scan
    # requested->done) — but only once the embed's FINAL status (after the
    # honest-success-accounting downgrades above) is genuinely "embedded". A
    # total upsert failure (embed_failed) or a partial upsert must NOT stamp —
    # otherwise the source records "enrichment ingested" against its own
    # CURRENT file_hash, which enrichment_is_stale can then never flag as
    # stale, permanently hiding the failure.
    if metadata.get("enriches") and sidecar_updates.get("status") == "embedded":
        _record_enrichment_on_source(repo_root, metadata["enriches"],
                                     file_path.relative_to(repo_root), cancel_event)

    return count + visual.image_chunk_count, sidecar_updates


def _extract_pages(file_path: Path, suffix: str, cfg: dict, repo_root: Path,
                   cancel_event: Optional[threading.Event]):
    """Extract the file's text, page by page.

    Returns ``(pages, frontmatter_meta, page_classes)``, or None when a
    spreadsheet cannot be read because openpyxl is missing (the caller leaves
    the file re-pickable). ``page_classes`` is a list of PageClass for a PDF
    classified in the same fitz pass as its text extraction (two_pass_visual
    on), and None otherwise — including when that classification failed, which
    signals the visual stage to skip both inline vision and two-pass queueing.
    """
    # For PDFs with two_pass_visual enabled, classify pages in the SAME fitz pass as
    # text extraction — avoid opening the PDF twice.
    page_classes: list | None = None  # populated for PDFs when two_pass_visual is on
    tabular_meta: dict = {}
    if suffix == ".md":
        pages, frontmatter_meta = extract_markdown_text(file_path)
    elif suffix in SPREADSHEET_SUFFIXES:
        try:
            pages, tabular_meta = extract_spreadsheet_text(file_path)
        except OpenpyxlMissing as e:
            print(f"Warning: {e}", file=sys.stderr, flush=True)
            return None
        frontmatter_meta = {}
        check_cancel(cancel_event)
        # Companion note: transparency artifact, fail-open (not load-bearing).
        write_companion(
            repo_root, file_path.relative_to(repo_root),
            tabular_meta.get("companion_markdown", ""),
        )
    elif suffix == ".pdf" and cfg.get("embed", {}).get("two_pass_visual", True):
        try:
            analyzer = PageAnalyzer(cfg)
            pages, page_classes = extract_pdf_text_and_classify(file_path, analyzer)
        except Exception as _cls_exc:
            # Classification failed: fall back to text-only extraction and skip inline vision
            # (fail closed — do not escalate to the heavy VLM path).
            print(
                f"Warning: two_pass_visual page classification failed for {file_path}: {_cls_exc}; "
                f"pages left unclassified — skipping inline vision for this file; two-pass visual "
                f"queueing also skipped — file has no visual coverage until flagged (carta flag) "
                f"or re-embedded",
                file=sys.stderr,
                flush=True,
            )
            pages = extract_pdf_text(file_path)
            page_classes = None  # signals: skip both inline vision AND two-pass queue
        frontmatter_meta = {}
    else:
        pages = extract_pdf_text(file_path)
        frontmatter_meta = {}
    return pages, frontmatter_meta, page_classes


def _chunk_pages(pages: list, frontmatter_meta: dict, file_path: Path, cfg: dict,
                 max_tokens: int, overlap_fraction: float) -> list[dict]:
    """Chunk the pages and prefix each chunk with its contextual header."""
    raw_chunks = chunk_text(pages, max_tokens=max_tokens, overlap_fraction=overlap_fraction)
    chunking_cfg = cfg.get("embed", {}).get("chunking", {})
    if chunking_cfg.get("contextual_header", True):
        doc_title = resolve_doc_title(frontmatter_meta, pages, file_path)
        apply_contextual_headers(
            raw_chunks, doc_title,
            include_section=chunking_cfg.get("contextual_header_section", True),
        )
    return raw_chunks


def _chunk_metadata(file_path: Path, file_info: dict, cfg: dict, repo_root: Path,
                    slug: str, generation: int, frontmatter_meta: dict, suffix: str) -> dict:
    """The payload fields every text chunk of this file carries.

    Sets ``enriches`` when the file is an enrichment doc whose source exists.
    """
    metadata = {
        "slug": slug,
        "file_path": str(file_path.relative_to(repo_root)),
        "doc_type": file_info.get("doc_type", "unknown"),
        "doc_generation": generation,
    }
    if frontmatter_meta:
        metadata["frontmatter"] = frontmatter_meta
    if suffix in SPREADSHEET_SUFFIXES:
        metadata["derived"] = "spreadsheet"
        metadata["companion_path"] = str(
            companion_rel_path(file_path.relative_to(repo_root)))

    from carta.embed.enrichment import enrichment_suffix, source_rel_for_enrichment

    rel_of_file = file_path.relative_to(repo_root)
    if rel_of_file.name.endswith(enrichment_suffix(cfg)):
        src_rel = source_rel_for_enrichment(rel_of_file, cfg)
        if src_rel and (repo_root / src_rel).is_file():
            metadata["enriches"] = str(src_rel)
    return metadata


def _zero_text_result(file_path: Path, suffix: str) -> tuple[int, dict]:
    """A non-PDF with no usable text: report it and return its final sidecar updates."""
    if suffix in SPREADSHEET_SUFFIXES:
        zero_status = "no_text_content"
        print(
            f"Note: {file_path.name}: no text-bearing cells — nothing embedded "
            f"(numeric-only data is deliberately not indexed)",
            flush=True,
        )
    else:
        zero_status = "extraction_failed"
        print(
            f"Warning: {file_path.name}: 0 extractable characters — "
            f"skipped (empty or unreadable file)",
            flush=True,
        )
    return 0, {
        "status": zero_status,
        "indexed_at": datetime.now(timezone.utc).isoformat(),
        "chunk_count": 0,
        "image_count": 0,
        "image_chunks": 0,
        "file_mtime": os.path.getmtime(str(file_path)),
        "visual_pages": 0,
        "_vision_events": [],
    }


def _vision_progress_callback(page_events: list[dict], progress):
    """The per-page callback inline vision reports through: records each page's
    event in ``page_events`` and shows it on ``progress``."""
    def _vision_callback(
        page_num: int,
        total_pages: int,
        page_class: str,
        model_used: str,
        char_count: int,
    ) -> None:
        page_events.append({
            "page": page_num,
            "page_class": page_class,
            "model_used": model_used,
            "char_count": char_count,
        })
        if progress:
            if model_used == "skip":
                msg = f"vision: page {page_num}/{total_pages} → pure-text (skip)"
            else:
                msg = f"vision: page {page_num}/{total_pages} → {model_used} → {char_count} chars"
            progress.step(msg)
    return _vision_callback


def _pdf_visual_stage(
    visual: _VisualOutcome,
    unembeddable: list,
    page_events: list[dict],
    file_path: Path,
    file_info: dict,
    cfg: dict,
    client,
    repo_root: Path,
    slug: str,
    generation: int,
    n_text_chunks: int,
    max_tokens: int,
    page_classes,
    verbose: bool,
    progress,
    cancel_event: Optional[threading.Event],
) -> None:
    """PDFs only: queue image-heavy pages for the drain, or run inline vision.

    Fills ``visual`` in place and extends ``unembeddable`` with image chunks the
    model cannot take (#103). Vision is fail-open (D-11, D-12): an error is
    logged and the text embed stands.
    """
    # Two-pass visual: classify pages cheaply and queue image-heavy ones for deferred
    # visual embedding instead of running inline VLM/ColPali.
    # Classification was already performed during text extraction above (single fitz pass).
    # page_classes is:
    #   - a list[PageClass]  → classification succeeded; use two-pass path
    #   - None               → two_pass_visual is off OR classification failed (fail closed:
    #                          skip inline vision; no heavy path for this file)
    two_pass_visual = cfg.get("embed", {}).get("two_pass_visual", True)
    # _skip_inline_vision: True when we must NOT fall through to ColPali/VLM.
    # Set True when two_pass_visual queued pages normally, OR when classification
    # failed (fail closed — never escalate to the heavy path on error).
    _skip_inline_vision = False

    if two_pass_visual and page_classes is not None:
        # Pass the repo-relative path for call-site compatibility (the sidecar's
        # current_path); _mark_or_collect_visual_pages no longer uses it to gate
        # queueing — colpali_scoped_paths is scope-independent for queueing/OCR,
        # it only gates the ColPali embed step later in the pass-2 drain
        # (_visual_embed_one_page). Every image-heavy page gets queued here
        # regardless of scope. _skip_inline_vision stays True regardless, so the
        # heavy inline VLM/ColPali path is never run for a two-pass file.
        _rel_path = (
            str(file_path.relative_to(repo_root))
            if file_path.is_relative_to(repo_root) else str(file_path)
        )
        visual.visual_queue_updates = _mark_or_collect_visual_pages(
            page_classes, cfg, _rel_path
        )
        _skip_inline_vision = True  # two-pass queued; inline path not needed
    elif two_pass_visual and page_classes is None:
        # Classification error was already logged during extraction; fail closed.
        # Do NOT run the heavy inline vision path for this file.
        visual.visual_queue_updates = {}
        _skip_inline_vision = True

    if two_pass_visual and page_classes is not None:
        # Skip inline ColPali + VLM entirely — image-heavy pages are queued for pass-2
        if verbose and visual.visual_queue_updates:
            pending_pages = visual.visual_queue_updates.get(VISUAL_PENDING_KEY, [])
            print(
                f"    two_pass_visual: queuing {len(pending_pages)} image-heavy page(s) "
                f"for deferred visual embedding",
                flush=True,
            )
    elif not two_pass_visual:
        visual.visual_queue_updates = {}

    # A `carta flag` force-queue (deep_scan: requested) must survive a text
    # re-embed / repair that happens in between the flag and the visual
    # drain. _mark_or_collect_visual_pages only returns THIS pass's
    # freshly-classified image-heavy pages — merging that in via a plain
    # dict-key overwrite (at the sidecar_updates.update() merge in
    # _file_sidecar_updates) would silently shrink visual_pending to whatever
    # this pass's classifier calls image-heavy, dropping pages the flag
    # force-queued that now look ordinary. Union with whatever was already
    # pending while the flag is still live.
    if file_path.is_relative_to(repo_root):
        _existing_sc = read_sidecar(sidecar_path(file_path, repo_root)) or {}
        if _existing_sc.get("deep_scan") == "requested":
            _prior_pending = _existing_sc.get(VISUAL_PENDING_KEY) or []
            _fresh_pending = visual.visual_queue_updates.get(VISUAL_PENDING_KEY) or []
            _unioned_pending = sorted(set(_prior_pending) | set(_fresh_pending))
            if _unioned_pending:
                visual.visual_queue_updates[VISUAL_PENDING_KEY] = _unioned_pending

    # Check if ColPali multimodal embedding is enabled (Issue #1)
    colpali_enabled = (not _skip_inline_vision) and cfg.get("embed", {}).get("colpali_enabled", False)

    # NEW: ColPali multimodal path for visual pages
    if colpali_enabled:
        _inline_colpali(visual, file_path, file_info, cfg, client, repo_root,
                        verbose, progress, cancel_event)

    # Use intelligent extraction with GLM-OCR/LLaVA routing (Phase 999.4)
    # Skipped when two_pass_visual queued pages OR when classification failed (fail closed).
    if not _skip_inline_vision:
        _inline_image_descriptions(
            visual, unembeddable, page_events, file_path, cfg, client, repo_root, slug,
            generation, n_text_chunks, max_tokens, verbose, progress, cancel_event,
        )


def _inline_colpali(visual: _VisualOutcome, file_path: Path, file_info: dict, cfg: dict,
                    client, repo_root: Path, verbose: bool, progress,
                    cancel_event: Optional[threading.Event]) -> None:
    """Inline ColPali page embedding (two_pass_visual off), within colpali_scoped_paths."""
    # Directory/glob scoping: skip ColPali for files outside configured scope
    embed_cfg = cfg.get("embed", {})
    colpali_scoped_paths: list = embed_cfg.get("colpali_scoped_paths", [])
    rel_path_str = str(file_path.relative_to(repo_root)) if file_path.is_relative_to(repo_root) else str(file_path)
    _in_scope = _colpali_path_in_scope(rel_path_str, colpali_scoped_paths)
    if not _in_scope:
        if verbose:
            print(
                f"    ColPali: skipping {rel_path_str} (not in colpali_scoped_paths)",
                flush=True,
            )
    else:
        if progress:
            progress.step("ColPali: embedding visual pages")
        try:
            visual.visual_pages_count = _embed_visual_pages_colpali(
                file_path, file_info, cfg, client, repo_root, verbose,
                cancel_event=cancel_event,
            )
        except Exception as exc:
            # Fail-open: log error but continue with standard extraction
            print(
                f"Warning: ColPali visual embedding failed for {file_path}: {exc}",
                file=sys.stderr,
                flush=True
            )


def _inline_image_descriptions(
    visual: _VisualOutcome,
    unembeddable: list,
    page_events: list[dict],
    file_path: Path,
    cfg: dict,
    client,
    repo_root: Path,
    slug: str,
    generation: int,
    n_text_chunks: int,
    max_tokens: int,
    verbose: bool,
    progress,
    cancel_event: Optional[threading.Event],
) -> None:
    """Inline image descriptions (GLM-OCR/LLaVA routing), legacy extraction as fallback.

    Image chunks are numbered on from the text chunks (``n_text_chunks``).
    """
    if progress:
        progress.step("extracting image descriptions")
    checkpoint_path = _vision_checkpoint_path(repo_root, slug)
    try:
        from carta.vision.router import extract_image_descriptions_intelligent
        img_descs = extract_image_descriptions_intelligent(
            file_path, cfg, progress_callback=_vision_progress_callback(page_events, progress),
            cancel_event=cancel_event,
            checkpoint_path=checkpoint_path,
            failures=visual.failed_pages,
        )
        visual.image_count = len(img_descs)

        if img_descs:
            image_chunks = []
            for desc in img_descs:
                for part_text in _split_vision_text(desc["text"], max_tokens):
                    image_chunks.append({
                        "slug": slug,
                        "file_path": str(file_path.relative_to(repo_root)),
                        "doc_type": "image_description",
                        "doc_generation": generation,
                        "page_num": desc["page_num"],
                        "image_index": desc["image_index"],
                        "chunk_index": n_text_chunks + len(image_chunks),
                        "text": part_text,
                        # Phase 999.4: extraction provenance
                        "model_used": desc.get("model_used", "llava"),
                        "content_type": desc.get("content_type", "visual"),
                    })
            # Count only non-empty chunks — upsert_chunks drops empty ones,
            # and a clean drop must not read as a partial upsert to the gate.
            visual.kept_image_chunks = [c for c in image_chunks if (c.get("text") or "").strip()]
            visual.expected_images = len(visual.kept_image_chunks)
            visual.image_chunk_count = upsert_chunks(image_chunks, cfg, client=client,
                                                     cancel_event=cancel_event)
            unembeddable += [c for c in visual.kept_image_chunks if c.get(UNEMBEDDABLE_KEY)]
            visual.kept_image_chunks = [c for c in visual.kept_image_chunks
                                        if not c.get(UNEMBEDDABLE_KEY)]
            visual.expected_images = len(visual.kept_image_chunks)
            if verbose:
                print(f"    embedded {visual.image_chunk_count} image description chunk(s)", flush=True)

            # Build vision metadata for sidecar (Phase 999.4-04)
            visual.vision_metadata = _build_vision_metadata(img_descs)
    except Exception as exc:
        # Fail-open: log error but don't block embedding
        print(
            f"Warning: intelligent vision extraction failed for {file_path}: {exc}",
            file=sys.stderr,
            flush=True
        )
        # Fallback to legacy extraction if available
        try:
            from carta.embed.vision import extract_image_descriptions
            img_descs = extract_image_descriptions(file_path, cfg)
            visual.image_count = len(img_descs)

            if img_descs:
                image_chunks = []
                for desc in img_descs:
                    image_chunks.append({
                        "slug": slug,
                        "file_path": str(file_path.relative_to(repo_root)),
                        "doc_type": "image_description",
                        "doc_generation": generation,
                        "page_num": desc["page_num"],
                        "image_index": desc["image_index"],
                        "chunk_index": n_text_chunks + len(image_chunks),
                        "text": desc["text"],
                    })
                visual.kept_image_chunks = [c for c in image_chunks if (c.get("text") or "").strip()]
                visual.expected_images = len(visual.kept_image_chunks)
                visual.image_chunk_count = upsert_chunks(image_chunks, cfg, client=client,
                                                         cancel_event=cancel_event)
                unembeddable += [c for c in visual.kept_image_chunks if c.get(UNEMBEDDABLE_KEY)]
                visual.kept_image_chunks = [c for c in visual.kept_image_chunks
                                            if not c.get(UNEMBEDDABLE_KEY)]
                visual.expected_images = len(visual.kept_image_chunks)
                if verbose:
                    print(f"    embedded {visual.image_chunk_count} image description chunk(s) (legacy)", flush=True)
        except Exception as legacy_exc:
            print(
                f"Warning: legacy vision extraction also failed: {legacy_exc}",
                file=sys.stderr,
                flush=True
            )


def _file_sidecar_updates(file_path: Path, generation: int, count: int,
                          visual: _VisualOutcome, page_events: list[dict],
                          unembeddable: list) -> dict:
    """The sidecar updates of an embed that wrote ``count`` text chunks."""
    sidecar_updates = {
        "status": "embedded",
        "indexed_at": datetime.now(timezone.utc).isoformat(),
        "chunk_count": count + visual.image_chunk_count,
        "image_count": visual.image_count,
        "image_chunks": visual.image_chunk_count,
        "file_mtime": os.path.getmtime(str(file_path)),
        "visual_pages": visual.visual_pages_count,  # NEW: ColPali visual pages
        "generation": generation,  # persist generation so bulk sidecars don't stay at 0
    }

    # Add vision metadata if available (Phase 999.4-04)
    if visual.vision_metadata:
        sidecar_updates["vision"] = visual.vision_metadata

    # Add ColPali metadata if visual pages were embedded (Issue #1)
    if visual.visual_pages_count > 0:
        sidecar_updates["colpali"] = {
            "enabled": True,
            "visual_pages_embedded": visual.visual_pages_count,
        }

    # Pages with a failed or unfinished OCR/description call (#229):
    # `carta embed --visual --retry-failed` redoes them.
    if visual.failed_pages:
        sidecar_updates[VISUAL_FAILED_KEY] = dict(visual.failed_pages)

    # Merge deferred visual-queue updates (two_pass_visual pass-1: visual_pending pages)
    if visual.visual_queue_updates:
        sidecar_updates.update(visual.visual_queue_updates)

    sidecar_updates["_vision_events"] = page_events

    # Record any permanent one-chunk gaps (#103) so the operator — and a later
    # audit — can see the doc is done but not whole. Always written, so a later
    # clean embed clears an earlier gap.
    sidecar_updates["unembeddable_chunks"] = sorted(
        int(c["chunk_index"]) for c in unembeddable if "chunk_index" in c
    )
    return sidecar_updates


def _queue_unextractable_for_ocr(sidecar_updates: dict, file_path: Path, suffix: str,
                                 pages: list, cfg: dict, verbose: bool) -> None:
    """Nothing extractable anywhere: queue the pages for OCR, or mark extraction_failed.

    Gives OCR a chance before declaring failure (#38 part 1): a PDF with no
    extractable text is almost certainly scanned/flattened, so queue every
    page for the `--visual` drain (glm-ocr text + ColPali) rather than
    dead-ending. extraction_failed is reserved for inputs OCR can't help:
    non-PDFs, zero-page PDFs, or runs with visual/OCR disabled.
    """
    embed_cfg = cfg.get("embed", {})
    ocr_recoverable = (
        suffix == ".pdf"
        and len(pages) > 0
        and embed_cfg.get("two_pass_visual", True)
        and embed_cfg.get("vision_routing", "auto") != "off"
    )
    if ocr_recoverable:
        add_pending_pages(sidecar_updates, list(range(1, len(pages) + 1)))
        if verbose:
            print(
                f"    {file_path.name}: 0 extractable text — queued "
                f"{len(pages)} page(s) for OCR (run `carta embed --visual`)",
                flush=True,
            )
    else:
        sidecar_updates["status"] = "extraction_failed"
        print(
            f"Warning: {file_path.name}: 0 extractable characters — skipped "
            f"(scanned PDF? OCR may be required)",
            flush=True,
        )


def _sweep_previous_points(sidecar_updates: dict, file_path: Path, file_info: dict,
                           cfg: dict, client, repo_root: Path, count: int,
                           expected_text: int, kept_text_chunks: list,
                           visual: _VisualOutcome,
                           cancel_event: Optional[threading.Event]) -> None:
    """Delete every point for this file except the ones just written, but only when
    the upsert was complete.

    A partial upsert leaves the new chunks incomplete; removing existing points
    would then lose data from BOTH old and new. Require exact counts.
    ID-set-based cleanup (HasIdCondition) subsumes generation arithmetic and
    additionally removes: legacy slug-keyed duplicates, tail chunks of shrunken
    files, and any points from a same-generation re-embed that the old
    doc_generation!=g filter would have spared.
    """
    rel_path = str(file_path.relative_to(repo_root))
    image_chunk_count = visual.image_chunk_count
    if count + image_chunk_count > 0 and count == expected_text and image_chunk_count == visual.expected_images:
        coll = collection_for_doc_type(cfg, file_info.get("doc_type", "unknown"))
        keep_ids = [
            _point_id_versioned(
                c.get("file_path") or c["slug"], c["chunk_index"], c.get("doc_generation", 1)
            )
            for c in kept_text_chunks + visual.kept_image_chunks
        ]
        check_cancel(cancel_event)
        delete_other_points(client, coll, rel_path=rel_path, keep_ids=keep_ids,
                            cancel_event=cancel_event)
        # That sweep also removed the visual drain's OCR points for this file
        # (their IDs are not in keep_ids), so the drain's per-page count restarts
        # from zero (#147). When no sweep ran, older drain points survive and
        # their counts stay; a later drain of each page replaces them.
        sidecar_updates[VISUAL_TEXT_CHUNKS_KEY] = {}
    elif count + image_chunk_count > 0:
        print(
            f"Warning: partial upsert for {rel_path} ({count}/{expected_text} text, "
            f"{image_chunk_count}/{visual.expected_images} image) — keeping previous generation's points",
            flush=True,
        )


def _downgrade_incomplete_status(sidecar_updates: dict, count: int, expected_text: int,
                                 visual: _VisualOutcome) -> None:
    """Honest success accounting.

    If text/image chunks were attempted but not all persisted, do NOT report a
    clean "embedded". Downgrade to a re-pickable status so discovery retries the
    file and the summary/operator see the gap. Files whose pages are queued for
    the visual/OCR drain are not failures — their text legitimately lands in
    pass 2 — so they are excluded here.
    """
    visual_pending = bool(visual.visual_queue_updates.get(VISUAL_PENDING_KEY))
    attempted = expected_text + visual.expected_images
    persisted = count + visual.image_chunk_count
    if sidecar_updates.get("status") == "embedded" and attempted > 0 and not visual_pending:
        if persisted == 0:
            sidecar_updates["status"] = "embed_failed"
        elif persisted < attempted:
            sidecar_updates["status"] = "partial"


def _record_enrichment_on_source(repo_root: Path, enriches: str, rel_of_file: Path,
                                 cancel_event: Optional[threading.Event]) -> None:
    """Stamp the enriched source's sidecar once this enrichment doc is embedded."""
    from carta.embed.enrichment import record_enrichment
    check_cancel(cancel_event)
    try:
        record_enrichment(repo_root, Path(enriches), rel_of_file)
    except SidecarUnreadable as exc:
        print(f"Warning: enrichment not recorded on its source: {exc}",
              file=sys.stderr, flush=True)


def _build_vision_metadata(img_descs: list[dict]) -> dict:
    """Build vision metadata dict for sidecar from extraction results.
    
    Args:
        img_descs: List of extraction result dicts from intelligent routing
        
    Returns:
        Vision metadata dict for sidecar
    """
    # Count pages by model used
    glm_ocr_pages = sum(1 for d in img_descs if d.get("model_used") == "glm-ocr")
    llava_pages = sum(1 for d in img_descs if d.get("model_used") == "llava")
    hybrid_pages = sum(1 for d in img_descs if d.get("model_used") == "hybrid")
    
    # Build per-page details
    page_details = []
    for desc in img_descs:
        page_details.append({
            "page": desc.get("page_num", 0),
            "content_type": desc.get("content_type", "visual"),
            "model": desc.get("model_used", "llava"),
            "has_tables": desc.get("has_tables", False),
            "confidence": desc.get("confidence", 0.0),
        })
    
    return {
        "enabled": True,
        "pages_analyzed": len(img_descs),
        "extraction_summary": {
            "glm_ocr_pages": glm_ocr_pages,
            "llava_pages": llava_pages,
            "hybrid_pages": hybrid_pages,
        },
        "page_details": page_details,
    }


def _delete_visual_orphans(client, cfg: dict, rel_path: str, keep_page_nums: list[int],
                           cancel_event: Optional[threading.Event] = None) -> None:
    """Sweep stale visual points for one file.

    Deletes every ``{project}_visual`` point for ``rel_path`` except the stable
    IDs of ``keep_page_nums``. Mirrors the text lane's post-upsert
    ``delete_other_points`` call: id-set-based, so it removes legacy
    slug-keyed points, pre-fix generation-less points, and pages the document no
    longer has — regardless of doc_generation. Best-effort (delete_other_points
    retries and never raises), except that a set ``cancel_event`` raises
    ``EmbedCancelled`` before any further attempt (#181).
    """
    coll = f"{cfg['project_name']}_visual"
    keep_ids = [_visual_point_id(rel_path, p) for p in keep_page_nums]
    delete_other_points(client, coll, rel_path=rel_path, keep_ids=keep_ids,
                        cancel_event=cancel_event)


def _embed_visual_pages_colpali(
    file_path: Path,
    file_info: dict,
    cfg: dict,
    client,
    repo_root: Path,
    verbose: bool = False,
    cancel_event: Optional[threading.Event] = None,
) -> int:
    """Embed visual PDF pages using ColPali/ColQwen2 late-interaction retrieval.

    This function implements the parallel multimodal embedding pathway (Issue #1).
    It embeds each page as multi-vector patches and stores the page PNG in cache.

    Args:
        file_path: Absolute path to the PDF file.
        file_info: Sidecar data dict (slug, doc_type, etc.).
        cfg: Carta config dict (must contain colpali_* settings).
        client: Connected QdrantClient.
        repo_root: Repo root for relative path computation.
        verbose: If True, print progress to stdout.

    Returns:
        Number of visual pages embedded.

    Raises:
        ImportError: If colpali-engine is not installed.
        ColPaliError: If embedding fails.
    """
    # Check if ColPali is available
    from carta.embed.colpali import is_colpali_available, ColPaliEmbedder

    if not is_colpali_available():
        if verbose:
            print(
                "    ColPali not available (install with: pip install 'carta-cc[visual'])",
                flush=True,
            )
        return 0

    # Get ColPali config
    embed_cfg = cfg.get("embed", {})
    model_name = embed_cfg.get("colpali_model", "vidore/colqwen2-v1.0-hf")
    device = embed_cfg.get("colpali_device", "cpu")
    batch_size = embed_cfg.get("colpali_batch_size", 1)
    cache_dir = embed_cfg.get("colpali_sidecar_path", ".carta/visual_cache/")
    
    # Ensure cache_dir is absolute (relative to repo_root)
    cache_dir_path = Path(cache_dir)
    if not cache_dir_path.is_absolute():
        cache_dir_path = repo_root / cache_dir_path
    cache_dir = str(cache_dir_path)

    # Get file slug
    slug = file_info.get("slug", file_path.stem)

    if verbose:
        print(f"    ColPali: embedding visual pages with {model_name}...", flush=True)

    try:
        # Initialize embedder
        embedder = ColPaliEmbedder(
            model_name=model_name,
            device=device,
            batch_size=batch_size,
            cache_dir=cache_dir,
        )

        # Determine which pages to embed based on visual content
        # For now, embed all pages (intelligent routing can be added later)
        # TODO: Use page classifier to select only visual-rich pages

        # Embed all pages (or use specific page numbers if classified)
        page_results = embedder.embed_pdf_pages(file_path, page_nums=None)

        if not page_results:
            return 0

        # Save PNGs to cache and prepare for Qdrant upsert
        visual_pages = []
        for result in page_results:
            check_cancel(cancel_event)  # no PNG-cache writes once timed out (#181)
            page_num = result["page_num"]
            vectors = result["vectors"]
            png_bytes = result["png_bytes"]

            # Save PNG to cache
            png_path = embedder.save_page_cache(file_path, page_num, png_bytes)

            # Prepare visual page metadata for Qdrant
            # Handle case where cache_dir is not inside repo_root
            try:
                png_rel_path = str(png_path.relative_to(repo_root))
            except ValueError:
                # png_path is outside repo_root, use absolute path
                png_rel_path = str(png_path)

            # Prepare visual page metadata for Qdrant
            visual_pages.append({
                "slug": slug,
                "file_path": str(file_path.relative_to(repo_root)),
                "page_num": page_num,
                "vectors": vectors,
                "png_path": png_rel_path,
                "doc_type": "visual_page",
                "extraction_model": model_name,
            })

        # Upsert to visual collection
        if visual_pages:
            check_cancel(cancel_event)
            upserted = upsert_visual_pages(visual_pages, cfg, client=client,
                                           cancel_event=cancel_event)
            rel_path = str(file_path.relative_to(repo_root))
            check_cancel(cancel_event)
            _delete_visual_orphans(client, cfg, rel_path, [p["page_num"] for p in visual_pages],
                                   cancel_event=cancel_event)
            if verbose:
                print(f"    ColPali: embedded {upserted} visual page(s)", flush=True)
            return upserted

        return 0

    except Exception as exc:
        print(
            f"Warning: ColPali embedding failed: {exc}",
            file=sys.stderr,
            flush=True,
        )
        raise
