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
    "looks like we had an api error, please continue",
    "looks like we had an api error, please continue as you were",
    "Sorry, accidental interruption. Please continue",
])
def test_resuming_after_an_interruption_is_skipped(prompt):
    assert skip_reason(prompt) == "confirmation"


@pytest.mark.parametrize("prompt", [
    "api error",
    "we had an error",
    "sorry there was a connection error again",
    "read the sprocket notes and continue",
    "looks like the sprocket had an error, please continue",
    "why does it reboot?",
    "why does it reboot",
    "it stopped again",
    "still broken",
    "which port",
    "\u4e3a\u4ec0\u4e48\u91cd\u542f",
    "ok \u4e3a\u4ec0\u4e48",
])
def test_short_needs_are_not_skipped(prompt):
    assert skip_reason(prompt) is None


@pytest.mark.parametrize("prompt", [
    "/commit", "/review-pr 42", "/review-pr #42 --comment", "/myplugin:deploy", "  /clear",
])
def test_bare_slash_commands_are_skipped(prompt):
    assert skip_reason(prompt) == "slash_command"


@pytest.mark.parametrize("prompt", [
    "/brainstorm how should the sprocket cache expire?",
    "/plan the sprocket cache rework",
    "/deploy staging",
    "/etc/widget.conf",
    "/etc/widget.conf is not being read, any idea why",
    "/home/alice/widget.py fails on startup",
])
def test_slash_command_arguments_and_file_paths_are_not_skipped(prompt):
    assert skip_reason(prompt) is None


def _notice(status="completed", extra="", summary='Background command "Build the widget" ended'):
    return (f"<task-notification>\n<task-id>abc123</task-id>\n<status>{status}</status>\n"
            f"<summary>{summary}</summary>\n{extra}</task-notification>")


@pytest.mark.parametrize("prompt", [
    _notice(),
    _notice("killed", "<note>If the work still needs it, start it again.</note>\n"),
    _notice() + "\n" + _notice("killed"),
    # A description is not the user asking.
    _notice(summary='Background command "Check why the widget stalls" completed'),
])
def test_finished_background_commands_are_skipped(prompt):
    assert skip_reason(prompt) == "task_notification"


@pytest.mark.parametrize("prompt", [
    _notice("failed"),
    _notice("unheard-of"),
    _notice(extra="<result>The sprocket spacing is not recorded anywhere.</result>\n"),
    _notice(extra="<event>ERROR sprocket 7 timed out</event>\n"),
    _notice() + "\n" + _notice("failed"),
    _notice() + "\nnow wire the sprocket",
    "about this: " + _notice(),
    "<task-notification>\n<status>completed</status>",
])
def test_notifications_with_content_are_not_skipped(prompt):
    assert skip_reason(prompt) is None


_LOG = """2026-01-02 03:04:05 INFO starting widget service
2026-01-02 03:04:08 ERROR sprocket 7 timed out
2026-01-02 03:04:09 INFO retrying
"""


def test_pasted_logs_and_diffs_are_not_skipped():
    """A pasted failure is an implicit "why?"; a diff can match docs on that code."""
    assert skip_reason(_LOG) is None
    assert skip_reason("diff --git a/w.py b/w.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n") is None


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


@pytest.mark.parametrize("prompt", ["go ahead", "/commit", _notice()])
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


def test_flag_off_searches_every_prompt(tmp_path, monkeypatch):
    monkeypatch.setenv("CARTA_HOME", str(tmp_path / "home"))
    out, code, search, _, _ = _run_hook("go ahead", _cfg(skip=False), tmp_path)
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


def test_default_is_on():
    from carta.config import DEFAULTS
    assert DEFAULTS["proactive_recall"]["skip_non_questions"] is True


@pytest.mark.parametrize("prompt,reason", [("go ahead", "confirmation"),
                                           ("why does the sprocket fail?", None)])
def test_explain_shows_the_skip_and_its_reason(prompt, reason, tmp_path, capsys):
    from carta.hook.explain import explain
    with (patch("carta.hook.health.check_recall_hook", return_value=[]),
          patch("carta.hook.hook.run_search", return_value=_HITS)):
        assert explain(prompt, _cfg(), tmp_path) == 0
        text = capsys.readouterr().out
        assert explain(prompt, _cfg(), tmp_path, as_json=True) == 0
        doc = json.loads(capsys.readouterr().out)
    assert doc["skip"] == reason
    assert doc["would_inject"] is (reason is None)
    if reason:
        assert f"SKIPPED by the skip_non_questions pre-gate: {reason}" in text
        assert "Result: no injection" in text
    else:
        assert "SKIPPED" not in text
        assert "Result: INJECT" in text
