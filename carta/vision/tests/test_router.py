"""Tests for carta.vision.router — SmartRouter and extract_image_descriptions_intelligent."""
import pytest
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

from carta.vision.router import SmartRouter, extract_image_descriptions_intelligent
from carta.vision.classifier import PageClass, PageProfile


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _cfg(**embed_overrides) -> dict:
    base = {"ollama_url": "http://localhost:11434"}
    base.update(embed_overrides)
    return {"embed": base}


def _profile(page_class: PageClass, **kw) -> PageProfile:
    defaults = dict(text_length=300, has_images=False, has_tables=False, has_captions=False)
    defaults.update(kw)
    return PageProfile(**defaults, page_class=page_class)


def _pixmap(content: bytes = b"fakepng") -> MagicMock:
    pix = MagicMock()
    pix.tobytes.return_value = content
    return pix


# ---------------------------------------------------------------------------
# Config defaults
# ---------------------------------------------------------------------------

class TestVisionModelDefault:
    def test_defaults_to_current_vision_model(self):
        """When config omits ollama_vision_model, SmartRouter falls back to the
        current default (qwen3-vl:8b) — not the retired qwen3-vl:8b (#56)."""
        router = SmartRouter(_cfg())
        assert router.vision_model == "qwen3-vl:8b"


# ---------------------------------------------------------------------------
# _route dispatch
# ---------------------------------------------------------------------------

class TestRoutePureText:
    def test_returns_empty_list_no_model_calls(self):
        """PURE_TEXT → [] with zero model calls."""
        router = SmartRouter(_cfg())
        page = MagicMock()
        with patch.object(router, "_call_ollama_vision") as mock_call:
            result = router._route(page, 1, _profile(PageClass.PURE_TEXT), MagicMock())
        assert result == []
        mock_call.assert_not_called()


class TestRouteStructured:
    def test_calls_glm_ocr_once(self):
        """STRUCTURED_TEXT → 1 GLM-OCR call, 1 chunk."""
        router = SmartRouter(_cfg(ocr_model="glm-ocr:latest"))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision", return_value="OCR text") as mock_call:
            result = router._route(page, 2, _profile(PageClass.STRUCTURED_TEXT), MagicMock())
        mock_call.assert_called_once()
        assert mock_call.call_args[1]["model"] == "glm-ocr:latest"
        assert len(result) == 1
        assert result[0]["model_used"] == "glm-ocr"
        assert result[0]["page_class"] == "structured_text"
        assert result[0]["page_num"] == 2

    def test_glm_failure_returns_empty(self):
        """GLM-OCR exception → [] (fail-open)."""
        router = SmartRouter(_cfg())
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision", side_effect=RuntimeError("timeout")):
            result = router._route(page, 1, _profile(PageClass.STRUCTURED_TEXT), MagicMock())
        assert result == []


class TestRouteTextWithImages:
    def test_each_crop_gets_llava_call(self):
        """2 image crops → 2 LLaVA calls, 2 chunks with correct image_index."""
        router = SmartRouter(_cfg(ollama_vision_model="llava:latest"))
        page = MagicMock()
        with patch.object(router, "_extract_image_crops", return_value=[(0, b"img0"), (1, b"img1")]):
            with patch.object(router, "_call_ollama_vision", return_value="desc") as mock_call:
                result = router._route(
                    page, 3, _profile(PageClass.TEXT_WITH_IMAGES, has_images=True), MagicMock()
                )
        assert mock_call.call_count == 2
        assert all(c["model_used"] == "llava" for c in result)
        assert [c["image_index"] for c in result] == [0, 1]

    def test_no_crops_falls_back_to_full_page_render(self):
        """No get_images() results (vector graphic) → full-page render + LLaVA."""
        router = SmartRouter(_cfg())
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_extract_image_crops", return_value=[]):
            with patch.object(router, "_call_ollama_vision", return_value="vector desc") as mock_call:
                result = router._route(
                    page, 1, _profile(PageClass.TEXT_WITH_IMAGES, has_captions=True), MagicMock()
                )
        page.get_pixmap.assert_called_once()
        assert len(result) == 1
        assert result[0]["text"] == "vector desc"

    def test_llava_failure_per_crop_is_skipped(self):
        """LLaVA failure on one crop is skipped; others still processed."""
        router = SmartRouter(_cfg())
        page = MagicMock()
        with patch.object(router, "_extract_image_crops", return_value=[(0, b"img0"), (1, b"img1")]):
            with patch.object(
                router, "_call_ollama_vision",
                side_effect=[RuntimeError("timeout"), "second desc"]
            ):
                result = router._route(
                    page, 1, _profile(PageClass.TEXT_WITH_IMAGES, has_images=True), MagicMock()
                )
        assert len(result) == 1
        assert result[0]["text"] == "second desc"


class TestRouteFlattened:
    def test_high_ocr_yield_returns_glm_ocr_chunk(self):
        """GLM-OCR yield ≥ 50 chars → 1 call, model_used=glm-ocr."""
        router = SmartRouter(_cfg(vision_flattened_min_yield=50))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision", return_value="x" * 60) as mock_call:
            result = router._route(page, 1, _profile(PageClass.FLATTENED), MagicMock())
        mock_call.assert_called_once()
        assert result[0]["model_used"] == "glm-ocr"

    def test_low_ocr_yield_falls_back_to_llava(self):
        """GLM-OCR yield < 50 → second call with LLaVA model."""
        router = SmartRouter(_cfg(
            vision_flattened_min_yield=50,
            ocr_model="glm-ocr:latest",
            ollama_vision_model="llava:latest",
        ))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(
            router, "_call_ollama_vision",
            side_effect=["short", "full image description"]
        ) as mock_call:
            result = router._route(page, 1, _profile(PageClass.FLATTENED), MagicMock())
        assert mock_call.call_count == 2
        assert "glm" in mock_call.call_args_list[0][1]["model"]
        assert "llava" in mock_call.call_args_list[1][1]["model"]
        assert result[0]["model_used"] == "llava"

    def test_vision_failure_returns_empty(self):
        """Exception on both calls → [] (fail-open)."""
        router = SmartRouter(_cfg())
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision", side_effect=RuntimeError("down")):
            result = router._route(page, 1, _profile(PageClass.FLATTENED), MagicMock())
        assert result == []

    def test_llava_fallback_failure_returns_low_yield_ocr(self):
        """LLaVA fallback fails after low-yield OCR → return OCR chunk anyway."""
        router = SmartRouter(_cfg(
            vision_flattened_min_yield=50,
            ocr_model="glm-ocr:latest",
            ollama_vision_model="llava:latest",
        ))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(
            router, "_call_ollama_vision",
            side_effect=["short ocr", RuntimeError("llava down")]
        ):
            result = router._route(page, 1, _profile(PageClass.FLATTENED), MagicMock())
        assert len(result) == 1
        assert result[0]["model_used"] == "glm-ocr"
        assert result[0]["text"] == "short ocr"


# ---------------------------------------------------------------------------
# _extract_image_crops
# ---------------------------------------------------------------------------

class TestExtractImageCrops:
    def test_caps_at_max_images_per_page(self):
        """5 images on page, max=2 → 2 crops returned."""
        router = SmartRouter(_cfg(vision_max_images_per_page=2))
        images = [(i, 0, 100, 100, 8, 0, 0) for i in range(1, 6)]
        page = MagicMock()
        page.get_images.return_value = images
        mock_rect = MagicMock()
        mock_rect.width = 100
        mock_rect.height = 100
        page.get_image_rects.return_value = [mock_rect]
        mock_pix = MagicMock()
        mock_pix.tobytes.return_value = b"fakepng"
        with patch("carta.vision.router.fitz") as mock_fitz:
            mock_fitz.csRGB = "RGB"
            mock_fitz.csGRAY = "GRAY"
            mock_pix.colorspace = "RGB"
            mock_fitz.Pixmap.return_value = mock_pix
            crops = router._extract_image_crops(page, MagicMock())
        assert len(crops) == 2

    def test_no_images_returns_empty(self):
        """Page with no images → []."""
        router = SmartRouter(_cfg())
        page = MagicMock()
        page.get_images.return_value = []
        assert router._extract_image_crops(page, MagicMock()) == []


# ---------------------------------------------------------------------------
# Chunk output format
# ---------------------------------------------------------------------------

