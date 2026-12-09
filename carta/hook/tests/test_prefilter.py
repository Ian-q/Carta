"""Tests for the #166 pre-gate: prompts that ask nothing skip recall before embedding."""

import io
import json
from unittest.mock import patch

import pytest

from carta.hook.prefilter import skip_reason


# ---------------------------------------------------------------------------
# The classifier (pure)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("prompt", [
    "yes", "Yes!", "ok", "okay.", "lgtm", "go ahead", "Go ahead, commit this",
    "continue", "sounds good", "yep do it", "commit this", "commit and push",
    "thanks!", "please proceed", "no", "let's do that",
])
def test_confirmations_are_skipped(prompt):
    assert skip_reason(prompt) == "confirmation"


@pytest.mark.parametrize("prompt", [
    "yes, but why does the widget parser fail?",
    "ok what about the retry path",
    "go ahead?",
    "how",
    "yes but use the sprocket config instead",
    "commit this to the gearbox branch",
    "run the tests",
    "fix it",
    "ok 3",
    "continue with docs/frobnicator.md",
    "does it work",
    "explain the cache layer",
])
def test_questions_and_requests_are_not_skipped(prompt):
    assert skip_reason(prompt) is None


@pytest.mark.parametrize("prompt", [
    "/commit", "/review-pr 42", "/myplugin:deploy staging", "  /clear",
])
def test_slash_commands_are_skipped(prompt):
    assert skip_reason(prompt) == "slash_command"


@pytest.mark.parametrize("prompt", [
    "/brainstorm how should the sprocket cache expire?",
    "/etc/widget.conf is not being read, any idea why",
    "/home/alice/widget.py fails on startup",
])
def test_slash_command_with_a_question_and_file_paths_are_not_skipped(prompt):
    assert skip_reason(prompt) is None


_DIFF = """diff --git a/widget/core.py b/widget/core.py
index 1a2b3c4..5d6e7f8 100644
--- a/widget/core.py
+++ b/widget/core.py
@@ -10,7 +10,7 @@ def spin(rate):
     x = rate * 2
-    return x
+    return x + 1
     # end
"""

_TRACEBACK = """Traceback (most recent call last):
  File "widget/core.py", line 12, in spin
    return frob(x)
  File "widget/frob.py", line 3, in frob
    raise ValueError("bad sprocket")
ValueError: bad sprocket
"""

_LOG = """2026-01-02 03:04:05 INFO starting widget service
2026-01-02 03:04:06 INFO loaded 12 sprockets
2026-01-02 03:04:07 WARN sprocket 7 slow
2026-01-02 03:04:08 ERROR sprocket 7 timed out
2026-01-02 03:04:09 INFO retrying
2026-01-02 03:04:10 INFO done
"""


@pytest.mark.parametrize("prompt", [_DIFF, _LOG, _TRACEBACK, _TRACEBACK + _LOG,
                                    "```\n" + _LOG + "```"])
def test_pasted_diffs_logs_and_tracebacks_are_skipped(prompt):
    assert skip_reason(prompt) == "pasted_log"


def test_paste_with_a_question_is_not_skipped():
    assert skip_reason("why does this fail?\n" + _LOG) is None
    assert skip_reason(_DIFF + "\nwhat does this change break") is None


def test_markdown_bullets_are_not_a_diff():
    prompt = "\n".join(f"- step {i}: wire the sprocket" for i in range(10))
    assert skip_reason(prompt) is None


def test_short_or_prose_prompts_are_not_pastes():
    assert skip_reason("2026-01-02 03:04:05 INFO one line") is None
    prose = "\n".join(["Please refactor the sprocket module."] * 8)
    assert skip_reason(prose) is None


def test_empty_prompt_is_not_skipped():
    assert skip_reason("") is None
    assert skip_reason("   ") is None


# ---------------------------------------------------------------------------
# The hook (end to end through main())
# ---------------------------------------------------------------------------

