"""Unfinished OCR calls are recognised, trimmed and recorded (#229)."""
import json

import pytest
import requests

from carta.vision.repetition import collapse_runaway, find_loop, looks_runaway
from carta.vision.router import SmartRouter, vision_request_body
from carta.vision.stream_guard import (
    BROKEN, NO_END, REPEATED, TIME_LIMIT, TOKEN_CAP, read_stream, trim_repeated_tail,
)

PAGE = ("7 DC electrical specifications\n\n| Symbol | Min | Max | Unit |\n| :--- | :--- | :--- | :--- |\n"
        "| VDD | 3.0 | 3.6 | V |\n| IDD | - | 25 | mA |\n\nValues apply at 25 degrees.")
ABORT = {"error": "prediction aborted, token repeat limit reached"}


def _lines(text, *end, size=7):
    for i in range(0, len(text), size):
        yield json.dumps({"response": text[i:i + size], "done": False}).encode()
    for msg in end:
        yield json.dumps(msg).encode()


def test_finished_call_has_no_problem():
    out = read_stream(_lines(PAGE, {"response": "", "done": True, "done_reason": "stop"}))
    assert out == PAGE and out.problem is None


@pytest.mark.parametrize("end,problem", [
    ([ABORT], NO_END),                                       # Ollama 0.34.1+
    ([], NO_END),                                            # 0.30 to 0.34.0: no final line
    ([{"response": "", "done": True, "done_reason": "length"}], TOKEN_CAP),
    ([{"error": "model runner has unexpectedly stopped"}], BROKEN),
])
def test_unfinished_call_keeps_the_text_and_says_why(end, problem):
    out = read_stream(_lines(PAGE, *end))
    assert out == PAGE and out.problem == problem


def test_error_without_text_raises():
    with pytest.raises(RuntimeError, match="no usable text"):
        read_stream(_lines("", ABORT))


def test_repetition_is_stopped_while_streaming_and_trimmed():
    sent = []

    def endless():
        yield from _lines(PAGE + "\n")
        while True:
            sent.append(1)
            assert len(sent) < 5000, "the stream was never stopped"
            yield from _lines("| Reserved pin 12 | n/a |\n")
    out = read_stream(endless())
    assert out.problem == REPEATED
    assert out.startswith(PAGE) and out.count("Reserved pin 12") == 1


def test_page_read_twice_keeps_one_copy():
    text = PAGE + "\n\n" + PAGE + "\n\n" + PAGE[:60]
    assert trim_repeated_tail(text) == PAGE


def test_identical_last_table_rows_survive_an_abort():
    text = PAGE + "\n" + "\n".join(["| Reserved | - | - | - |"] * 5)
    out = read_stream(_lines(text, ABORT))
    assert out == text and out.problem == NO_END


def test_loop_the_model_recovers_from_is_collapsed_and_recorded():
    text = "Intro\n" + "see note 4 " * 90 + "\nPin 7 is ground."
    out = read_stream(_lines(text, {"response": "", "done": True, "done_reason": "stop"}))
    assert out.problem == REPEATED
    assert out.endswith("Pin 7 is ground.") and out.count("note 4") == 1


def test_time_limit_keeps_the_text(monkeypatch):
    clock = iter(range(0, 10_000, 5))
    monkeypatch.setattr("carta.vision.stream_guard.time.monotonic", lambda: next(clock))
    out = read_stream(_lines("word " * 5 + "unique tail words here to go on"), max_seconds=20)
    assert out and out.problem == TIME_LIMIT


def test_connection_lost_mid_reply_keeps_the_text():
    def lines():
        yield from _lines(PAGE)
        raise requests.ConnectionError("reset")
    assert read_stream(lines()).problem == BROKEN


@pytest.mark.parametrize("text", [
    "<tr><td></td><td></td><td></td></tr>\n" * 60,
    "| | | | |\n" * 200,
    "0x00, 0x00, 0x00, 0x00,\n" * 80,
    "\n".join(f"| P{i} | GPIO{i} | {i * 3} | I/O |" for i in range(80)),
])
def test_real_repetitive_layouts_are_not_runaway(text):
    assert not looks_runaway(text)


@pytest.mark.parametrize("text", [
    "``` " * 400, "5-25 " * 300, "K " * 700, "</tr> " * 200,
    "Keep all numbers exactly as shown in the original. " * 20,
])
def test_runaway_text_is_found_and_collapses(text):
    assert looks_runaway("Real heading\n" + text)
    assert not looks_runaway(collapse_runaway("Real heading\n" + text))


def test_find_loop_handles_empty_text():
    assert find_loop("") is None and find_loop(None) is None


def test_request_carries_an_output_cap():
    body = vision_request_body("m", "p", "x", stream=True, max_tokens=100)
    assert body["options"] == {"num_predict": 100}
    router = SmartRouter({"embed": {}})
    assert router.max_tokens > 0 and router.call_max_s > 0


def _router_answering(monkeypatch, *replies):
    class Resp:
        status_code = 200

        def __init__(self, lines):
            self._lines = lines

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_lines(self):
            return self._lines
    queue = list(replies)
    monkeypatch.setattr("requests.post", lambda *a, **k: Resp(queue.pop(0)))
    return SmartRouter({"embed": {"vision_workers": 1}})


def test_router_records_a_degraded_page_with_its_text(monkeypatch):
    import pymupdf
    page = pymupdf.open().new_page()
    router = _router_answering(monkeypatch, _lines(PAGE, ABORT))
    chunks = router._route_structured(page, 4)
    assert chunks[0]["text"] == PAGE
    (rec,) = router.pop_failures(4)
    assert rec["degraded"] == NO_END and rec["model"] == "glm-ocr:latest"
    assert "repeat limit" in rec["error"]


def test_degraded_page_is_not_checkpointed(monkeypatch, tmp_path):
    """A resumed run redoes an unfinished page instead of trusting it."""
    import pymupdf
    from carta.vision.classifier import PageClass, PageProfile
    from unittest.mock import MagicMock
    doc = pymupdf.open(); doc.new_page(); doc.new_page(); doc.save(str(tmp_path / "a.pdf"))
    router = _router_answering(
        monkeypatch, _lines(PAGE, {"response": "", "done": True, "done_reason": "stop"}),
        _lines(PAGE, ABORT))
    router.analyzer = MagicMock()
    router.analyzer.analyze.return_value = MagicMock(
        spec=PageProfile, page_class=PageClass.STRUCTURED_TEXT)
    chunks = router.extract_pdf(tmp_path / "a.pdf", checkpoint_path=tmp_path / "cp.json")
    assert [c["page_num"] for c in chunks] == [1, 2]
    saved = json.loads((tmp_path / "cp.json").read_text())["completed_pages"]
    assert [e["page_num"] for e in saved] == [1]
    assert list(router.failed_pages()) == [2]
