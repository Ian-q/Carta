"""The drain loads each model once per batch, not once per page or tile (#238)."""
import itertools
from unittest.mock import MagicMock

import pytest
import yaml

fitz = pytest.importorskip("fitz")

from carta.embed import visual_drain
from carta.embed.induct import sidecar_path
from carta.embed.visual_queue import VISUAL_DONE_KEY, VISUAL_FAILED_KEY, VISUAL_PENDING_KEY
from carta.vision.router import SmartRouter

OCR, FIGURE, EMBED = "ocr-model", "figure-model", "embedder"
LONG = "Relay K7 closes when the door switch opens; see wire W12 on terminal block TB3."


def _png(shade: int) -> bytes:
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 300, 300))
    pix.clear_with(shade)
    return pix.tobytes("png")


def _scanned(doc, shade):
    """A page that is one big image: OCR model only."""
    page = doc.new_page()
    page.insert_image(page.rect, stream=_png(shade))


def _drawing(doc, n):
    """Line art without text: tiled OCR plus the figure model."""
    page = doc.new_page()
    for i in range(80):
        page.draw_line((20, 20 + i * 5), (300 + n, 25 + i * 5))


@pytest.fixture
def drain(tmp_path, monkeypatch):
    """``run(files, **kwargs)`` over real PDFs; ``run.calls`` is every model use in order."""
    calls, answers = [], {}

    def call(self, png, model, prompt, timeout=300, cancel_event=None):
        calls.append(model)
        answer = answers.get(model, LONG)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def upsert(chunks, cfg, client=None):
        calls.append(EMBED)
        run.stored.extend(chunks)
        return len(chunks)

    monkeypatch.setattr(SmartRouter, "_call_ollama_vision", call)
    monkeypatch.setattr(visual_drain, "upsert_chunks", upsert)
    monkeypatch.setattr(visual_drain, "make_client", lambda **k: MagicMock())
    monkeypatch.setattr(visual_drain, "_replace_page_ocr_points", lambda *a, **k: None)
    monkeypatch.setattr(visual_drain, "_drain_text_counts", lambda *a: {})
    monkeypatch.setattr(visual_drain, "_delete_visual_orphans", lambda *a, **k: None)

    def run(files, embed=None, sidecar=None, **kwargs):
        for name, pages in files.items():
            src = tmp_path / "docs" / name
            src.parent.mkdir(exist_ok=True)
            doc = fitz.open()
            for i, make in enumerate(pages):
                make(doc, i)
            doc.save(src)
            sc_path = sidecar_path(src, tmp_path)
            sc_path.parent.mkdir(parents=True, exist_ok=True)
            sc_path.write_text(yaml.safe_dump({
                "current_path": f"docs/{name}", "slug": src.stem,
                VISUAL_PENDING_KEY: list(range(1, len(pages) + 1)), VISUAL_DONE_KEY: [],
                **(sidecar or {})}))
        cfg = {"qdrant_url": "x", "project_name": "demo", "embed": {
            "colpali_enabled": False, "ocr_model": OCR, "ollama_vision_model": FIGURE,
            **(embed or {})}}
        summary = visual_drain.run_visual_embed(tmp_path, cfg, **kwargs)
        run.sidecars = {n: yaml.safe_load(
            sidecar_path(tmp_path / "docs" / n, tmp_path).read_text()) for n in files}
        return summary

    run.calls, run.answers, run.stored = calls, answers, []
    return run


def _loads(calls):
    return [model for model, _ in itertools.groupby(calls)]


def test_mixed_queue_loads_each_model_once(drain):
    summary = drain({"a.pdf": [_drawing, _scanned, _drawing], "b.pdf": [_scanned, _drawing]})
    assert summary["pages_embedded"] == 5 and summary["pages_failed"] == 0
    assert _loads(drain.calls) == [OCR, FIGURE, EMBED]
    assert drain.calls.count(FIGURE) == 3  # one per drawing, not one per tile
    assert drain.calls.count(OCR) > 2 + 3  # drawings are still tiled for OCR
    for sc in drain.sidecars.values():
        assert sc[VISUAL_PENDING_KEY] == []


