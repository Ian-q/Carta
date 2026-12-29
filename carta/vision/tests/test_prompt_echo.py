"""Carta's own OCR instructions never become page text (#240)."""
import pytest

from carta.vision.prompt_echo import has_prompt_echo, strip_prompt_echo
from carta.vision.router import (DEEP_STRUCTURE_PROMPT, GLM_OCR_PROMPT, LLAVA_PROMPT,
                                 _without_echo)
from carta.vision.stream_guard import VisionText

EMPTY_TABLE = "<table><thead><tr><th></th></tr></thead><tbody><tr><td></td></tr></tbody></table>"


@pytest.mark.parametrize("text", [
    GLM_OCR_PROMPT,
    " ".join(GLM_OCR_PROMPT.split()) * 3,                                # one long line, looped
    ("If tables are present, format them as markdown" + EMPTY_TABLE + " ") * 40 + "If tables",
    "structure (headers, lists, paragraphs). Preserve numerical values, units, and "
    "specifications exactly Maintain the document&#x27;s hierarchical structure "
    "(headers, lists,",
    "If tables are present, format them as markdown table: " * 3 + "Preserve numerical values, "
    "Preserve numerical values, Maintain the document's",
    "```markdown\nIf tables are present, format them as markdown tables with proper headers\n```",
])
def test_an_answer_that_is_only_the_prompt_is_empty(text):
    assert has_prompt_echo(text, GLM_OCR_PROMPT)
    assert strip_prompt_echo(text, GLM_OCR_PROMPT) == ""


def test_page_text_around_an_echo_survives():
    text = ("# Relay board\n\nK7 closes at 12 V.\n\n"
            "If tables are present, format them as markdown tables with proper headers and "
            "alignment.\n- Preserve register addresses and bit field descriptions\n\nFuse F2: 5 A")
    out = strip_prompt_echo(text, GLM_OCR_PROMPT)
    assert "markdown" not in out and "Preserve" not in out
    for kept in ("# Relay board", "K7 closes at 12 V.", "Fuse F2: 5 A"):
        assert kept in out


@pytest.mark.parametrize("text", [
    "", "R", "| Pin | Name |\n|---|---|\n| 1 | VBAT |",
    "Keep all numbers, units and labels in the tables. Register addresses and bit field "
    "descriptions are listed in Table 4.",                               # six prompt words in a row
    "The numerical values, units, and limits in this section are typical.",
])
def test_ordinary_text_is_returned_untouched(text):
    for prompt in (GLM_OCR_PROMPT, LLAVA_PROMPT, DEEP_STRUCTURE_PROMPT):
        assert strip_prompt_echo(text, prompt) is text


def test_a_looped_echo_is_an_empty_page_not_an_unfinished_call():
    answer = VisionText.make(GLM_OCR_PROMPT, "repeated", "stopped", "ocr")
    out = _without_echo(answer, GLM_OCR_PROMPT)
    assert out == "" and out.problem is None
    mixed = VisionText.make("Fuse F2: 5 A\n" + GLM_OCR_PROMPT, "token_cap", "cap", "ocr")
    out = _without_echo(mixed, GLM_OCR_PROMPT)
    assert out == "Fuse F2: 5 A" and out.problem == "token_cap"