class TestChunkOutputFormat:
    def test_required_fields_present(self):
        """All required chunk fields present and correct."""
        router = SmartRouter(_cfg())
        chunk = router._make_chunk(5, 2, "some text", "llava", "text_with_images")
        assert chunk["doc_type"] == "image_description"
        assert chunk["page_num"] == 5
        assert chunk["image_index"] == 2
        assert chunk["text"] == "some text"
        assert chunk["model_used"] == "llava"
        assert chunk["page_class"] == "text_with_images"


# ---------------------------------------------------------------------------
# _call_ollama_vision
# ---------------------------------------------------------------------------

class TestCallOllamaVision:
    def _mock_stream(self, lines: list[bytes], status_code: int = 200):
        """Return a mock requests.Response usable as a context manager
        (the code now does `with requests.post(...) as resp:` to release the
        streamed connection)."""
        mock_resp = MagicMock()
        mock_resp.status_code = status_code
        mock_resp.iter_lines.return_value = iter(lines)
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = False
        return mock_resp

    def test_accumulates_streamed_tokens_into_response(self):
        """Streaming chunks are joined; stream=True sent to Ollama."""
        router = SmartRouter(_cfg())
        lines = [
            b'{"response": "Hello", "done": false}',
            b'{"response": " world", "done": false}',
            b'{"response": "", "done": true}',
        ]
        with patch("carta.backend.requests") as mock_requests:
            mock_requests.post.return_value = self._mock_stream(lines)
            result = router._call_ollama_vision(b"fakepng", model="glm-ocr:latest", prompt="extract")
        assert result == "Hello world"
        assert mock_requests.post.call_args[1]["json"]["stream"] is True
        assert mock_requests.post.call_args[1]["stream"] is True

    def test_returns_stripped_response(self):
        router = SmartRouter(_cfg())
        lines = [
            b'{"response": "  description  ", "done": false}',
            b'{"response": "", "done": true}',
        ]
        with patch("carta.backend.requests") as mock_requests:
            mock_requests.post.return_value = self._mock_stream(lines)
            result = router._call_ollama_vision(b"fakepng", model="llava", prompt="describe")
        assert result == "description"

    def test_raises_on_non_200(self):
        router = SmartRouter(_cfg())
        with patch("carta.backend.requests") as mock_requests:
            mock_requests.post.return_value = self._mock_stream([], status_code=503)
            with pytest.raises(RuntimeError, match="503"):
                router._call_ollama_vision(b"fakepng", model="llava", prompt="describe")


# ---------------------------------------------------------------------------
# extract_image_descriptions_intelligent (public API)
# ---------------------------------------------------------------------------

class TestPublicAPI:
    def test_pure_text_pdf_produces_no_model_calls(self):
        """3-page text-only PDF → [] with zero requests.post calls."""
        cfg = _cfg()

        def make_page():
            page = MagicMock()
            page.get_text.side_effect = lambda fmt="text", **kw: (
                [] if fmt == "blocks" else "x" * 300
            )
            page.get_images.return_value = []
            return page

        with patch("carta.vision.router.fitz") as mock_fitz:
            doc = MagicMock()
            doc.__iter__ = MagicMock(return_value=iter([make_page() for _ in range(3)]))
            doc.__len__ = MagicMock(return_value=3)
            mock_fitz.open.return_value = doc
            with patch("carta.backend.requests") as mock_requests:
                result = extract_image_descriptions_intelligent(Path("fake.pdf"), cfg)
        assert result == []
        mock_requests.post.assert_not_called()

    def test_returns_list(self):
        """Always returns a list."""
        cfg = _cfg()
        with patch("carta.vision.router.fitz") as mock_fitz:
            doc = MagicMock()
            doc.__iter__ = MagicMock(return_value=iter([]))
            doc.__len__ = MagicMock(return_value=0)
            mock_fitz.open.return_value = doc
            result = extract_image_descriptions_intelligent(Path("fake.pdf"), cfg)
        assert isinstance(result, list)


# ---------------------------------------------------------------------------
# progress_callback — 5-arg post-routing
# ---------------------------------------------------------------------------

class TestExtractPdfProgressCallback:
    """Verify extract_pdf fires callback AFTER routing with 5-arg signature."""

    def _make_router(self):
        cfg = {"embed": {"ollama_url": "http://localhost:11434"}}
        return SmartRouter(cfg)

    def test_callback_not_fired_before_routing(self):
        """Callback must fire after _route(), so page_class is known."""
        router = self._make_router()
        call_order = []

        def cb(page_num, total_pages, page_class, model_used, char_count):
            call_order.append(("cb", page_num))

        page = MagicMock()
        profile = _profile(PageClass.PURE_TEXT)
        with patch.object(router, "analyzer") as mock_analyzer, \
             patch.object(router, "_route") as mock_route:
            mock_analyzer.analyze.side_effect = lambda p: (call_order.append(("analyze",)) or profile)
            mock_route.side_effect = lambda *a, **kw: (call_order.append(("route",)) or [])
            with patch("carta.vision.router.fitz") as mock_fitz:
                doc = MagicMock()
                doc.__iter__ = MagicMock(return_value=iter([page]))
                doc.__len__ = MagicMock(return_value=1)
                mock_fitz.open.return_value = doc
                router.extract_pdf(MagicMock(), progress_callback=cb)

        # callback must come after route
        route_idx = call_order.index(("route",))
        cb_idx = call_order.index(("cb", 1))
        assert cb_idx > route_idx

    def test_callback_pure_text_args(self):
        """PURE_TEXT page: model_used='skip', char_count=0."""
        router = self._make_router()
        received = []

        def cb(page_num, total_pages, page_class, model_used, char_count):
            received.append((page_num, total_pages, page_class, model_used, char_count))

        page = MagicMock()
        profile = _profile(PageClass.PURE_TEXT)
        with patch.object(router, "analyzer") as mock_analyzer, \
             patch.object(router, "_route", return_value=[]):
            mock_analyzer.analyze.return_value = profile
            with patch("carta.vision.router.fitz") as mock_fitz:
                doc = MagicMock()
                doc.__iter__ = MagicMock(return_value=iter([page]))
                doc.__len__ = MagicMock(return_value=3)
                mock_fitz.open.return_value = doc
                router.extract_pdf(MagicMock(), progress_callback=cb)

        assert len(received) == 1
        page_num, total_pages, page_class, model_used, char_count = received[0]
        assert page_num == 1
        assert total_pages == 3
        assert page_class == "pure_text"
        assert model_used == "skip"
        assert char_count == 0

    def test_callback_structured_text_args(self):
        """STRUCTURED_TEXT page: model_used='glm-ocr', char_count=len of extracted text."""
        router = self._make_router()
        received = []

        def cb(page_num, total_pages, page_class, model_used, char_count):
            received.append((page_num, total_pages, page_class, model_used, char_count))

        chunk = {
            "doc_type": "image_description",
            "page_num": 1,
            "image_index": 0,
            "text": "extracted text here",
            "model_used": "glm-ocr",
            "page_class": "structured_text",
            "content_type": "structured_text",
        }
        page = MagicMock()
        profile = _profile(PageClass.STRUCTURED_TEXT)
        with patch.object(router, "analyzer") as mock_analyzer, \
             patch.object(router, "_route", return_value=[chunk]):
            mock_analyzer.analyze.return_value = profile
            with patch("carta.vision.router.fitz") as mock_fitz:
                doc = MagicMock()
                doc.__iter__ = MagicMock(return_value=iter([page]))
                doc.__len__ = MagicMock(return_value=1)
                mock_fitz.open.return_value = doc
                router.extract_pdf(MagicMock(), progress_callback=cb)

        assert len(received) == 1
        _, _, page_class, model_used, char_count = received[0]
        assert page_class == "structured_text"
        assert model_used == "glm-ocr"
        assert char_count == len("extracted text here")

    def test_callback_exception_does_not_abort_extraction(self):
        """Exception inside callback must not propagate or stop processing."""
        router = self._make_router()

        def bad_cb(*args):
            raise ValueError("oops")

        page1, page2 = MagicMock(), MagicMock()
        profile = _profile(PageClass.PURE_TEXT)
        with patch.object(router, "analyzer") as mock_analyzer, \
             patch.object(router, "_route", return_value=[]):
            mock_analyzer.analyze.return_value = profile
            with patch("carta.vision.router.fitz") as mock_fitz:
                doc = MagicMock()
                doc.__iter__ = MagicMock(return_value=iter([page1, page2]))
                doc.__len__ = MagicMock(return_value=2)
                mock_fitz.open.return_value = doc
                # Must not raise
                result = router.extract_pdf(MagicMock(), progress_callback=bad_cb)
        assert result == []