def test_batches_are_bounded_and_ocr_pages_come_first(drain, capsys):
    drain({"a.pdf": [_drawing, _scanned], "b.pdf": [_scanned]}, embed={"visual_batch_calls": 2})
    assert _loads(drain.calls) == [OCR, EMBED, OCR, FIGURE, EMBED]
    assert [c["file_path"] for c in drain.stored][:2] == ["docs/a.pdf", "docs/b.pdf"]
    out = capsys.readouterr().out
    assert "3 page(s) to do, 1 of them with figures" in out
    assert f"1 {FIGURE} call(s), not timed yet" in out


def test_batch_of_one_call_works_page_by_page(drain):
    drain({"a.pdf": [_scanned, _scanned]}, embed={"visual_batch_calls": 1})
    assert drain.calls == [OCR, EMBED, OCR, EMBED]


def test_ocr_only_leaves_figure_pages_pending(drain):
    summary = drain({"a.pdf": [_drawing, _scanned]}, ocr_only=True)
    assert FIGURE not in drain.calls
    assert (summary["pages_embedded"], summary["pages_left"], summary["pages_failed"]) == (1, 1, 0)
    assert drain.sidecars["a.pdf"][VISUAL_PENDING_KEY] == [1]
    assert drain.sidecars["a.pdf"][VISUAL_DONE_KEY] == [2]


def test_ocr_only_leaves_a_scanned_page_that_turns_out_to_be_a_picture(drain):
    drain.answers[OCR] = "x"
    summary = drain({"a.pdf": [_scanned]}, ocr_only=True)
    assert drain.calls == [OCR]
    assert (summary["pages_embedded"], summary["pages_left"]) == (0, 1)
    assert drain.sidecars["a.pdf"][VISUAL_PENDING_KEY] == [1]


def test_picture_page_falls_back_to_the_figure_model_after_the_ocr_step(drain):
    drain.answers[OCR] = "x"
    drain({"a.pdf": [_scanned, lambda d, i: _scanned(d, 90)]})
    assert drain.calls == [OCR, OCR, FIGURE, FIGURE, EMBED, EMBED]


def test_failed_ocr_call_is_made_once_and_recorded(drain, capsys):
    drain.answers[OCR] = RuntimeError("server hiccup")
    drain({"a.pdf": [_drawing]})
    assert _loads(drain.calls) == [OCR, FIGURE, EMBED]
    n_tiles = len(drain.sidecars["a.pdf"][VISUAL_FAILED_KEY][1])
    assert drain.calls.count(OCR) == n_tiles > 1
    assert capsys.readouterr().err.count("server hiccup") == n_tiles  # warned once each


def test_flagged_file_is_first_and_described_tile_by_tile(drain):
    drain({"a.pdf": [_scanned, _drawing]}, sidecar={"deep_scan": "requested"})
    assert drain.calls.count(OCR) == drain.calls.count(FIGURE) > 2
    assert _loads(drain.calls) == [OCR, FIGURE, EMBED]
    assert drain.sidecars["a.pdf"]["deep_scan"] == "done"


def test_flagged_file_left_by_ocr_only_stays_requested(drain):
    drain({"a.pdf": [_scanned]}, sidecar={"deep_scan": "requested"}, ocr_only=True)
    assert drain.calls == []
    assert drain.sidecars["a.pdf"]["deep_scan"] == "requested"


def test_whole_page_description_is_stored_without_a_tile(drain):
    drain({"a.pdf": [_drawing]})
    figure = [c for c in drain.stored if c["extraction"] == "structure"]
    assert len(figure) == 1 and "tile" not in figure[0]
    assert all("tile" in c for c in drain.stored if c["extraction"] == "transcription")


