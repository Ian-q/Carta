"""Smart vision router for PDF page extraction.

Routes each PDF page to the appropriate extraction strategy based on
PageAnalyzer classification. PURE_TEXT pages produce zero model calls.
"""
import base64
import concurrent.futures
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


try:
    import fitz  # PyMuPDF
except ImportError:
    fitz = None  # type: ignore

from carta import backend
from carta.mupdf_util import mupdf_quiet
from carta.vision.classifier import PageAnalyzer, PageClass, PageProfile
from carta.vision.prompt_echo import strip_prompt_echo
from carta.vision.stream_guard import VisionText, read_stream


def vision_request_body(
    model: str, prompt: str, image_b64: str, *, stream: bool, num_ctx: int = 0,
    max_tokens: int = 0,
) -> dict:
    """Ollama /api/generate body for one OCR/vision call.

    ``num_ctx`` > 0 is sent as ``options.num_ctx`` (#148): without it Ollama runs
    the request at the server's default context, which one page image can exceed.
    ``max_tokens`` > 0 is sent as ``options.num_predict`` (#229): Ollama's default
    lets a model that never stops run until the context window is full.
    """
    body: dict = {"model": model, "prompt": prompt, "images": [image_b64], "stream": stream}
    options = {}
    if num_ctx and num_ctx > 0:
        options["num_ctx"] = int(num_ctx)
    if max_tokens and max_tokens > 0:
        options["num_predict"] = int(max_tokens)
    if options:
        body["options"] = options
    return body


_CHECKPOINT_SCHEMA_VERSION = 1


def load_vision_checkpoint(
    path: Optional[Path],
    vision_model: str,
    ocr_model: str,
) -> dict[int, list[dict]]:
    """Read completed-page chunks from a checkpoint file.

    Returns ``{page_num: [chunk, ...]}`` for pages already processed in a prior
    run. Returns an empty dict if the file is missing, unreadable, the schema
    version doesn't match, or the configured models have changed since the
    checkpoint was written (in which case the stale checkpoint is removed).
    """
    if path is None or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    if data.get("schema_version") != _CHECKPOINT_SCHEMA_VERSION:
        return {}
    if data.get("vision_model") != vision_model or data.get("ocr_model") != ocr_model:
        # Model swap invalidates prior partial work.
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return {}
    out: dict[int, list[dict]] = {}
    for entry in data.get("completed_pages", []):
        page_num = entry.get("page_num")
        chunks = entry.get("chunks", [])
        if isinstance(page_num, int) and isinstance(chunks, list):
            out[page_num] = chunks
    return out