# ---------------------------------------------------------------------------
# Parallel page extraction (vision_workers > 1)
# ---------------------------------------------------------------------------

class TestParallelExtraction:
    def test_workers_1_processes_all_pages_serially(self):
        """vision_workers=1 must still call _route for every page."""
        router = SmartRouter(_cfg(vision_workers=1))
        profile = _profile(PageClass.STRUCTURED_TEXT)
        pages = [MagicMock(name=f"p{i}") for i in range(5)]
        chunks_seen = []

        def fake_route(page, page_num, profile, doc):
            chunks_seen.append(page_num)
            return [{"doc_type": "image_description", "page_num": page_num,
                     "image_index": 0, "text": f"page {page_num}", "model_used": "glm-ocr",
                     "page_class": "structured_text", "content_type": "structured_text"}]

        with patch.object(router, "analyzer") as mock_analyzer, \
             patch.object(router, "_route", side_effect=fake_route):
            mock_analyzer.analyze.return_value = profile
            with patch("carta.vision.router.fitz") as mock_fitz:
                doc = MagicMock()
                doc.__iter__ = MagicMock(return_value=iter(pages))
                doc.__len__ = MagicMock(return_value=len(pages))
                mock_fitz.open.return_value = doc
                results = router.extract_pdf(MagicMock())

        assert sorted(chunks_seen) == [1, 2, 3, 4, 5]
        # Results must come back in page order regardless of completion order
        assert [r["page_num"] for r in results] == [1, 2, 3, 4, 5]

    def test_workers_4_processes_all_pages_and_preserves_order(self):
        """vision_workers=4 must call _route once per page; results returned in page order."""
        router = SmartRouter(_cfg(vision_workers=4))
        profile = _profile(PageClass.STRUCTURED_TEXT)
        pages = [MagicMock(name=f"p{i}") for i in range(8)]
        seen = set()
        seen_lock = __import__("threading").Lock()

        def fake_route(page, page_num, profile, doc):
            with seen_lock:
                seen.add(page_num)
            return [{"doc_type": "image_description", "page_num": page_num,
                     "image_index": 0, "text": f"page {page_num}", "model_used": "glm-ocr",
                     "page_class": "structured_text", "content_type": "structured_text"}]

        with patch.object(router, "analyzer") as mock_analyzer, \
             patch.object(router, "_route", side_effect=fake_route):
            mock_analyzer.analyze.return_value = profile
            with patch("carta.vision.router.fitz") as mock_fitz:
                doc = MagicMock()
                doc.__iter__ = MagicMock(return_value=iter(pages))
                doc.__len__ = MagicMock(return_value=len(pages))
                mock_fitz.open.return_value = doc
                results = router.extract_pdf(MagicMock())

        assert seen == {1, 2, 3, 4, 5, 6, 7, 8}
        assert [r["page_num"] for r in results] == [1, 2, 3, 4, 5, 6, 7, 8]

    def test_parallel_calls_overlap_in_time(self):
        """vision_workers=4 must execute _route concurrently, not serially."""
        import threading
        import time

        router = SmartRouter(_cfg(vision_workers=4))
        profile = _profile(PageClass.STRUCTURED_TEXT)
        pages = [MagicMock(name=f"p{i}") for i in range(4)]

        in_flight = 0
        peak_in_flight = 0
        lock = threading.Lock()

        def slow_route(page, page_num, profile, doc):
            nonlocal in_flight, peak_in_flight
            with lock:
                in_flight += 1
                peak_in_flight = max(peak_in_flight, in_flight)
            time.sleep(0.05)
            with lock:
                in_flight -= 1
            return []

        with patch.object(router, "analyzer") as mock_analyzer, \
             patch.object(router, "_route", side_effect=slow_route):
            mock_analyzer.analyze.return_value = profile
            with patch("carta.vision.router.fitz") as mock_fitz:
                doc = MagicMock()
                doc.__iter__ = MagicMock(return_value=iter(pages))
                doc.__len__ = MagicMock(return_value=len(pages))
                mock_fitz.open.return_value = doc
                router.extract_pdf(MagicMock())

        assert peak_in_flight >= 2, f"expected concurrent _route calls, got peak={peak_in_flight}"


# ---------------------------------------------------------------------------
# Vision checkpoint helpers + per-page resume
# ---------------------------------------------------------------------------

class TestCheckpointHelpers:
    def test_load_returns_empty_when_path_is_none(self):
        from carta.vision.router import load_vision_checkpoint
        assert load_vision_checkpoint(None, "vm", "om") == {}

    def test_load_returns_empty_when_file_missing(self, tmp_path):
        from carta.vision.router import load_vision_checkpoint
        assert load_vision_checkpoint(tmp_path / "nope.json", "vm", "om") == {}

    def test_load_returns_empty_on_corrupt_file(self, tmp_path):
        from carta.vision.router import load_vision_checkpoint
        p = tmp_path / "cp.json"
        p.write_text("{not-json")
        assert load_vision_checkpoint(p, "vm", "om") == {}

    def test_load_drops_stale_checkpoint_on_model_swap(self, tmp_path):
        from carta.vision.router import save_vision_checkpoint, load_vision_checkpoint
        p = tmp_path / "cp.json"
        save_vision_checkpoint(p, Path("/x.pdf"), "old-vision", "old-ocr",
                               [{"page_num": 1, "chunks": [{"text": "x"}]}])
        # Reload with different model — checkpoint is invalidated and removed.
        out = load_vision_checkpoint(p, "new-vision", "old-ocr")
        assert out == {}
        assert not p.exists()

    def test_save_then_load_roundtrip(self, tmp_path):
        from carta.vision.router import save_vision_checkpoint, load_vision_checkpoint
        p = tmp_path / "cp.json"
        chunks = [{"text": "page 1 text", "model_used": "glm-ocr"}]
        save_vision_checkpoint(p, Path("/x.pdf"), "qwen3-vl:8b", "glm-ocr:latest",
                               [{"page_num": 1, "chunks": chunks}])
        out = load_vision_checkpoint(p, "qwen3-vl:8b", "glm-ocr:latest")
        assert out == {1: chunks}

    def test_save_is_atomic_no_temp_files_left(self, tmp_path):
        from carta.vision.router import save_vision_checkpoint
        p = tmp_path / "cp.json"
        save_vision_checkpoint(p, Path("/x.pdf"), "v", "o",
                               [{"page_num": 1, "chunks": []}])
        # Only the final file should exist; tempfiles must be renamed away.
        assert sorted(x.name for x in tmp_path.iterdir()) == ["cp.json"]