def test_page_that_hangs_in_the_ocr_step_fails_alone(drain, monkeypatch):
    monkeypatch.setattr(visual_drain, "_CANCEL_GRACE_EXTRA_S", 0)
    seen = []

    def call(self, png, model, prompt, timeout=300, cancel_event=None):
        seen.append(model)
        if len(seen) == 1:
            cancel_event = cancel_event or self.cancel_event
            cancel_event.wait(10)
            raise RuntimeError("cancelled")
        return LONG

    monkeypatch.setattr(SmartRouter, "_call_ollama_vision", call)
    summary = drain({"a.pdf": [_scanned, lambda d, i: _scanned(d, 90)]},
                    embed={"visual_timeout_s": 0.5, "vision_call_timeout_s": 2})
    assert summary["pages_timed_out"] == ["docs/a.pdf:1"]
    assert seen == [OCR, OCR]  # the hung page is not tried again in the same run
    assert drain.sidecars["a.pdf"][VISUAL_PENDING_KEY] == [1]


# --- #240: echoed instructions, blank tiles, decorative and repeated images -------

def _with_images(*sizes, rect=(50, 50, 550, 750), shade=120):
    """Page text plus embedded images of the given pixel sizes, the first one large on the page."""
    def make(doc, i):
        page = doc.new_page()
        page.insert_text((50, 40), LONG * 3, fontsize=4)
        for k, (w, h) in enumerate(sizes):
            pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, w, h))
            pix.clear_with(shade + k)
            at = fitz.Rect(*rect) if k == 0 else fitz.Rect(5, 5 + 20 * k, 20, 20 + 20 * k)
            page.insert_image(at, stream=pix.tobytes("png"), keep_proportion=False)
    return make


def test_same_image_on_many_pages_is_described_once_but_stored_on_each(drain):
    summary = drain({"a.pdf": [_with_images((300, 300))] * 3, "b.pdf": [_with_images((300, 300))]},
                    embed={"visual_batch_calls": 1})
    assert summary["pages_embedded"] == 4
    assert drain.calls.count(FIGURE) == 1
    assert [(c["file_path"], c["page_num"]) for c in drain.stored] == [
        ("docs/a.pdf", 1), ("docs/a.pdf", 2), ("docs/a.pdf", 3), ("docs/b.pdf", 1)]


def test_a_failed_image_call_is_not_reused_for_the_next_page(drain):
    drain.answers[FIGURE] = RuntimeError("server hiccup")
    drain({"a.pdf": [_with_images((300, 300))] * 2}, embed={"visual_batch_calls": 1})
    assert drain.calls.count(FIGURE) == 2


def test_decorative_images_are_skipped_and_small_figures_are_kept(drain):
    drain({"a.pdf": [_with_images((300, 300), (33, 22), (1808, 8), (72, 71))]})
    assert drain.calls.count(FIGURE) == 2  # the large one and the 72x71 one
    assert sorted(c["image_index"] for c in drain.stored) == [0, 3]


def test_a_page_with_only_decorative_images_needs_no_model():
    router = SmartRouter({"embed": {"ocr_model": OCR, "ollama_vision_model": FIGURE,
                                    "vision_routing": "vision"}})
    doc = fitz.open()
    _with_images((33, 22), rect=(50, 50, 75, 66))(doc, 0)
    _with_images((1000, 20), (1000, 20))(doc, 1)  # a figure cut into strips
    calls = [router.planned_calls(p) for p in doc]
    assert calls[0] == {} or OCR in calls[0]
    assert router._only_decorative_images(doc[0]) and not router._only_decorative_images(doc[1])


def test_blank_tiles_are_not_sent_and_an_echo_is_not_stored(drain):
    from carta.vision.router import GLM_OCR_PROMPT
    drain.answers[OCR] = GLM_OCR_PROMPT
    drain({"a.pdf": [_drawing]})
    assert 0 < drain.calls.count(OCR) < 12  # the page has 12 tiles, most of them empty
    assert [c["extraction"] for c in drain.stored] == ["structure"]
    assert not (drain.sidecars["a.pdf"].get(VISUAL_FAILED_KEY) or {})