def _cfg(skip=True):
    cfg = {
        "project_name": "test-proj",
        "qdrant_url": "http://localhost:6333",
        "modules": {"proactive_recall": True},
        "proactive_recall": {"high_threshold": 0.85, "low_threshold": 0.60},
        "embed": {"ollama_url": "http://localhost:11434",
                  "ollama_model": "nomic-embed-text:latest"},
        "search": {"top_n": 5},
    }
    if skip is not None:
        cfg["proactive_recall"]["skip_non_questions"] = skip
    return cfg


_HITS = [{"score": 0.90, "source": "docs/test.md", "excerpt": "text",
          "lane_ranks": {"dense": 0, "sparse": 0}, "dense_score": 0.80}]


def _run_hook(prompt, cfg, tmp_path, extra_patches=None):
    from carta.hook.hook import main
    buf = io.StringIO()
    code = 0
    with (
        patch("sys.stdin", io.StringIO(json.dumps({"prompt": prompt}))),
        patch("sys.stdout", buf), patch("sys.__stdout__", buf),
        patch("carta.hook.hook.find_config", return_value=tmp_path / ".carta" / "config.yaml"),
        patch("carta.hook.hook.load_config", return_value=cfg),
        patch("carta.hook.hook.run_search", return_value=_HITS) as search,
        patch("carta.embed.embed.get_embedding") as embed,
        patch("requests.post") as post,
    ):
        for target, value in (extra_patches or {}).items():
            patch(target, value).start()
        try:
            main()
        except SystemExit as e:
            code = e.code if e.code is not None else 0
        finally:
            patch.stopall()
    return buf.getvalue(), code, search, embed, post


@pytest.mark.parametrize("prompt", ["go ahead", "/commit", _LOG])
def test_skipped_prompt_never_embeds_or_searches(prompt, tmp_path, monkeypatch):
    monkeypatch.setenv("CARTA_HOME", str(tmp_path / "home"))
    out, code, search, embed, post = _run_hook(prompt, _cfg(), tmp_path)
    assert code == 0
    assert out == ""
    search.assert_not_called()
    embed.assert_not_called()
    post.assert_not_called()


def test_skip_is_recorded_in_the_trace(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("CARTA_HOME", str(home))
    _run_hook("lgtm", _cfg(), tmp_path)
    files = list((home / "traces" / "test-proj").glob("hook-*.jsonl"))
    assert len(files) == 1
    rec = json.loads(files[0].read_text().strip().splitlines()[-1])
    assert rec["skip"] == "confirmation"
    assert rec["zone"] == "silent"
    assert rec["injected"] is False
    assert rec["n_hits"] == 0
    assert rec["query"] == "lgtm"


def test_question_still_searches_and_injects_with_flag_on(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("CARTA_HOME", str(home))
    out, code, search, _, _ = _run_hook("yes, but why does the sprocket fail?", _cfg(), tmp_path)
    assert code == 0
    search.assert_called_once()
    assert "context" in json.loads(out.strip())
    rec = json.loads(next((home / "traces" / "test-proj").glob("hook-*.jsonl"))
                     .read_text().strip().splitlines()[-1])
    assert "skip" not in rec, "records of prompts that were not skipped keep today's fields"


@pytest.mark.parametrize("skip", [False, None])
def test_flag_off_or_absent_changes_nothing(skip, tmp_path, monkeypatch):
    monkeypatch.setenv("CARTA_HOME", str(tmp_path / "home"))
    out, code, search, _, _ = _run_hook("go ahead", _cfg(skip=skip), tmp_path)
    assert code == 0
    search.assert_called_once()
    assert "context" in json.loads(out.strip())


def test_pre_gate_error_fails_open_and_runs_recall(tmp_path, monkeypatch):
    monkeypatch.setenv("CARTA_HOME", str(tmp_path / "home"))

    def boom(_prompt):
        raise RuntimeError("rule exploded")

    out, code, search, _, _ = _run_hook(
        "go ahead", _cfg(), tmp_path, {"carta.hook.prefilter.skip_reason": boom})
    assert code == 0
    search.assert_called_once()
    assert "context" in json.loads(out.strip())


def test_default_is_off():
    from carta.config import DEFAULTS
    assert DEFAULTS["proactive_recall"]["skip_non_questions"] is False