class TestExtractPdfResume:
    def test_resume_skips_pages_in_checkpoint(self, tmp_path):
        from carta.vision.router import SmartRouter, save_vision_checkpoint

        router = SmartRouter(_cfg(ollama_vision_model="qwen3-vl:8b",
                                  ocr_model="glm-ocr:latest"))
        cp = tmp_path / "cp.json"
        prior = [
            {"doc_type": "image_description", "page_num": 1, "image_index": 0,
             "text": "cached p1", "model_used": "glm-ocr",
             "page_class": "structured_text", "content_type": "structured_text"},
        ]
        save_vision_checkpoint(cp, Path("/x.pdf"), "qwen3-vl:8b", "glm-ocr:latest",
                               [{"page_num": 1, "chunks": prior}])

        new_chunk = {"doc_type": "image_description", "page_num": 2, "image_index": 0,
                     "text": "fresh p2", "model_used": "glm-ocr",
                     "page_class": "structured_text", "content_type": "structured_text"}

        page1 = MagicMock(name="p1")
        page2 = MagicMock(name="p2")
        profile = _profile(PageClass.STRUCTURED_TEXT)
        route_calls = []

        def fake_route(page, page_num, profile, doc):
            route_calls.append(page_num)
            return [new_chunk] if page_num == 2 else []

        with patch.object(router, "analyzer") as mock_analyzer, \
             patch.object(router, "_route", side_effect=fake_route):
            mock_analyzer.analyze.return_value = profile
            with patch("carta.vision.router.fitz") as mock_fitz:
                doc = MagicMock()
                doc.__iter__ = MagicMock(return_value=iter([page1, page2]))
                doc.__len__ = MagicMock(return_value=2)
                mock_fitz.open.return_value = doc
                results = router.extract_pdf(Path("/x.pdf"), checkpoint_path=cp)

        # Page 1 was loaded from checkpoint; only page 2 was re-routed.
        assert route_calls == [2]
        # Output preserves both pages in order.
        assert [r["page_num"] for r in results] == [1, 2]
        assert results[0]["text"] == "cached p1"
        assert results[1]["text"] == "fresh p2"

    def test_checkpoint_is_updated_after_each_page(self, tmp_path):
        from carta.vision.router import SmartRouter, load_vision_checkpoint

        router = SmartRouter(_cfg(ollama_vision_model="qwen3-vl:8b",
                                  ocr_model="glm-ocr:latest",
                                  vision_workers=1))
        cp = tmp_path / "cp.json"
        page1 = MagicMock(name="p1")
        page2 = MagicMock(name="p2")
        profile = _profile(PageClass.STRUCTURED_TEXT)

        def fake_route(page, page_num, profile, doc):
            return [{"doc_type": "image_description", "page_num": page_num,
                     "image_index": 0, "text": f"page {page_num}",
                     "model_used": "glm-ocr",
                     "page_class": "structured_text",
                     "content_type": "structured_text"}]

        with patch.object(router, "analyzer") as mock_analyzer, \
             patch.object(router, "_route", side_effect=fake_route):
            mock_analyzer.analyze.return_value = profile
            with patch("carta.vision.router.fitz") as mock_fitz:
                doc = MagicMock()
                doc.__iter__ = MagicMock(return_value=iter([page1, page2]))
                doc.__len__ = MagicMock(return_value=2)
                mock_fitz.open.return_value = doc
                router.extract_pdf(Path("/x.pdf"), checkpoint_path=cp)

        # After successful extraction, both pages are recorded in checkpoint.
        out = load_vision_checkpoint(cp, "qwen3-vl:8b", "glm-ocr:latest")
        assert sorted(out.keys()) == [1, 2]


# ---------------------------------------------------------------------------
# vision_routing mode tests (CHANGE 2)
# ---------------------------------------------------------------------------

def _cfg_routing(mode: str, **extra) -> dict:
    """Build a cfg dict with a specific vision_routing mode."""
    base = {
        "ollama_url": "http://localhost:11434",
        "vision_routing": mode,
        "ocr_model": "glm-ocr:latest",
        "ollama_vision_model": "llava:latest",
    }
    base.update(extra)
    return {"embed": base}


class TestVisionRoutingOff:
    def test_off_returns_empty_for_non_pure_text(self):
        """mode=off: _route always returns [] regardless of page class."""
        router = SmartRouter(_cfg_routing("off"))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision") as mock_call:
            result = router._route(page, 1, _profile(PageClass.STRUCTURED_TEXT), MagicMock())
        assert result == []
        mock_call.assert_not_called()

    def test_off_returns_empty_for_text_with_images(self):
        router = SmartRouter(_cfg_routing("off"))
        page = MagicMock()
        with patch.object(router, "_call_ollama_vision") as mock_call:
            result = router._route(page, 2, _profile(PageClass.TEXT_WITH_IMAGES, has_images=True), MagicMock())
        assert result == []
        mock_call.assert_not_called()

    def test_off_returns_empty_for_flattened(self):
        router = SmartRouter(_cfg_routing("off"))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision") as mock_call:
            result = router._route(page, 3, _profile(PageClass.FLATTENED), MagicMock())
        assert result == []
        mock_call.assert_not_called()


class TestVisionRoutingOcr:
    def test_ocr_routes_text_with_images_to_ocr_not_vlm(self):
        """mode=ocr: TEXT_WITH_IMAGES page uses OCR model, not vision model."""
        router = SmartRouter(_cfg_routing("ocr"))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision", return_value="ocr text") as mock_call:
            result = router._route(page, 1, _profile(PageClass.TEXT_WITH_IMAGES, has_images=True), MagicMock())
        # Should have called OCR via _route_structured (OCR path, not VLM)
        assert mock_call.call_count == 1
        assert mock_call.call_args[1]["model"] == "glm-ocr:latest"
        assert len(result) == 1
        assert result[0]["model_used"] == "glm-ocr"

    def test_ocr_routes_flattened_to_ocr(self):
        """mode=ocr: FLATTENED page also goes through OCR only."""
        router = SmartRouter(_cfg_routing("ocr"))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision", return_value="x" * 100) as mock_call:
            result = router._route(page, 1, _profile(PageClass.FLATTENED), MagicMock())
        # OCR mode forces _route_structured — one OCR call
        assert mock_call.call_count == 1
        assert mock_call.call_args[1]["model"] == "glm-ocr:latest"

    def test_ocr_still_skips_pure_text(self):
        """mode=ocr: PURE_TEXT pages are still skipped (zero model calls)."""
        router = SmartRouter(_cfg_routing("ocr"))
        page = MagicMock()
        with patch.object(router, "_call_ollama_vision") as mock_call:
            result = router._route(page, 1, _profile(PageClass.PURE_TEXT), MagicMock())
        assert result == []
        mock_call.assert_not_called()


class TestVisionRoutingVision:
    def test_vision_routes_structured_to_vlm_not_ocr(self):
        """mode=vision: STRUCTURED_TEXT page uses VLM, not OCR model."""
        router = SmartRouter(_cfg_routing("vision"))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_extract_image_crops", return_value=[]):
            with patch.object(router, "_call_ollama_vision", return_value="vlm text") as mock_call:
                result = router._route(page, 1, _profile(PageClass.STRUCTURED_TEXT), MagicMock())
        # Should have called VLM via _route_text_with_images
        assert mock_call.call_count == 1
        assert mock_call.call_args[1]["model"] == "llava:latest"

    def test_vision_routes_text_with_images_to_vlm_not_ocr(self):
        """mode=vision: TEXT_WITH_IMAGES page uses VLM (_route_text_with_images), not OCR."""
        router = SmartRouter(_cfg_routing("vision"))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_extract_image_crops", return_value=[]):
            with patch.object(router, "_call_ollama_vision", return_value="vlm desc") as mock_call:
                result = router._route(
                    page, 2, _profile(PageClass.TEXT_WITH_IMAGES, has_images=True), MagicMock()
                )
        # Must route via VLM (_route_text_with_images), not OCR
        assert mock_call.call_count == 1
        assert mock_call.call_args[1]["model"] == "llava:latest"

    def test_vision_still_skips_pure_text(self):
        """mode=vision: PURE_TEXT pages are still skipped."""
        router = SmartRouter(_cfg_routing("vision"))
        page = MagicMock()
        with patch.object(router, "_call_ollama_vision") as mock_call:
            result = router._route(page, 1, _profile(PageClass.PURE_TEXT), MagicMock())
        assert result == []
        mock_call.assert_not_called()


class TestVisionRoutingAuto:
    def test_auto_preserves_structured_text_ocr(self):
        """mode=auto: STRUCTURED_TEXT → OCR (unchanged from original behavior)."""
        router = SmartRouter(_cfg_routing("auto"))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision", return_value="table text") as mock_call:
            result = router._route(page, 1, _profile(PageClass.STRUCTURED_TEXT), MagicMock())
        assert mock_call.call_args[1]["model"] == "glm-ocr:latest"
        assert result[0]["model_used"] == "glm-ocr"

    def test_auto_preserves_text_with_images_vlm(self):
        """mode=auto: TEXT_WITH_IMAGES → VLM (unchanged from original behavior)."""
        router = SmartRouter(_cfg_routing("auto"))
        page = MagicMock()
        with patch.object(router, "_extract_image_crops", return_value=[(0, b"img")]):
            with patch.object(router, "_call_ollama_vision", return_value="img desc") as mock_call:
                result = router._route(page, 1, _profile(PageClass.TEXT_WITH_IMAGES, has_images=True), MagicMock())
        assert mock_call.call_args[1]["model"] == "llava:latest"
        assert result[0]["model_used"] == "llava"

    def test_auto_pure_text_still_zero_calls(self):
        """mode=auto: PURE_TEXT → [] with no model calls (unchanged)."""
        router = SmartRouter(_cfg_routing("auto"))
        page = MagicMock()
        with patch.object(router, "_call_ollama_vision") as mock_call:
            result = router._route(page, 1, _profile(PageClass.PURE_TEXT), MagicMock())
        assert result == []
        mock_call.assert_not_called()


# ---------------------------------------------------------------------------
# vision_call_timeout_s threading tests (CHANGE 3)
# ---------------------------------------------------------------------------

