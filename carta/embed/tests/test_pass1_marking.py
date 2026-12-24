from carta.vision.classifier import PageClass
import carta.embed.file_embed
from carta.embed.visual_queue import VISUAL_PENDING_KEY


def test_mark_collects_image_heavy_pages_when_enabled():
    cfg = {"embed": {"two_pass_visual": True}}
    page_classes = [PageClass.PURE_TEXT, PageClass.TEXT_WITH_IMAGES,
                    PageClass.STRUCTURED_TEXT, PageClass.FLATTENED]
    updates = carta.embed.file_embed._mark_or_collect_visual_pages(page_classes, cfg)
    assert updates[VISUAL_PENDING_KEY] == [2, 4]  # 1-indexed image-heavy pages


def test_mark_noop_when_disabled():
    cfg = {"embed": {"two_pass_visual": False}}
    page_classes = [PageClass.TEXT_WITH_IMAGES, PageClass.FLATTENED]
    assert carta.embed.file_embed._mark_or_collect_visual_pages(page_classes, cfg) == {}


def test_mark_noop_when_no_image_heavy_pages():
    cfg = {"embed": {"two_pass_visual": True}}
    page_classes = [PageClass.PURE_TEXT, PageClass.STRUCTURED_TEXT]
    assert carta.embed.file_embed._mark_or_collect_visual_pages(page_classes, cfg) == {}


# VECTOR_DRAWING (vector-CAD pages) is image-heavy too — it must be queued for
# the OCR/vision drain just like TEXT_WITH_IMAGES/FLATTENED (Task 5).

def test_vector_drawing_is_in_image_heavy_set():
    assert PageClass.VECTOR_DRAWING in carta.embed.file_embed._IMAGE_HEAVY


def test_mark_collects_vector_drawing_pages():
    cfg = {"embed": {"two_pass_visual": True}}
    page_classes = [PageClass.PURE_TEXT, PageClass.VECTOR_DRAWING, PageClass.STRUCTURED_TEXT]
    updates = carta.embed.file_embed._mark_or_collect_visual_pages(page_classes, cfg)
    assert updates[VISUAL_PENDING_KEY] == [2]


# Queue-side scope: colpali_scoped_paths must NOT gate queueing (spec Component 1).
# Queueing/OCR drain covers every file regardless of scope; only the ColPali embed
# step inside _visual_embed_one_page honors colpali_scoped_paths. The old behavior
# (queueing gated on scope) silently left out-of-scope PDFs with zero visual
# coverage — the 2026-07 dark-corpus incident.

_SCOPED_CFG = {
    "embed": {
        "two_pass_visual": True,
        "colpali_scoped_paths": ["docs/reference/datasheets/"],
    }
}


def test_mark_queues_out_of_scope_source_when_scopes_set():
    """Out-of-scope sources are still queued for the OCR/vision drain — only the
    ColPali embed step (at drain time) respects colpali_scoped_paths."""
    page_classes = [PageClass.TEXT_WITH_IMAGES, PageClass.FLATTENED]
    updates = carta.embed.file_embed._mark_or_collect_visual_pages(
        page_classes, _SCOPED_CFG, "docs/reference/patents/US123.pdf"
    )
    assert updates[VISUAL_PENDING_KEY] == [1, 2]


def test_mark_queues_in_scope_source_when_scopes_set():
    page_classes = [PageClass.TEXT_WITH_IMAGES, PageClass.FLATTENED]
    updates = carta.embed.file_embed._mark_or_collect_visual_pages(
        page_classes, _SCOPED_CFG, "docs/reference/datasheets/part.pdf"
    )
    assert updates[VISUAL_PENDING_KEY] == [1, 2]


def test_mark_no_scopes_queues_regardless_of_path():
    """Empty/absent colpali_scoped_paths = no restriction (backward compatible)."""
    cfg = {"embed": {"two_pass_visual": True}}
    page_classes = [PageClass.TEXT_WITH_IMAGES]
    updates = carta.embed.file_embed._mark_or_collect_visual_pages(
        page_classes, cfg, "anywhere/patents/US999.pdf"
    )
    assert updates[VISUAL_PENDING_KEY] == [1]