def save_vision_checkpoint(
    path: Optional[Path],
    file_path: Path,
    vision_model: str,
    ocr_model: str,
    completed_chunks: list[dict],
) -> None:
    """Atomically persist the running list of completed-page chunks.

    Writes to a sibling tempfile then renames into place so a partial write
    can never corrupt a checkpoint mid-run. Logging errors (disk full, etc.)
    are intentionally swallowed — checkpointing is best-effort.
    """
    if path is None:
        return
    payload = {
        "schema_version": _CHECKPOINT_SCHEMA_VERSION,
        "file_path": str(file_path),
        "vision_model": vision_model,
        "ocr_model": ocr_model,
        "last_updated": datetime.now(timezone.utc).isoformat(),
        "completed_pages": completed_chunks,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(payload, f)
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError:
        pass


GLM_OCR_PROMPT = """Extract all text content from this document page.

If tables are present, format them as markdown tables with proper headers and alignment.
Preserve numerical values, units, and specifications exactly as shown in the original.
Maintain the document's hierarchical structure (headers, lists, paragraphs).

For technical specifications:
- Keep all numbers, units, and tolerances intact
- Preserve register addresses and bit field descriptions
- Maintain pin numbers and signal names exactly

Output only the extracted content with markdown formatting. No explanatory text."""

# An embedded image this small on its short side (pixels) is not described: rule
# lines, specks, number badges, single glyphs (#240). Images that carry content
# start well above it, so keep it low rather than lose a small diagram.
DECORATIVE_IMAGE_PX = 32
# A page whose images are all that small is still described as a whole when they
# cover this share of it: a figure stored as thin strips.
_STRIPS_MIN_PAGE_SHARE = 0.05

LLAVA_PROMPT = (
    "Transcribe the text visible in this technical image for documentation search. "
    "List every visible text label, annotation, axis label, value with its unit, pin name, "
    "block label, and reference designator exactly as printed. "
    "Do NOT infer or guess component functions, designators, values, or connections that "
    "are not directly legible as text in the image. If something is unreadable, omit it. "
    "Output only the transcribed items, one per line."
)

DEEP_STRUCTURE_PROMPT = (
    "Describe what this technical drawing shows: name each component, state what "
    "connects to what, and note what sits between which elements. Transcribe labels "
    "verbatim, including non-English text. Do not invent details; omit anything "
    "unreadable."
)


def _is_one_colour(pix: Any) -> bool:
    """Whether every pixel is the same. ``Pixmap.is_unicolor`` takes 0.8 s for a tile."""
    data = pix.samples
    return isinstance(data, bytes) and data == data[:pix.n] * (pix.width * pix.height)


def _is_decorative(img: tuple) -> bool:
    """Whether a ``page.get_images()`` entry is too small to carry content (#240)."""
    try:
        return 0 < min(int(img[2]), int(img[3])) <= DECORATIVE_IMAGE_PX
    except (IndexError, TypeError, ValueError):
        return False  # size unknown: describe it


def _without_echo(answer: str, prompt: str) -> str:
    """``answer`` without Carta's own instructions (#240).

    An answer that was nothing else is an empty page, not an unfinished call.
    """
    text = strip_prompt_echo(answer, prompt)
    if text is answer or not isinstance(answer, VisionText):
        return text
    if not text:
        return VisionText.make("", model=answer.model)
    return VisionText.make(text, answer.problem, answer.detail, answer.model)


def tile_rects(x0, y0, x1, y1, dpi, tile_px, overlap):
    """Grid of (x0, y0, x1, y1) point-space clips; each renders <= tile_px per edge at dpi.

    Raises:
        ValueError: if tile_px < 1 or overlap is not in [0, 1) — either would
            make the sliding-window step <= 0, looping forever.
    """
    if tile_px < 1:
        raise ValueError(f"tile_px must be >= 1, got {tile_px!r}")
    if not (0 <= overlap < 1.0):
        raise ValueError(f"overlap must be in [0, 1), got {overlap!r}")
    tile_pts = tile_px / (dpi / 72.0)
    if (x1 - x0) <= tile_pts and (y1 - y0) <= tile_pts:
        return [(x0, y0, x1, y1)]
    step = tile_pts * (1.0 - overlap)
    rects = []
    y = y0
    while True:
        x = x0
        while True:
            rects.append((x, y, min(x + tile_pts, x1), min(y + tile_pts, y1)))
            if x + tile_pts >= x1:
                break
            x += step
        if y + tile_pts >= y1:
            break
        y += step
    return rects


class ModelDeferred(BaseException):
    """A page needs a model other than the one the current batch step runs (#238).

    A ``BaseException`` so the per-call ``except Exception`` guards, which turn a
    failed call into a skipped chunk, let it through to the drain.
    """


# Longest side, in pixels, of the one whole-page image a drawing's description is
# made from (#238). Its small labels come from the OCR tiles, not from this call.
WHOLE_PAGE_FIGURE_PX = 1600


class SmartRouter:
    """Routes PDF pages to extraction strategies via PageAnalyzer classification.

    PURE_TEXT pages produce zero model calls. Other classes trigger targeted
    Ollama calls: GLM-OCR for structured text/tables, LLaVA for embedded
    images, and GLM-OCR → LLaVA fallback for flattened pages.

    Args:
        cfg: Carta config dict.
    """

    def __init__(self, cfg: dict):
        self.cfg = cfg
        embed = cfg.get("embed", {})
        self.ocr_model: str = embed.get("ocr_model", "glm-ocr:latest")
        self.vision_model: str = embed.get("ollama_vision_model", "qwen3-vl:8b-instruct")
        # OCR + vision are ingest work: the GPU host in a split-host setup (#116).
        from carta.config import ingest_ollama_url, vision_call_limits, vision_num_ctx
        self.ollama_url: str = ingest_ollama_url(cfg)
        self.flattened_min_yield: int = embed.get("vision_flattened_min_yield", 50)
        self.max_images_per_page: int = embed.get("vision_max_images_per_page", 4)
        self.vision_workers: int = max(1, int(embed.get("vision_workers", 4)))
        # vision_routing: "auto" | "ocr" | "vision" | "off"
        self.vision_routing: str = embed.get("vision_routing", "auto")
        # Configurable per-call timeout (seconds); replaces the old hardcoded 120
        self.vision_call_timeout: int = int(embed.get("vision_call_timeout_s", 300))
        # Full-page pixmap render DPI; replaces the old hardcoded dpi=150 literals
        # in _route_structured, _route_text_with_images (caption fallback), and
        # _route_flattened (also used by VECTOR_DRAWING, which shares that path).
        self.render_dpi: int = int(embed.get("vision_render_dpi", 150))
        # Ollama context window for every OCR/vision call (#148). Ollama's server
        # default (often 4096) is smaller than one full-page image for current
        # vision models; the request then fails with HTTP 400. 0 = send nothing.
        self.num_ctx: int = vision_num_ctx(cfg)
        # Output cap and total time limit of one call (#229): the per-read timeout
        # above never fires while a runaway generation keeps producing tokens.
        self.max_tokens, self.call_max_s = vision_call_limits(cfg)
        if self.call_max_s:  # a raised per-read timeout raises the total with it
            self.call_max_s = max(self.call_max_s, float(self.vision_call_timeout))
        # Model calls that failed, per page (#148): the drain records them on the
        # sidecar so `carta embed --visual --retry-failed` can redo the page.
        self._failures: dict[int, list[dict]] = {}
        self._failures_lock = threading.Lock()
        # Deep tiled-extraction config (dpi/tile_px/tile_overlap); see extract_page_deep.
        self.deep_cfg: dict = embed.get("deep_scan", {}) or {}
        self.analyzer = PageAnalyzer(cfg)
        # PyMuPDF (fitz) is not thread-safe. Workers must serialize all fitz
        # operations through this lock; Ollama HTTP calls run unlocked so they
        # can overlap across worker threads.
        self._fitz_lock = threading.Lock()
        # Cancel signal for every model call this router makes (#183). The
        # visual drain runs one page at a time and points this at the current
        # page's cancel event, so a timed-out page stops at its next streamed
        # line whichever routing path it is on.
        self.cancel_event: Optional[threading.Event] = None
        # Batching by model (#238), driven by the visual drain. While ``answers`` is
        # a dict, every model call's outcome is kept in it and reused, so a page can
        # be run once per model and then replayed without calling any. While
        # ``only_model`` is set, a call to another model raises ModelDeferred.
        self.answers: Optional[dict] = None
        self.only_model: Optional[str] = None
        # Descriptions of embedded images, for the router's lifetime (#240): a logo
        # or figure repeated on many pages is sent to the model once.
        self._image_answers: dict = {}
        self.quiet = False  # no warnings: the page's replay will print them
        # {model: [calls made, seconds]}, for the drain's time estimate.
        self.call_stats: dict[str, list] = {}

    def extract_pdf(
        self,
        pdf_path: Path,
        progress_callback: Optional[Any] = None,
        cancel_event: Optional[threading.Event] = None,
        checkpoint_path: Optional[Path] = None,
    ) -> list[dict]:
        """Extract vision chunks from all pages of a PDF.

        Args:
            pdf_path: Path to PDF file.
            progress_callback: Optional callback(page_num, total_pages, page_class, model_used, char_count).
                               page_class: "pure_text"|"structured_text"|"text_with_images"|"flattened"|"vector_drawing"
                               model_used: "skip" for PURE_TEXT, otherwise the model name (e.g. "glm-ocr", "llava")
                               char_count: total chars extracted for this page; 0 for skipped pages.
            checkpoint_path: Optional path to a JSON file persisting per-page progress
                             so a re-run can resume mid-PDF. The file is updated after
                             each page completes; the caller is responsible for deleting
                             it once the file is fully embedded.

        Returns:
            List of chunk dicts compatible with carta/embed/file_embed.py expectations.
        """
        if fitz is None:
            raise RuntimeError("PyMuPDF (fitz) not available")
        with mupdf_quiet():
            try:
                doc = fitz.open(str(pdf_path))
            except Exception as exc:
                print(
                    f"Warning: could not open PDF {pdf_path}: {exc}",
                    file=sys.stderr, flush=True,
                )
                return []

            try:
                total_pages = len(doc)

                # Load resume state. completed[page_num] -> list of chunks already done.
                completed = load_vision_checkpoint(
                    checkpoint_path, self.vision_model, self.ocr_model
                )
                checkpoint_lock = threading.Lock()
                redo: set[int] = set()  # pages with a failed or unfinished call

                def persist_checkpoint():
                    """Snapshot ``completed`` to disk (caller holds checkpoint_lock)."""
                    save_vision_checkpoint(
                        checkpoint_path,
                        pdf_path,
                        self.vision_model,
                        self.ocr_model,
                        [{"page_num": p, "chunks": completed[p]} for p in sorted(completed)
                         if p not in redo],
                    )

                page_specs: list[tuple[int, Any, PageProfile]] = []
                for page_num, page in enumerate(doc, start=1):
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    if page_num in completed:
                        # Resumed page — skip fitz analysis too; we already have chunks.
                        continue
                    with self._fitz_lock:
                        profile = self.analyzer.analyze(page)
                    page_specs.append((page_num, page, profile))

                if completed and progress_callback:
                    # Tell the caller about resumed pages so the perf log + UI reflect them.
                    for p in sorted(completed):
                        chunks = completed[p]
                        try:
                            char_count = sum(len(c.get("text", "")) for c in chunks)
                            model_used = chunks[0]["model_used"] if chunks else "skip"
                            page_class = chunks[0].get("page_class", "pure_text") if chunks else "pure_text"
                            progress_callback(p, total_pages, page_class, model_used, char_count)
                        except Exception:
                            pass

                def route_one(spec):
                    page_num, page, profile = spec
                    if cancel_event is not None and cancel_event.is_set():
                        return None
                    chunks = self._route(page, page_num, profile, doc)
                    return page_num, profile, chunks

                def record_page(page_num, profile, chunks):
                    # A call that returned after the watchdog fired: the worker
                    # is abandoned, so it must not write the checkpoint (#181).
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    with self._failures_lock:
                        unfinished = page_num in self._failures
                    with checkpoint_lock:
                        completed[page_num] = chunks
                        if unfinished:  # a resumed run redoes the page (#229)
                            redo.add(page_num)
                        persist_checkpoint()
                    if progress_callback:
                        try:
                            char_count = sum(len(c.get("text", "")) for c in chunks)
                            model_used = chunks[0]["model_used"] if chunks else "skip"
                            page_class = profile.page_class.name.lower()
                            progress_callback(page_num, total_pages, page_class, model_used, char_count)
                        except Exception:
                            pass

                if self.vision_workers <= 1 or len(page_specs) <= 1:
                    for spec in page_specs:
                        result = route_one(spec)
                        if result is None:
                            break
                        p, profile, chunks = result
                        record_page(p, profile, chunks)
                else:
                    with concurrent.futures.ThreadPoolExecutor(
                        max_workers=self.vision_workers,
                        thread_name_prefix="carta-vision",
                    ) as ex:
                        futures = [ex.submit(route_one, s) for s in page_specs]
                        for fut in concurrent.futures.as_completed(futures):
                            result = fut.result()
                            if result is None:
                                continue
                            p, profile, chunks = result
                            record_page(p, profile, chunks)

                return [c for p in sorted(completed) for c in completed[p]]
            finally:
                doc.close()

    def _route(
        self, page: Any, page_num: int, profile: PageProfile, doc: Any
    ) -> list[dict]:
        # vision_routing override modes — checked before auto dispatch.
        # Every mode below gates only on PURE_TEXT, so VECTOR_DRAWING (never
        # equal to PURE_TEXT) automatically falls through with FLATTENED in
        # each mode — it must never hit a PURE_TEXT early-out. Whichever path
        # it takes, pass the real page_class_str through so the *persisted*
        # chunk (and therefore checkpoint-resume progress reporting, which
        # replays from the chunk — not the live profile) also reports
        # "vector_drawing" rather than whatever string that path's other
        # callers hardcode ("structured_text"/"text_with_images"/"flattened").
        is_vector_drawing = profile.page_class is PageClass.VECTOR_DRAWING
        if self.vision_routing == "off":
            # Never call any model; treat every page as text-only
            return []
        if self.vision_routing == "ocr":
            # Every non-PURE_TEXT page goes through OCR only — never call VLM
            if profile.page_class == PageClass.PURE_TEXT:
                return []
            if is_vector_drawing:
                return self._route_structured(page, page_num, page_class_str=profile.page_class.value)
            return self._route_structured(page, page_num)
        if self.vision_routing == "vision":
            # Every non-PURE_TEXT page goes through VLM only — never call OCR
            if profile.page_class == PageClass.PURE_TEXT:
                return []
            if is_vector_drawing:
                return self._route_text_with_images(
                    page, page_num, profile, doc, page_class_str=profile.page_class.value
                )
            return self._route_text_with_images(page, page_num, profile, doc)
        # mode == "auto" (default): original heuristic dispatch
        if profile.page_class == PageClass.PURE_TEXT:
            return []
        if profile.page_class == PageClass.STRUCTURED_TEXT:
            return self._route_structured(page, page_num)
        if profile.page_class == PageClass.TEXT_WITH_IMAGES:
            return self._route_text_with_images(page, page_num, profile, doc)
        # FLATTENED and VECTOR_DRAWING (raster-free, vector-CAD dense — no
        # embedded images, so it never matches TEXT_WITH_IMAGES above) both
        # fall through to the full-page render + OCR->LLaVA fallback path.
        if is_vector_drawing:
            return self._route_flattened(page, page_num, page_class_str=profile.page_class.value)
        return self._route_flattened(page, page_num)

    def _route_structured(
        self, page: Any, page_num: int, page_class_str: str = "structured_text"
    ) -> list[dict]:
        with self._fitz_lock:
            pix = page.get_pixmap(dpi=self.render_dpi)
            png_bytes = pix.tobytes("png")
        try:
            text = self._ask(
                png_bytes, model=self.ocr_model, prompt=GLM_OCR_PROMPT,
                timeout=self.vision_call_timeout,
            )
        except Exception as exc:
            self._warn(
                f"{self.ocr_model} failed for page {page_num}: {exc}"
            )
            self._note_failure(page_num, self.ocr_model, 0, exc)
            return []
        return [self._make_chunk(page_num, 0, text, "glm-ocr", page_class_str)]

    def _route_text_with_images(
        self,
        page: Any,
        page_num: int,
        profile: PageProfile,
        doc: Any,
        page_class_str: str = "text_with_images",
    ) -> list[dict]:
        with self._fitz_lock:
            crops = self._extract_image_crops(page, doc)
            if not crops and self._only_decorative_images(page):
                return []
        chunks = []
        if crops:
            for idx, png_bytes in crops:
                try:
                    text = self._ask(
                        png_bytes, model=self.vision_model, prompt=LLAVA_PROMPT,
                        timeout=self.vision_call_timeout, reuse=True,
                    )
                    chunks.append(
                        self._make_chunk(page_num, idx, text, "llava", page_class_str)
                    )
                except Exception as exc:
                    self._warn(
                        f"{self.vision_model} failed page {page_num} image {idx}: {exc}"
                    )
                    self._note_failure(page_num, self.vision_model, idx, exc)
        else:
            # Caption fallback: likely a vector graphic not listed by get_images()
            with self._fitz_lock:
                pix = page.get_pixmap(dpi=self.render_dpi)
                png_bytes = pix.tobytes("png")
            try:
                text = self._ask(
                    png_bytes, model=self.vision_model, prompt=LLAVA_PROMPT,
                    timeout=self.vision_call_timeout,
                )
                chunks.append(
                    self._make_chunk(page_num, 0, text, "llava", page_class_str)
                )
            except Exception as exc:
                self._warn(
                    f"{self.vision_model} failed for page {page_num}: {exc}"
                )
                self._note_failure(page_num, self.vision_model, 0, exc)
        return chunks

    def _route_flattened(
        self, page: Any, page_num: int, page_class_str: str = "flattened"
    ) -> list[dict]:
        with self._fitz_lock:
            pix = page.get_pixmap(dpi=self.render_dpi)
            png_bytes = pix.tobytes("png")
        try:
            ocr_text = self._ask(
                png_bytes, model=self.ocr_model, prompt=GLM_OCR_PROMPT,
                timeout=self.vision_call_timeout,
            )
        except Exception as exc:
            self._warn(
                f"{self.ocr_model} failed for flattened page {page_num}: {exc}"
            )
            self._note_failure(page_num, self.ocr_model, 0, exc)
            return []
        if len(ocr_text) >= self.flattened_min_yield:
            return [self._make_chunk(page_num, 0, ocr_text, "glm-ocr", page_class_str)]
        # Low yield — page is likely a photo or decorative image, try LLaVA
        self._note_degraded(page_num, 0, ocr_text, self.ocr_model)
        try:
            vision_text = self._ask(
                png_bytes, model=self.vision_model, prompt=LLAVA_PROMPT,
                timeout=self.vision_call_timeout,
            )
            return [self._make_chunk(page_num, 0, vision_text, "llava", page_class_str)]
        except Exception as exc:
            self._warn(
                f"{self.vision_model} fallback failed for flattened page {page_num}: {exc}"
            )
            self._note_failure(page_num, self.vision_model, 0, exc)
            # Return the low-yield OCR result rather than discarding it (as plain
            # text: a degraded result was already recorded above)
            return [self._make_chunk(page_num, 0, str(ocr_text), "glm-ocr", page_class_str)]

    def _deep_tiles(self, page: Any) -> tuple[int, list[tuple]]:
        """``(dpi, tile rectangles)`` of the deep tier for ``page``."""
        dpi = int(self.deep_cfg.get("dpi", 300))
        # Clamp rather than pass through raw config: tile_rects raises on an
        # out-of-range tile_px/overlap (nontermination guard), but a config
        # typo mid-drain should degrade gracefully, not raise and abort the
        # page (the drain's per-page try/except doesn't help against a hang,
        # and aborting on every page for the run's duration is worse than a
        # clamped-but-working tile grid).
        tile_px = max(1, int(self.deep_cfg.get("tile_px", 1280)))
        overlap = min(max(float(self.deep_cfg.get("tile_overlap", 0.15)), 0.0), 0.9)
        with self._fitz_lock:
            r = page.rect
            return dpi, tile_rects(r.x0, r.y0, r.x1, r.y1, dpi, tile_px, overlap)

    def extract_page_deep(
        self,
        page: Any,
        page_num: int,
        cancel_event: Optional[threading.Event] = None,
        on_progress: Optional[Any] = None,
        whole_page_figure: bool = False,
    ) -> list[dict]:
        """High-DPI tiled extraction: transcription + structure prompt per tile.

        All tiles are transcribed before any is described, so the two models are
        not swapped in and out of GPU memory for every tile (#238). With
        ``whole_page_figure`` the page is described once, from one image of the
        whole page, instead of once per tile; that chunk carries no ``tile``.

        ``cancel_event`` (#183): once set, no further tile is rendered and no
        further model call starts; a call in flight stops at its next streamed
        line. The chunks gathered so far are returned and the caller decides
        whether to keep them (the visual drain discards a cancelled page).
        ``on_progress()`` is called after every model call, success or failure,
        so the drain can time a deep page by inactivity rather than by its
        total length (a page can need dozens of tiles).
        """
        import fitz  # lazy

        dpi, tiles = self._deep_tiles(page)
        chunks: list[dict] = []
        pngs: dict[int, bytes] = {}

        def _cancelled() -> bool:
            return cancel_event is not None and cancel_event.is_set()

        def _render(what: str, skip_blank: bool = False, **kwargs) -> Optional[bytes]:
            try:
                with self._fitz_lock:
                    pix = page.get_pixmap(**kwargs)
                    if skip_blank and _is_one_colour(pix):
                        return None  # nothing to read; OCR would answer with its prompt (#240)
                    return pix.tobytes("png")
            except Exception as exc:  # a failed render degrades, never aborts
                self._warn(f"deep render failed page {page_num} {what}: {exc}")
                return None

        def _extract(png: bytes, index: int, what: str, extraction: str, model: str,
                     prompt: str, tile: Optional[int]) -> None:
            try:
                text = self._ask(
                    png, model=model, prompt=prompt,
                    timeout=self.vision_call_timeout,
                    cancel_event=cancel_event,
                )
            except Exception as exc:  # a failed call degrades, never aborts
                if on_progress is not None:
                    on_progress()
                if not _cancelled():
                    self._warn(f"deep {extraction} failed page {page_num} {what}: {exc}")
                    self._note_failure(page_num, model, index, exc)
                return
            if on_progress is not None:
                on_progress()
            if not text.strip():
                return
            ch = self._make_chunk(page_num, index, text, model, "deep_scan")
            if tile is not None:
                ch["tile"] = tile
            ch["extraction"] = extraction
            chunks.append(ch)

        for t_idx, rect in enumerate(tiles):
            if _cancelled():
                return chunks
            png = _render(f"tile {t_idx}", skip_blank=True, dpi=dpi, clip=fitz.Rect(*rect))
            if png is None:  # failed, or an empty part of the page
                continue
            if not whole_page_figure:
                pngs[t_idx] = png
            _extract(png, t_idx, f"tile {t_idx}", "transcription", self.ocr_model,
                     GLM_OCR_PROMPT, t_idx)
        if whole_page_figure and not _cancelled():
            zoom = WHOLE_PAGE_FIGURE_PX / max(page.rect.width, page.rect.height)
            png = _render("whole page", matrix=fitz.Matrix(zoom, zoom))
            if png is not None:
                _extract(png, len(tiles), "whole page", "structure", self.vision_model,
                         DEEP_STRUCTURE_PROMPT, None)
        for t_idx, png in pngs.items():
            if _cancelled():
                break
            _extract(png, t_idx, f"tile {t_idx}", "structure", self.vision_model,
                     DEEP_STRUCTURE_PROMPT, t_idx)
        return chunks

    def _extract_image_crops(self, page: Any, doc: Any) -> list[tuple[int, bytes]]:
        """Return (image_index, png_bytes) for embedded images.

        Sorted by bounding box area descending, capped at max_images_per_page.
        Decorative images (``DECORATIVE_IMAGE_PX``) are left out; failed
        extractions are skipped with a warning.
        """
        images = [img for img in page.get_images() if not _is_decorative(img)]
        if not images:
            return []

        items: list[tuple[float, int, int]] = []
        for idx, img in enumerate(page.get_images()):
            if _is_decorative(img):
                continue
            xref = img[0]
            area = 0.0
            try:
                rects = page.get_image_rects(xref)
                if rects:
                    r = rects[0]
                    area = abs(r.width * r.height)
            except Exception:
                pass
            items.append((area, xref, idx))

        items.sort(key=lambda x: x[0], reverse=True)
        items = items[: self.max_images_per_page]

        crops: list[tuple[int, bytes]] = []
        for _, xref, idx in items:
            try:
                pix = fitz.Pixmap(doc, xref)
                if pix.colorspace not in (fitz.csRGB, fitz.csGRAY):
                    pix = fitz.Pixmap(fitz.csRGB, pix)
                crops.append((idx, pix.tobytes("png")))
            except Exception as exc:
                self._warn(
                    f"could not extract image xref={xref}: {exc}"
                )
        return crops

    def _only_decorative_images(self, page: Any) -> bool:
        """Whether the page has images, all decorative, that together cover little of it."""
        images = list(page.get_images())
        if not images or not all(_is_decorative(img) for img in images):
            return False
        covered = 0.0
        for img in images:
            try:
                covered += sum(abs(r.width * r.height) for r in page.get_image_rects(img[0]))
            except Exception:
                pass
        return covered < _STRIPS_MIN_PAGE_SHARE * abs(page.rect.width * page.rect.height)

    def _make_chunk(
        self,
        page_num: int,
        image_index: int,
        text: str,
        model_used: str,
        page_class_str: str,
    ) -> dict:
        self._note_degraded(page_num, image_index, text, model_used)
        return {
            "doc_type": "image_description",
            "page_num": page_num,
            "image_index": image_index,
            "text": text,
            "model_used": model_used,
            "page_class": page_class_str,
            "content_type": page_class_str,  # consumed by file_embed._build_vision_metadata
        }

    def _warn(self, message: str) -> None:
        """Print a warning, except in a run whose replay will print it again (#238)."""
        if not self.quiet:
            print(f"Warning: {message}", file=sys.stderr, flush=True)

    def _ask(self, png_bytes: bytes, model: str, prompt: str, reuse: bool = False,
             **kwargs) -> str:
        """One model call, answered from ``answers`` when it was already made (#238).

        A failed call is remembered too: the replay must fail the same way rather
        than call a model that is no longer loaded.

        With ``reuse`` a finished answer is also kept for identical images on
        later pages. Carta's own instructions are removed from every answer (#240).
        """
        key = None
        if reuse or self.answers is not None:
            key = (model, prompt, hashlib.sha256(png_bytes).digest())
        if reuse and key in self._image_answers:
            return self._image_answers[key]
        if self.answers is not None:
            if key in self.answers:
                found = self.answers[key]
                if isinstance(found, Exception):
                    raise found
                return found
            if self.only_model is not None and model != self.only_model:
                raise ModelDeferred(model)
        started = time.monotonic()
        try:
            answer = _without_echo(
                self._call_ollama_vision(png_bytes, model=model, prompt=prompt, **kwargs), prompt)
        except Exception as exc:
            answer = exc
        with self._failures_lock:
            stats = self.call_stats.setdefault(model, [0, 0.0])
            stats[0] += 1
            stats[1] += time.monotonic() - started
        if self.answers is not None:
            self.answers[key] = answer
        if reuse and not isinstance(answer, Exception) and not getattr(answer, "problem", None):
            self._image_answers[key] = answer
        if isinstance(answer, Exception):
            raise answer
        return answer

    def planned_calls(self, page: Any, deep: bool = False) -> dict[str, int]:
        """``{model: calls}`` the visual drain expects to make for ``page`` (#238).

        A flattened page counts as one OCR call; it needs the figure model as well
        only if that call finds almost no text.
        """
        cls = self.analyzer.analyze(page).page_class
        drawing = cls is PageClass.VECTOR_DRAWING
        if deep or drawing:
            tiles = len(self._deep_tiles(page)[1])
            plan = [(self.ocr_model, tiles), (self.vision_model, tiles if deep else 1)]
        elif self.vision_routing == "off" or cls is PageClass.PURE_TEXT:
            plan = []
        elif self.vision_routing != "ocr" and (
                self.vision_routing == "vision" or cls is PageClass.TEXT_WITH_IMAGES):
            images = sum(not _is_decorative(img) for img in page.get_images())
            if images or not self._only_decorative_images(page):
                plan = [(self.vision_model, max(1, min(images, self.max_images_per_page)))]
            else:
                plan = []
        else:
            plan = [(self.ocr_model, 1)]
        out: dict[str, int] = {}
        for model, n in plan:
            out[model] = out.get(model, 0) + n
        return out

    def _note_failure(self, page_num: int, model: str, image_index: int, exc: Exception) -> None:
        """Remember a failed OCR/vision call for ``page_num`` (#148)."""
        rec = {"model": model, "image_index": int(image_index), "error": str(exc)[:300]}
        with self._failures_lock:
            self._failures.setdefault(int(page_num), []).append(rec)

    def _note_degraded(self, page_num: int, image_index: int, text: str, model: str) -> None:
        """Record a call whose text is kept although it did not finish (#229)."""
        problem = getattr(text, "problem", None)
        if not problem:
            return
        rec = {"model": getattr(text, "model", "") or model, "image_index": int(image_index),
               "error": getattr(text, "detail", "")[:300], "degraded": problem}
        with self._failures_lock:
            self._failures.setdefault(int(page_num), []).append(rec)

    def pop_failures(self, page_num: int) -> list[dict]:
        """Return and forget the failed calls recorded for ``page_num``."""
        with self._failures_lock:
            return self._failures.pop(int(page_num), [])

    def failed_pages(self) -> dict[int, list[dict]]:
        """Every page with a failed or unfinished call, and its records."""
        with self._failures_lock:
            return {p: list(recs) for p, recs in sorted(self._failures.items())}

    def _call_ollama_vision(
        self,
        image_png_bytes: bytes,
        model: str,
        prompt: str,
        timeout: int = 300,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        """Call Ollama vision API using streaming to avoid response-length timeouts.

        With stream=True, the timeout applies per-read rather than per-complete-response,
        so dense tables that generate thousands of tokens don't hit the configured timeout wall.
        The flip side is that a runaway generation never times out on its own:
        a set ``cancel_event`` ends the call at the next streamed line (#183), and
        ``read_stream`` stops it at the output cap, the total time limit or a
        visible repetition. The returned text then carries a ``problem`` (#229).
        """
        if cancel_event is None:
            cancel_event = self.cancel_event
        b64 = base64.b64encode(image_png_bytes).decode("utf-8")
        # Context-manage the streamed response: iter_lines breaks early on the
        # first done:true line, leaving the body undrained — without an explicit
        # close urllib3 will not return the connection to the pool, leaking a
        # socket per page over a long visual drain.
        with backend.ollama(
            "post", self.ollama_url, "/api/generate",
            json=vision_request_body(model, prompt, b64, stream=True, num_ctx=self.num_ctx,
                                     max_tokens=self.max_tokens),
            timeout=timeout,
            stream=True,
        ) as resp:
            if resp.status_code != 200:
                raise RuntimeError(
                    f"Ollama returned {resp.status_code}: {resp.text[:200]}"
                )
            return read_stream(resp.iter_lines(), model=model, cancel_event=cancel_event,
                               max_seconds=self.call_max_s)


def extract_image_descriptions_intelligent(
    pdf_path: Path,
    cfg: dict,
    progress_callback: Optional[Any] = None,
    cancel_event: Optional[threading.Event] = None,
    checkpoint_path: Optional[Path] = None,
    failures: Optional[dict] = None,
) -> list[dict]:
    """Extract image descriptions from PDF using smart page routing.

    Drop-in replacement for the previous DualExtractionRouter-based function.
    PURE_TEXT pages produce zero Ollama calls.

    Args:
        pdf_path: Path to PDF file.
        cfg: Carta config dict.
        progress_callback: Optional callback(page_num, total_pages, page_class, model_used, char_count).
                           page_class: "pure_text"|"structured_text"|"text_with_images"|"flattened"|"vector_drawing"
                           model_used: "skip" for PURE_TEXT, otherwise the model name (e.g. "glm-ocr", "llava")
                           char_count: total chars extracted for this page; 0 for skipped pages.
        cancel_event: Optional threading.Event; if set, stops page iteration early.
        checkpoint_path: Optional path for per-page resume state (see SmartRouter.extract_pdf).
        failures: Optional dict, filled with ``{page: [record]}`` for the calls that
                  failed or did not finish (#229), as SmartRouter.pop_failures gives them.

    Returns:
        List of dicts with keys: doc_type, page_num, image_index, text,
        model_used, page_class.
    """
    router = SmartRouter(cfg)
    chunks = router.extract_pdf(
        pdf_path,
        progress_callback=progress_callback,
        cancel_event=cancel_event,
        checkpoint_path=checkpoint_path,
    )
    if failures is not None:
        failures.update(router.failed_pages())
    return chunks