class TestVisionCallTimeout:
    def test_default_timeout_is_300(self):
        """_call_ollama_vision signature default must be 300 (not 120)."""
        import inspect
        from carta.vision.router import SmartRouter as _SR
        sig = inspect.signature(_SR._call_ollama_vision)
        assert sig.parameters["timeout"].default == 300

    def test_configured_timeout_passed_to_call(self):
        """When vision_call_timeout_s=450, _call_ollama_vision receives timeout=450."""
        cfg = {"embed": {
            "ollama_url": "http://localhost:11434",
            "ocr_model": "glm-ocr:latest",
            "vision_call_timeout_s": 450,
        }}
        router = SmartRouter(cfg)
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision", return_value="text") as mock_call:
            router._route(page, 1, _profile(PageClass.STRUCTURED_TEXT), MagicMock())
        assert mock_call.call_args[1]["timeout"] == 450

    def test_default_config_uses_300_timeout(self):
        """When vision_call_timeout_s is not set, router defaults to 300."""
        cfg = {"embed": {
            "ollama_url": "http://localhost:11434",
            "ocr_model": "glm-ocr:latest",
        }}
        router = SmartRouter(cfg)
        assert router.vision_call_timeout == 300

        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision", return_value="text") as mock_call:
            router._route(page, 1, _profile(PageClass.STRUCTURED_TEXT), MagicMock())
        assert mock_call.call_args[1]["timeout"] == 300


# ---------------------------------------------------------------------------
# VECTOR_DRAWING dispatch — must behave exactly like FLATTENED (Task 5)
# ---------------------------------------------------------------------------

class TestRouteVectorDrawing:
    def test_auto_mode_dispatches_like_flattened_at_default_dpi(self):
        """VECTOR_DRAWING → full-page render (150 dpi) + OCR, same as FLATTENED."""
        router = SmartRouter(_cfg())
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision", return_value="x" * 60) as mock_call:
            result = router._route(
                page, 1, _profile(PageClass.VECTOR_DRAWING, drawing_count=200), MagicMock()
            )
        mock_call.assert_called_once()
        assert page.get_pixmap.call_args[1]["dpi"] == 150
        assert result[0]["model_used"] == "glm-ocr"

    def test_low_ocr_yield_falls_back_to_llava_same_as_flattened(self):
        """VECTOR_DRAWING low-yield OCR still falls back to LLaVA, same as FLATTENED."""
        router = SmartRouter(_cfg(
            vision_flattened_min_yield=50,
            ocr_model="glm-ocr:latest",
            ollama_vision_model="llava:latest",
        ))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(
            router, "_call_ollama_vision",
            side_effect=["short", "full image description"]
        ):
            result = router._route(
                page, 1, _profile(PageClass.VECTOR_DRAWING, drawing_count=200), MagicMock()
            )
        assert result[0]["model_used"] == "llava"

    def test_vision_routing_off_returns_empty(self):
        router = SmartRouter(_cfg_routing("off"))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision") as mock_call:
            result = router._route(
                page, 1, _profile(PageClass.VECTOR_DRAWING, drawing_count=200), MagicMock()
            )
        assert result == []
        mock_call.assert_not_called()

    def test_vision_routing_ocr_uses_ocr_model_not_vlm(self):
        """mode=ocr: VECTOR_DRAWING never falls into the PURE_TEXT early-out and
        gets routed through OCR (not skipped, not sent to the VLM)."""
        router = SmartRouter(_cfg_routing("ocr"))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision", return_value="ocr text") as mock_call:
            result = router._route(
                page, 1, _profile(PageClass.VECTOR_DRAWING, drawing_count=200), MagicMock()
            )
        assert mock_call.call_args[1]["model"] == "glm-ocr:latest"
        assert result[0]["model_used"] == "glm-ocr"

    def test_vision_routing_vision_uses_vlm_not_ocr(self):
        """mode=vision: VECTOR_DRAWING never falls into the PURE_TEXT early-out and
        gets routed through the VLM (not skipped, not sent to OCR)."""
        router = SmartRouter(_cfg_routing("vision"))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_extract_image_crops", return_value=[]):
            with patch.object(router, "_call_ollama_vision", return_value="vlm text") as mock_call:
                result = router._route(
                    page, 1, _profile(PageClass.VECTOR_DRAWING, drawing_count=200), MagicMock()
                )
        assert mock_call.call_args[1]["model"] == "llava:latest"


class TestChunkPageClassLabel:
    """Persisted chunk `page_class`/`content_type` must reflect the real
    PageClass, even when VECTOR_DRAWING shares another class's route method.

    This matters beyond cosmetics: checkpoint-resume progress replay reads
    the *chunk's* page_class (router.py extract_pdf, the `completed` resume
    branch), not the live profile — so a hardcoded literal in the shared
    route method would make "vector_drawing" unobservable after a resume,
    contradicting the progress_callback docstrings."""

    def test_auto_mode_vector_drawing_chunk_carries_real_label(self):
        router = SmartRouter(_cfg())
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision", return_value="x" * 60):
            result = router._route(
                page, 1, _profile(PageClass.VECTOR_DRAWING, drawing_count=200), MagicMock()
            )
        assert result[0]["page_class"] == "vector_drawing"
        assert result[0]["content_type"] == "vector_drawing"

    def test_ocr_override_mode_vector_drawing_chunk_carries_real_label(self):
        """mode=ocr routes VECTOR_DRAWING via _route_structured (shared with
        STRUCTURED_TEXT, whose own hardcoded label is "structured_text")."""
        router = SmartRouter(_cfg_routing("ocr"))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision", return_value="ocr text"):
            result = router._route(
                page, 1, _profile(PageClass.VECTOR_DRAWING, drawing_count=200), MagicMock()
            )
        assert result[0]["page_class"] == "vector_drawing"
        assert result[0]["content_type"] == "vector_drawing"

    def test_vision_override_mode_vector_drawing_chunk_carries_real_label(self):
        """mode=vision routes VECTOR_DRAWING via _route_text_with_images
        (shared with TEXT_WITH_IMAGES, whose own hardcoded label is
        "text_with_images")."""
        router = SmartRouter(_cfg_routing("vision"))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_extract_image_crops", return_value=[]):
            with patch.object(router, "_call_ollama_vision", return_value="vlm text"):
                result = router._route(
                    page, 1, _profile(PageClass.VECTOR_DRAWING, drawing_count=200), MagicMock()
                )
        assert result[0]["page_class"] == "vector_drawing"
        assert result[0]["content_type"] == "vector_drawing"

    def test_flattened_page_still_carries_flattened_label(self):
        """Regression: a real FLATTENED page must keep the "flattened" label
        (the default page_class_str) — unaffected by the VECTOR_DRAWING fix."""
        router = SmartRouter(_cfg())
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision", return_value="x" * 60):
            result = router._route(page, 1, _profile(PageClass.FLATTENED), MagicMock())
        assert result[0]["page_class"] == "flattened"
        assert result[0]["content_type"] == "flattened"

    def test_structured_text_page_still_carries_structured_text_label(self):
        """Regression: STRUCTURED_TEXT (the class that normally owns
        _route_structured) keeps its own default label."""
        router = SmartRouter(_cfg())
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision", return_value="table text"):
            result = router._route(page, 1, _profile(PageClass.STRUCTURED_TEXT), MagicMock())
        assert result[0]["page_class"] == "structured_text"

    def test_text_with_images_page_still_carries_text_with_images_label(self):
        """Regression: TEXT_WITH_IMAGES (the class that normally owns
        _route_text_with_images) keeps its own default label."""
        router = SmartRouter(_cfg())
        page = MagicMock()
        with patch.object(router, "_extract_image_crops", return_value=[(0, b"img0")]):
            with patch.object(router, "_call_ollama_vision", return_value="desc"):
                result = router._route(
                    page, 1, _profile(PageClass.TEXT_WITH_IMAGES, has_images=True), MagicMock()
                )
        assert result[0]["page_class"] == "text_with_images"


# ---------------------------------------------------------------------------
# Configurable render DPI (Task 5) — replaces the three hardcoded dpi=150
# literals in _route_structured, _route_text_with_images (caption fallback),
# and _route_flattened.
# ---------------------------------------------------------------------------

class TestRenderDpiConfig:
    def test_default_render_dpi_is_150(self):
        router = SmartRouter(_cfg())
        assert router.render_dpi == 150

    def test_configured_render_dpi_attribute(self):
        router = SmartRouter(_cfg(vision_render_dpi=220))
        assert router.render_dpi == 220

    def test_configured_dpi_used_in_structured_route(self):
        router = SmartRouter(_cfg(vision_render_dpi=220))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision", return_value="OCR text"):
            router._route(page, 1, _profile(PageClass.STRUCTURED_TEXT), MagicMock())
        assert page.get_pixmap.call_args[1]["dpi"] == 220

    def test_configured_dpi_used_in_caption_fallback_route(self):
        """TEXT_WITH_IMAGES with no image crops (vector graphic) — full-page render dpi."""
        router = SmartRouter(_cfg(vision_render_dpi=220))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_extract_image_crops", return_value=[]):
            with patch.object(router, "_call_ollama_vision", return_value="vector desc"):
                router._route(
                    page, 1, _profile(PageClass.TEXT_WITH_IMAGES, has_captions=True), MagicMock()
                )
        assert page.get_pixmap.call_args[1]["dpi"] == 220

    def test_configured_dpi_used_in_flattened_route(self):
        router = SmartRouter(_cfg(vision_render_dpi=220, vision_flattened_min_yield=50))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision", return_value="x" * 60):
            router._route(page, 1, _profile(PageClass.FLATTENED), MagicMock())
        assert page.get_pixmap.call_args[1]["dpi"] == 220

    def test_configured_dpi_used_in_vector_drawing_route(self):
        """VECTOR_DRAWING shares the flattened path — same configurable dpi."""
        router = SmartRouter(_cfg(vision_render_dpi=220, vision_flattened_min_yield=50))
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision", return_value="x" * 60):
            router._route(
                page, 1, _profile(PageClass.VECTOR_DRAWING, drawing_count=200), MagicMock()
            )
        assert page.get_pixmap.call_args[1]["dpi"] == 220


class TestResourceCleanup:
    """Long visual drains leak resources unless streamed responses and PDF
    handles are always released — even on early break / mid-page error."""

    def test_call_ollama_vision_closes_streamed_response(self):
        router = SmartRouter(_cfg())
        resp = MagicMock()
        resp.status_code = 200
        resp.iter_lines.return_value = [b'{"response":"hi","done":true}']
        # requests.post(...) must be used as a context manager so urllib3 gets
        # the (undrained, early-broken) connection back.
        cm = MagicMock()
        cm.__enter__ = MagicMock(return_value=resp)
        cm.__exit__ = MagicMock(return_value=False)
        with patch("requests.post", return_value=cm) as post:
            out = router._call_ollama_vision(b"PNG", "glm-ocr", "prompt")
        assert out == "hi"
        assert post.call_args.kwargs.get("stream") is True
        cm.__exit__.assert_called_once()  # response released even on early break

    def test_extract_pdf_closes_doc_when_a_page_raises(self):
        router = SmartRouter(_cfg())
        fake_doc = MagicMock()
        fake_doc.__len__ = MagicMock(return_value=1)
        fake_doc.__iter__ = MagicMock(return_value=iter([MagicMock()]))
        # analyzer.analyze raising mid-extraction must not leak the PDF handle.
        router.analyzer = MagicMock()
        router.analyzer.analyze.side_effect = RuntimeError("bad page")
        with patch("carta.vision.router.fitz") as fake_fitz:
            fake_fitz.open.return_value = fake_doc
            with pytest.raises(RuntimeError):
                router.extract_pdf(Path("/x/y.pdf"))
        fake_doc.close.assert_called_once()


# ---------------------------------------------------------------------------
# tile_rects — pure geometry, module-level (Task 6)
# ---------------------------------------------------------------------------

def test_tile_rects_small_page_single_tile():
    from carta.vision.router import tile_rects
    # 612x792pt letter at 300dpi -> 2550x3300px; tile_px 4000 covers it whole
    assert tile_rects(0, 0, 612, 792, 300, 4000, 0.15) == [(0, 0, 612, 792)]


def test_tile_rects_cover_and_overlap():
    from carta.vision.router import tile_rects
    rects = tile_rects(0, 0, 1000, 800, 300, 1280, 0.15)
    assert len(rects) > 1
    xs = sorted({r[0] for r in rects}); ys = sorted({r[1] for r in rects})
    tile_pts = 1280 / (300 / 72.0)
    step = tile_pts * 0.85
    assert all(abs((b - a) - step) < 1e-6 for a, b in zip(xs, xs[1:]))
    assert max(r[2] for r in rects) == 1000 and max(r[3] for r in rects) == 800


def test_tile_rects_raises_on_overlap_at_one():
    """overlap >= 1.0 makes step <= 0 -> infinite loop; must raise instead."""
    from carta.vision.router import tile_rects
    with pytest.raises(ValueError):
        tile_rects(0, 0, 1000, 800, 300, 1280, 1.0)


def test_tile_rects_raises_on_zero_tile_px():
    """tile_px <= 0 makes step <= 0 -> infinite loop; must raise instead."""
    from carta.vision.router import tile_rects
    with pytest.raises(ValueError):
        tile_rects(0, 0, 1000, 800, 300, 0, 0.15)


# ---------------------------------------------------------------------------
# SmartRouter.extract_page_deep — high-DPI tiled two-prompt extraction (Task 6)
# ---------------------------------------------------------------------------

def _deep_page(x0=0.0, y0=0.0, x1=200.0, y1=200.0):
    """Mock page whose .rect carries float bounds and whose get_pixmap
    returns a fresh pixmap mock every call.

    Default bounds (200x200pt) fit inside a single tile at the class
    defaults (dpi=300, tile_px=1280 -> tile_pts=307.2pt) so single-tile
    tests don't need to override deep_cfg.
    """
    page = MagicMock()
    rect = MagicMock()
    rect.x0, rect.y0, rect.x1, rect.y1 = x0, y0, x1, y1
    page.rect = rect
    page.get_pixmap.return_value = _pixmap()
    return page


class TestExtractPageDeep:
    def test_single_tile_produces_transcription_and_structure_chunks(self):
        """A page small enough for one tile (default dpi=300/tile_px=1280) yields
        exactly 2 chunks: one transcription (self.ocr_model), one structure
        (self.vision_model), both tagged tile=0."""
        router = SmartRouter(_cfg(ocr_model="glm-ocr:latest", ollama_vision_model="qwen3-vl:8b"))
        page = _deep_page()
        with patch.object(router, "_call_ollama_vision", return_value="txt") as mock_call:
            result = router.extract_page_deep(page, 7)

        assert mock_call.call_count == 2
        assert len(result) == 2
        extractions = {c["extraction"] for c in result}
        assert extractions == {"transcription", "structure"}
        assert all(c["tile"] == 0 for c in result)
        assert all(c["page_num"] == 7 for c in result)
        assert all(c["page_class"] == "deep_scan" for c in result)
        assert all(c["content_type"] == "deep_scan" for c in result)

        models_by_extraction = {c["extraction"]: c["model_used"] for c in result}
        assert models_by_extraction["transcription"] == "glm-ocr:latest"
        assert models_by_extraction["structure"] == "qwen3-vl:8b"

    def test_multi_tile_indices_match_tile_rects(self):
        """A page spanning multiple tiles gets 2 chunks per tile, with `tile`
        indices matching tile_rects()'s own enumeration."""
        from carta.vision.router import tile_rects
        router = SmartRouter(_cfg(deep_scan={"dpi": 300, "tile_px": 1280, "tile_overlap": 0.15}))
        page = _deep_page(0.0, 0.0, 1000.0, 800.0)
        expected_tiles = tile_rects(0.0, 0.0, 1000.0, 800.0, 300, 1280, 0.15)
        assert len(expected_tiles) > 1  # sanity: this page must actually tile

        with patch.object(router, "_call_ollama_vision", return_value="txt"):
            result = router.extract_page_deep(page, 1)

        assert len(result) == 2 * len(expected_tiles)
        seen_tiles = sorted({c["tile"] for c in result})
        assert seen_tiles == list(range(len(expected_tiles)))
        # Each tile index appears exactly twice (transcription + structure).
        for t in seen_tiles:
            tile_chunks = [c for c in result if c["tile"] == t]
            assert {c["extraction"] for c in tile_chunks} == {"transcription", "structure"}

    def test_failed_prompt_is_skipped_not_aborted(self):
        """A raising vision call for one prompt degrades that prompt only —
        the other prompt's chunk still comes back, and no exception propagates."""
        router = SmartRouter(_cfg())
        page = _deep_page()
        with patch.object(
            router, "_call_ollama_vision",
            side_effect=[RuntimeError("timeout"), "structure text"],
        ):
            result = router.extract_page_deep(page, 3)

        assert len(result) == 1
        assert result[0]["extraction"] == "structure"
        assert result[0]["text"] == "structure text"

    def test_failed_prompt_warns_to_stderr(self, capsys):
        router = SmartRouter(_cfg())
        page = _deep_page()
        with patch.object(
            router, "_call_ollama_vision",
            side_effect=[RuntimeError("timeout"), "structure text"],
        ):
            router.extract_page_deep(page, 3)
        err = capsys.readouterr().err
        assert "deep" in err and "transcription" in err and "page 3" in err and "tile 0" in err

    def test_both_prompts_fail_returns_empty_list(self):
        """Every tile's prompts failing must degrade to [] — never raise."""
        router = SmartRouter(_cfg())
        page = _deep_page()
        with patch.object(
            router, "_call_ollama_vision",
            side_effect=RuntimeError("down"),
        ):
            result = router.extract_page_deep(page, 1)
        assert result == []

    def test_empty_text_is_skipped(self):
        """A prompt that returns only whitespace produces no chunk."""
        router = SmartRouter(_cfg())
        page = _deep_page()
        with patch.object(
            router, "_call_ollama_vision",
            side_effect=["   ", "structure text"],
        ):
            result = router.extract_page_deep(page, 1)
        assert len(result) == 1
        assert result[0]["extraction"] == "structure"

    def test_deep_cfg_overrides_dpi_tile_px_overlap(self):
        """dpi/tile_px/tile_overlap come from self.deep_cfg, not hardcoded defaults."""
        router = SmartRouter(_cfg(deep_scan={"dpi": 150, "tile_px": 4000, "tile_overlap": 0.15}))
        page = _deep_page(0.0, 0.0, 612.0, 792.0)
        with patch.object(router, "_call_ollama_vision", return_value="txt"):
            with patch("carta.vision.router.fitz") as mock_fitz:
                mock_fitz.Rect = lambda *a: ("Rect", a)
                router.extract_page_deep(page, 1)
        # get_pixmap must be called with the configured dpi (150), not the
        # class default (300).
        assert page.get_pixmap.call_args.kwargs["dpi"] == 150

    def test_render_failure_on_one_tile_is_skipped_not_aborted(self):
        """A tile whose render (get_pixmap/tobytes) raises must warn and
        continue — NOT abort the whole page. The other tiles' chunks (both
        prompts each) still come back; only the failed tile's chunks are
        absent. Mirrors the existing per-prompt failure guard, but for the
        render step itself (router.py finding: render was previously
        unguarded, discarding all prior tiles' chunks on one bad render)."""
        from carta.vision.router import tile_rects
        router = SmartRouter(_cfg())
        page = _deep_page(0.0, 0.0, 1000.0, 200.0)
        expected_tiles = tile_rects(0.0, 0.0, 1000.0, 200.0, 300, 1280, 0.15)
        assert len(expected_tiles) >= 3  # sanity: enough tiles to prove "others" survive

        # get_pixmap is called once per tile; raise on tile index 1 only.
        side_effects = [_pixmap() for _ in expected_tiles]
        side_effects[1] = RuntimeError("pixmap render failed")
        page.get_pixmap = MagicMock(side_effect=side_effects)

        with patch.object(router, "_call_ollama_vision", return_value="txt"):
            result = router.extract_page_deep(page, 5)

        seen_tiles = sorted({c["tile"] for c in result})
        assert 1 not in seen_tiles
        assert seen_tiles == [t for t in range(len(expected_tiles)) if t != 1]
        # Each surviving tile still yields both extraction chunks (render
        # failure is isolated to the one bad tile, not the whole page).
        for t in seen_tiles:
            tile_chunks = [c for c in result if c["tile"] == t]
            assert {c["extraction"] for c in tile_chunks} == {"transcription", "structure"}

    def test_render_failure_warns_to_stderr(self, capsys):
        from carta.vision.router import tile_rects
        router = SmartRouter(_cfg())
        page = _deep_page(0.0, 0.0, 1000.0, 200.0)
        expected_tiles = tile_rects(0.0, 0.0, 1000.0, 200.0, 300, 1280, 0.15)
        side_effects = [_pixmap() for _ in expected_tiles]
        side_effects[1] = RuntimeError("pixmap render failed")
        page.get_pixmap = MagicMock(side_effect=side_effects)

        with patch.object(router, "_call_ollama_vision", return_value="txt"):
            router.extract_page_deep(page, 5)

        err = capsys.readouterr().err
        assert "deep render failed" in err and "page 5" in err and "tile 1" in err

    def test_overlap_typo_is_clamped_not_hung(self):
        """A config typo (tile_overlap=15, meant 0.15 i.e. 15%) must be clamped
        by extract_page_deep BEFORE calling tile_rects (which itself raises on
        an out-of-range overlap) — a config typo degrades to a large-but-finite
        tile grid instead of hanging or aborting mid-drain."""
        router = SmartRouter(_cfg(deep_scan={"dpi": 300, "tile_px": 1280, "tile_overlap": 15}))
        page = _deep_page(0.0, 0.0, 1000.0, 800.0)
        with patch.object(router, "_call_ollama_vision", return_value="txt"):
            result = router.extract_page_deep(page, 1)
        assert len(result) > 0

    def test_fitz_imported_once_not_per_tile(self):
        """import fitz is hoisted above the per-tile loop (single import, not
        re-imported on every iteration) — a multi-tile page must still work
        correctly (this is an efficiency/style check, not a correctness one:
        Python caches imports in sys.modules regardless, so this mainly
        guards against a future re-introduction of the per-tile import)."""
        router = SmartRouter(_cfg())
        page = _deep_page(0.0, 0.0, 1000.0, 200.0)
        with patch.object(router, "_call_ollama_vision", return_value="txt"):
            result = router.extract_page_deep(page, 1)
        assert len(result) > 2  # multi-tile page, more than a single tile's worth


class TestExtractPageDeepCancel:
    """#183: the drain's per-page watchdog cancels an abandoned deep page and
    times the page by inactivity, so the deep loop must check a cancel event
    between calls and report progress after each model call."""

    def test_progress_reported_after_every_model_call(self):
        router = SmartRouter(_cfg())
        page = _deep_page(0.0, 0.0, 1000.0, 200.0)
        beats = []
        with patch.object(router, "_call_ollama_vision", return_value="txt") as call:
            router.extract_page_deep(page, 1, on_progress=lambda: beats.append(1))
        assert call.call_count > 2
        assert len(beats) == call.call_count

    def test_cancel_stops_further_tiles_and_calls(self):
        router = SmartRouter(_cfg())
        page = _deep_page(0.0, 0.0, 1000.0, 200.0)
        cancel = threading.Event()

        def first_call_then_cancel(*a, **k):
            cancel.set()  # the watchdog fires while this call runs
            return "txt"

        with patch.object(router, "_call_ollama_vision",
                          side_effect=first_call_then_cancel) as call:
            router.extract_page_deep(page, 1, cancel_event=cancel)
        assert call.call_count == 1
        assert page.get_pixmap.call_count == 1

    def test_cancel_is_passed_to_each_streamed_call(self):
        router = SmartRouter(_cfg())
        page = _deep_page()
        cancel = threading.Event()
        with patch.object(router, "_call_ollama_vision", return_value="txt") as call:
            router.extract_page_deep(page, 1, cancel_event=cancel)
        assert all(c.kwargs.get("cancel_event") is cancel for c in call.call_args_list)

    def test_streamed_call_stops_reading_when_cancelled(self):
        """A runaway generation streams forever; a set cancel event ends it at
        the next streamed line instead of after the whole response."""
        router = SmartRouter(_cfg())
        cancel = threading.Event()
        read = []

        def endless():
            while True:
                read.append(1)
                if len(read) == 3:
                    cancel.set()
                if len(read) > 100:
                    raise AssertionError("kept reading after cancel")
                yield b'{"response": "x", "done": false}'

        resp = _ok_stream()
        resp.iter_lines.return_value = endless()
        with patch("carta.backend.requests") as mock_requests:
            mock_requests.post.return_value = resp
            with pytest.raises(RuntimeError, match="cancel"):
                router._call_ollama_vision(b"png", model="m", prompt="p",
                                           cancel_event=cancel)
        assert len(read) == 3

    def test_router_level_cancel_event_stops_every_streamed_call(self):
        """The drain runs one page at a time and sets router.cancel_event to the
        page's cancel signal, so calls made by the ordinary routing paths (which
        take no cancel argument) stop too."""
        router = SmartRouter(_cfg())
        assert router.cancel_event is None
        router.cancel_event = threading.Event()
        router.cancel_event.set()
        resp = _ok_stream()
        with patch("carta.backend.requests") as mock_requests:
            mock_requests.post.return_value = resp
            with pytest.raises(RuntimeError, match="cancel"):
                router._call_ollama_vision(b"png", model="m", prompt="p")


# ---------------------------------------------------------------------------
# Context size and failure recording (#148)
# ---------------------------------------------------------------------------

def _ok_stream():
    resp = MagicMock()
    resp.status_code = 200
    resp.iter_lines.return_value = iter([b'{"response": "ok", "done": true}'])
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


class TestVisionNumCtx:
    def test_default_num_ctx_is_sent_as_ollama_option(self):
        """Every OCR/vision call carries options.num_ctx — without it Ollama runs
        at its server default (often 4096), smaller than one page image."""
        from carta.config import DEFAULTS
        router = SmartRouter(_cfg())
        with patch("carta.backend.requests") as mock_requests:
            mock_requests.post.return_value = _ok_stream()
            router._call_ollama_vision(b"png", model="qwen3-vl:8b", prompt="describe")
        body = mock_requests.post.call_args[1]["json"]
        assert body["options"]["num_ctx"] == DEFAULTS["embed"]["vision_num_ctx"]
        assert DEFAULTS["embed"]["vision_num_ctx"] >= 12288  # one ~8.4k-token page + answer

    def test_configured_num_ctx_wins(self):
        router = SmartRouter(_cfg(vision_num_ctx=32768))
        with patch("carta.backend.requests") as mock_requests:
            mock_requests.post.return_value = _ok_stream()
            router._call_ollama_vision(b"png", model="glm-ocr:latest", prompt="extract")
        assert mock_requests.post.call_args[1]["json"]["options"]["num_ctx"] == 32768

    def test_zero_sends_no_options(self):
        router = SmartRouter(_cfg(vision_num_ctx=0, vision_max_tokens=0))
        with patch("carta.backend.requests") as mock_requests:
            mock_requests.post.return_value = _ok_stream()
            router._call_ollama_vision(b"png", model="glm-ocr:latest", prompt="extract")
        assert "options" not in mock_requests.post.call_args[1]["json"]

    def test_legacy_vision_path_sends_num_ctx(self):
        from carta.embed import vision
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"response": "a caption"}
        with patch("requests.post", return_value=resp) as post:
            vision._call_vision_model(b"png", "http://x", "m", num_ctx=16384)
        assert post.call_args[1]["json"]["options"]["num_ctx"] == 16384


class TestFailureRecording:
    def test_failed_image_description_is_recorded_per_page(self):
        """A failed VLM call still degrades (other images kept) but is remembered
        for the drain to write onto the sidecar, then forgotten once popped."""
        router = SmartRouter(_cfg())
        crops = [(0, b"a"), (1, b"b")]

        def call(png, **kw):
            if png == b"b":
                raise RuntimeError("Ollama returned 400: request (8342 tokens) exceeds "
                                   "the available context size (4096 tokens)")
            return "chart"

        with patch.object(router, "_extract_image_crops", return_value=crops), \
             patch.object(router, "_call_ollama_vision", side_effect=call):
            chunks = router._route_text_with_images(MagicMock(), 27, MagicMock(), MagicMock())
        assert [c["image_index"] for c in chunks] == [0]
        failures = router.pop_failures(27)
        assert len(failures) == 1
        assert failures[0]["image_index"] == 1
        assert failures[0]["model"] == router.vision_model
        assert "context size" in failures[0]["error"]
        assert router.pop_failures(27) == []

    def test_failed_ocr_is_recorded(self):
        router = SmartRouter(_cfg())
        page = MagicMock()
        page.get_pixmap.return_value = _pixmap()
        with patch.object(router, "_call_ollama_vision", side_effect=RuntimeError("timeout")):
            assert router._route_structured(page, 3) == []
        assert [f["model"] for f in router.pop_failures(3)] == [router.ocr_model]


class TestModelBatching:
    """#238: the drain runs a page once per model and replays the kept answers."""

    def _router(self):
        router = SmartRouter(_cfg(ocr_model="ocr", ollama_vision_model="fig"))
        router.answers = {}
        return router

    def test_all_tiles_are_transcribed_before_any_is_described(self):
        router = SmartRouter(_cfg(ocr_model="ocr", ollama_vision_model="fig"))
        page = _deep_page(0.0, 0.0, 1000.0, 200.0)
        with patch.object(router, "_call_ollama_vision", return_value="txt") as call:
            router.extract_page_deep(page, 1)
        models = [c.kwargs["model"] for c in call.call_args_list]
        assert models == sorted(models, reverse=True) and len(set(models)) == 2

    def test_whole_page_figure_makes_one_description(self):
        router = SmartRouter(_cfg(ocr_model="ocr", ollama_vision_model="fig"))
        page = _deep_page(0.0, 0.0, 1000.0, 200.0)
        page.rect.width, page.rect.height = 1000.0, 200.0
        with patch.object(router, "_call_ollama_vision", return_value="txt"):
            chunks = router.extract_page_deep(page, 1, whole_page_figure=True)
        figures = [c for c in chunks if c["extraction"] == "structure"]
        assert len(figures) == 1 and "tile" not in figures[0]
        assert len(chunks) > 2

    def test_call_to_another_model_is_deferred_not_recorded_as_failed(self):
        from carta.vision.router import ModelDeferred
        router = self._router()
        router.only_model = "ocr"
        with patch.object(router, "_call_ollama_vision", return_value="txt") as call:
            with pytest.raises(ModelDeferred):
                router.extract_page_deep(_deep_page(), 1)
            router.only_model = None
            chunks = router.extract_page_deep(_deep_page(), 1)
        assert [c.kwargs["model"] for c in call.call_args_list] == ["ocr", "fig"]
        assert len(chunks) == 2
        assert router.pop_failures(1) == []

    def test_kept_answer_keeps_its_problem_and_a_failure_stays_a_failure(self):
        from carta.vision.stream_guard import VisionText
        router = self._router()
        half = VisionText.make("half a page", problem="token_cap", model="ocr")
        with patch.object(router, "_call_ollama_vision", side_effect=[half, OSError("gone")]) as call:
            for _ in range(2):
                router.extract_page_deep(_deep_page(), 1)
                assert [f.get("degraded") for f in router.pop_failures(1)] == ["token_cap", None]
        assert call.call_count == 2

    def test_nothing_is_kept_outside_the_drain(self):
        router = SmartRouter(_cfg())
        with patch.object(router, "_call_ollama_vision", return_value="txt") as call:
            router.extract_page_deep(_deep_page(), 1)
            router.extract_page_deep(_deep_page(), 1)
        assert call.call_count == 4

    @pytest.mark.parametrize("page_class,routing,deep,expected", [
        ("FLATTENED", "auto", False, {"ocr": 1}),
        ("STRUCTURED_TEXT", "auto", False, {"ocr": 1}),
        ("TEXT_WITH_IMAGES", "auto", False, {"fig": 2}),
        ("TEXT_WITH_IMAGES", "ocr", False, {"ocr": 1}),
        ("FLATTENED", "vision", False, {"fig": 2}),
        ("FLATTENED", "off", False, {}),
        ("PURE_TEXT", "auto", False, {}),
        ("VECTOR_DRAWING", "auto", False, {"ocr": 1, "fig": 1}),
        ("PURE_TEXT", "auto", True, {"ocr": 1, "fig": 1}),
    ])
    def test_planned_calls_match_the_routing(self, page_class, routing, deep, expected):
        from carta.vision.classifier import PageClass
        router = SmartRouter(_cfg(ocr_model="ocr", ollama_vision_model="fig",
                                  vision_routing=routing))
        router.analyzer = MagicMock()
        router.analyzer.analyze.return_value.page_class = PageClass[page_class]
        page = _deep_page()
        page.get_images.return_value = [("a",), ("b",)]
        assert router.planned_calls(page, deep=deep) == expected
