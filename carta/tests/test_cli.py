import subprocess
import sys
from pathlib import Path
import os
import pytest


def run_carta(args: list[str], cwd: Path = None) -> subprocess.CompletedProcess:
    repo_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(repo_root) if not existing else f"{repo_root}{os.pathsep}{existing}"
    return subprocess.run(
        [sys.executable, "-m", "carta.cli"] + args,
        capture_output=True,
        text=True,
        cwd=str(cwd) if cwd else None,
        env=env,
        timeout=120,
    )

def test_version():
    result = run_carta(["--version"])
    assert result.returncode == 0
    from carta import __version__
    assert __version__ in result.stdout

def test_unknown_command_exits_nonzero():
    result = run_carta(["notacommand"])
    assert result.returncode != 0

def test_scan_requires_config(tmp_path):
    result = run_carta(["scan"], cwd=tmp_path)
    assert result.returncode != 0
    assert "config" in result.stderr.lower() or "config" in result.stdout.lower()


class TestCmdDoctorInteractiveFix:
    """carta doctor prompts to fix Qdrant without --fix flag."""

    def test_calls_fix_all_when_fixable_failures_exist_without_fix_flag(self):
        """When fixable failures exist, fix_all is called even without --fix."""
        import argparse
        from unittest.mock import patch, MagicMock, call
        from carta.cli import cmd_doctor

        args = argparse.Namespace(fix=False, yes=False, verbose=False, json=False)

        mock_result = MagicMock()
        mock_result.fixable_failures = [MagicMock()]
        mock_result.critical_failures = []
        mock_result.can_proceed.return_value = True
        mock_result.is_healthy.return_value = True
        mock_result.warnings = []

        # find_config would otherwise walk up from the cwd and pick up the
        # checkout's own .carta/config.yaml, then scan a real Qdrant (#186).
        with patch("carta.cli.find_config", side_effect=FileNotFoundError("no project")), \
             patch("carta.install.preflight.PreflightChecker") as MockChecker, \
             patch("carta.install.auto_fix.AutoInstaller") as MockInstaller:
            mock_checker_instance = MagicMock()
            mock_checker_instance.run.return_value = mock_result
            MockChecker.return_value = mock_checker_instance

            mock_installer_instance = MagicMock()
            mock_installer_instance.fix_all.return_value = {"qdrant_running": True}
            MockInstaller.return_value = mock_installer_instance

            try:
                cmd_doctor(args)
            except SystemExit:
                pass

            mock_installer_instance.fix_all.assert_called_once_with(mock_result)

    def test_does_not_call_fix_all_when_no_fixable_failures(self):
        """When no fixable failures, fix_all is not called."""
        import argparse
        from unittest.mock import patch, MagicMock
        from carta.cli import cmd_doctor

        args = argparse.Namespace(fix=False, yes=False, verbose=False, json=False)

        mock_result = MagicMock()
        mock_result.fixable_failures = []
        mock_result.critical_failures = []
        mock_result.can_proceed.return_value = True
        mock_result.is_healthy.return_value = True
        mock_result.warnings = []

        # find_config would otherwise walk up from the cwd and pick up the
        # checkout's own .carta/config.yaml, then scan a real Qdrant (#186).
        with patch("carta.cli.find_config", side_effect=FileNotFoundError("no project")), \
             patch("carta.install.preflight.PreflightChecker") as MockChecker, \
             patch("carta.install.auto_fix.AutoInstaller") as MockInstaller:
            mock_checker_instance = MagicMock()
            mock_checker_instance.run.return_value = mock_result
            MockChecker.return_value = mock_checker_instance

            mock_installer_instance = MagicMock()
            MockInstaller.return_value = mock_installer_instance

            try:
                cmd_doctor(args)
            except SystemExit:
                pass

            mock_installer_instance.fix_all.assert_not_called()


# ---------------------------------------------------------------------------
# RAM-aware vision_workers tuning
# ---------------------------------------------------------------------------

class TestRecommendVisionWorkers:
    def test_recommends_1_for_low_ram(self):
        from carta.cli import _recommend_vision_workers
        assert _recommend_vision_workers(8) == 1
        assert _recommend_vision_workers(16) == 1
        assert _recommend_vision_workers(17) == 1

    def test_recommends_2_for_36gb(self):
        """36GB Mac: 2 workers fit comfortably alongside OCR + nomic."""
        from carta.cli import _recommend_vision_workers
        assert _recommend_vision_workers(36) == 2

    def test_recommends_more_with_more_ram(self):
        from carta.cli import _recommend_vision_workers
        assert _recommend_vision_workers(48) == 3
        assert _recommend_vision_workers(64) == 4

    def test_caps_at_4_for_huge_ram(self):
        from carta.cli import _recommend_vision_workers
        assert _recommend_vision_workers(128) == 4
        assert _recommend_vision_workers(512) == 4


class TestMaybeTuneWorkers:
    def test_skips_when_skip_flag_true(self, monkeypatch):
        from carta.cli import _maybe_tune_workers
        cfg = {"embed": {"vision_workers": 4}}
        out = _maybe_tune_workers(cfg, skip=True)
        assert out["embed"]["vision_workers"] == 4

    def test_skips_when_env_var_set(self, monkeypatch):
        from carta.cli import _maybe_tune_workers
        monkeypatch.setenv("CARTA_NO_TUNE", "1")
        cfg = {"embed": {"vision_workers": 4}}
        out = _maybe_tune_workers(cfg, skip=False)
        assert out["embed"]["vision_workers"] == 4

    def test_skips_when_not_tty(self, monkeypatch):
        from carta.cli import _maybe_tune_workers
        # Capsys / pytest already redirects stdin/stdout away from the tty.
        cfg = {"embed": {"vision_workers": 4}}
        out = _maybe_tune_workers(cfg, skip=False)
        assert out["embed"]["vision_workers"] == 4


def test_statusline_print_segment_smoke(tmp_path, monkeypatch, capsys):
    """`carta statusline` (no flags) prints the segment for cwd, never errors."""
    import io, json, os, socket
    import pytest
    from carta import cli

    (tmp_path / ".carta").mkdir()
    status = {
        "schema": 1, "phase": "running", "host": socket.gethostname(),
        "pid": os.getpid(), "total": 5, "current_idx": 2,
        "current_file": "x.md", "current_file_started_at": 0.0,
        "updated_at": 0.0, "finished_at": None, "embedded": 1,
        "skipped": 0, "errors": 0, "chunks": 3,
    }
    (tmp_path / ".carta" / "embed-status.json").write_text(json.dumps(status))
    monkeypatch.setattr(__import__("sys"), "stdin",
                        io.StringIO(json.dumps({"cwd": str(tmp_path)})))

    args = type("A", (), {"install": False, "uninstall": False})()
    with pytest.raises(SystemExit) as exc:
        cli.cmd_statusline(args)
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "carta 2/5" in out.replace("\x1b", "")  # ANSI-tolerant


class TestCmdEvalRerankAssertion:
    """cmd_eval reports rerank-applied counts and hard-fails when rerank was
    requested but silently failed open on every query (the 0.8.0 bug class)."""

    def _eval_yaml(self, tmp_path):
        p = tmp_path / "eval.yaml"
        p.write_text(
            'queries:\n'
            '  - q: "alpha"\n'
            '    expect: ["a.md"]\n'
            '  - q: "beta"\n'
            '    expect: ["b.md"]\n'
        )
        return p

    def _run(self, tmp_path, rerank_enabled, applied_per_query):
        """Run cmd_eval with run_search mocked to report the given per-query
        rerank_applied values. Returns the SystemExit code or None."""
        import argparse
        from unittest.mock import patch
        from carta.cli import cmd_eval

        cfg = {
            "project_name": "p",
            "qdrant_url": "http://localhost:6333",
            "embed": {"ollama_url": "http://localhost:11434", "ollama_model": "m"},
            "search": {"top_n": 5, "rerank": {"enabled": rerank_enabled}},
        }
        applied_iter = iter(applied_per_query)

        def fake_run_search(query, c, verbose=False, stats=None):
            if stats is not None:
                stats["rerank_requested"] = rerank_enabled
                stats["rerank_applied"] = next(applied_iter)
            return [{"score": 0.9, "source": "docs/a.md", "excerpt": "x", "type": "text"}]

        args = argparse.Namespace(eval_path=str(self._eval_yaml(tmp_path)), k=5)
        with patch("carta.cli.find_config", return_value=Path("/fake/.carta/config.yaml")), \
             patch("carta.config.load_config", return_value=cfg), \
             patch("carta.search.search.run_search", side_effect=fake_run_search):
            try:
                cmd_eval(args)
            except SystemExit as e:
                return e.code
        return None

    def test_zero_applied_with_rerank_requested_exits_nonzero(self, tmp_path, capsys):
        code = self._run(tmp_path, rerank_enabled=True, applied_per_query=[False, False])
        captured = capsys.readouterr()
        assert code == 1, "silent fail-open on every query must hard-fail the eval"
        assert "failing open" in captured.err
        assert "applied on 0/2 queries" in captured.out

    def test_partial_applied_reports_count_and_passes(self, tmp_path, capsys):
        code = self._run(tmp_path, rerank_enabled=True, applied_per_query=[True, False])
        captured = capsys.readouterr()
        assert code is None
        assert "rerank: applied on 1/2 queries" in captured.out

    def test_partial_applied_warns_on_stderr(self, tmp_path, capsys):
        """Partial reranker fail-open must surface a loud stderr warning so a
        partially-reranked score can't be mistaken for a clean run (audit CA-20)."""
        code = self._run(tmp_path, rerank_enabled=True, applied_per_query=[True, False])
        captured = capsys.readouterr()
        assert code is None  # still passes (don't change go/no-go), but it warns
        err = captured.err.lower()
        assert "partial" in err or "failed open" in err

    def test_all_applied_reports_count(self, tmp_path, capsys):
        code = self._run(tmp_path, rerank_enabled=True, applied_per_query=[True, True])
        captured = capsys.readouterr()
        assert code is None
        assert "rerank: applied on 2/2 queries" in captured.out

    def test_rerank_not_requested_reports_and_passes(self, tmp_path, capsys):
        code = self._run(tmp_path, rerank_enabled=False, applied_per_query=[False, False])
        captured = capsys.readouterr()
        assert code is None
        assert "rerank: not requested" in captured.out


class TestCmdEvalReporting:
    """cmd_eval surfaces the v2 eval-set fields: shallow-cutoff recall, the per-tag
    breakdown, hard-negative (reject) violations, and a --json dump for A/B tooling."""

    def _run(self, tmp_path, yaml_text, results_by_query, json_path=None):
        import argparse
        from unittest.mock import patch
        from carta.cli import cmd_eval

        p = tmp_path / "eval.yaml"
        p.write_text(yaml_text)
        cfg = {"project_name": "p", "qdrant_url": "http://localhost:6333",
               "embed": {"ollama_url": "http://localhost:11434", "ollama_model": "m"},
               "search": {"top_n": 5}}

        def fake_run_search(query, c, verbose=False, stats=None):
            return [{"score": 1.0, "source": s, "excerpt": "", "type": "text"}
                    for s in results_by_query[query]]

        args = argparse.Namespace(eval_path=str(p), k=5, json=json_path)
        with patch("carta.cli.find_config", return_value=Path("/fake/.carta/config.yaml")), \
             patch("carta.config.load_config", return_value=cfg), \
             patch("carta.search.search.run_search", side_effect=fake_run_search):
            cmd_eval(args)

    YAML = (
        'queries:\n'
        '  - q: "alpha"\n'
        '    expect: ["rev-b"]\n'
        '    reject: ["rev-a"]\n'
        '    tags: [pdf-deep, hard-negative]\n'
        '  - q: "beta"\n'
        '    expect: ["b.md"]\n'
    )
    RESULTS = {"alpha": ["docs/current-monitor-rev-a.pdf", "docs/current-monitor-rev-b.pdf"], "beta": ["docs/b.md"]}

    def test_summary_line_is_unchanged(self, tmp_path, capsys):
        self._run(tmp_path, self.YAML, self.RESULTS)
        assert "queries=2  recall@5=1.000  MRR=0.750" in capsys.readouterr().out

    def test_prints_shallow_cutoff_recall(self, tmp_path, capsys):
        self._run(tmp_path, self.YAML, self.RESULTS)
        assert "recall@1=0.500  recall@3=1.000  recall@5=1.000" in capsys.readouterr().out

    def test_prints_reject_violations_and_marks_query(self, tmp_path, capsys):
        self._run(tmp_path, self.YAML, self.RESULTS)
        out = capsys.readouterr().out
        assert "hard negatives: 1/1 queries ranked a reject doc above the gold" in out
        assert "when the gold missed" in out
        assert "[2] alpha  (reject@1)" in out

    def test_prints_per_tag_breakdown(self, tmp_path, capsys):
        self._run(tmp_path, self.YAML, self.RESULTS)
        out = capsys.readouterr().out
        assert "by tag:" in out
        assert "pdf-deep" in out and "n=1" in out

    def test_untagged_set_prints_no_tag_or_reject_section(self, tmp_path, capsys):
        self._run(tmp_path, 'queries:\n  - q: "beta"\n    expect: ["b.md"]\n', {"beta": ["docs/b.md"]})
        out = capsys.readouterr().out
        assert "by tag:" not in out and "hard negatives" not in out

    def test_json_flag_writes_full_metrics(self, tmp_path, capsys):
        import json
        out_path = tmp_path / "m.json"
        self._run(tmp_path, self.YAML, self.RESULTS, json_path=str(out_path))
        m = json.loads(out_path.read_text())
        assert m["n_queries"] == 2 and m["reject_violations"] == 1
        assert m["per_query"][0]["first_hit_rank"] == 2
        assert m["recall_at"] == {"1": 0.5, "3": 1.0, "5": 1.0}

class TestCmdSearchHypothetical:
    """`carta search --hypothetical TEXT` reaches run_search (HyDE)."""

    def _run(self, argv):
        from unittest.mock import patch
        from carta import cli
        captured = {}

        def fake_run_search(query, cfg, **kw):
            captured.update(kw, query=query)
            return []

        cfg = {"project_name": "p", "modules": {"doc_search": True}}
        with patch("carta.cli.find_config", return_value=Path("/fake/.carta/config.yaml")), \
             patch("carta.config.load_config", return_value=cfg), \
             patch("carta.search.search.run_search", side_effect=fake_run_search), \
             patch("sys.argv", ["carta", *argv]):
            try:
                cli.main()
            except SystemExit:
                pass
        return captured

    def test_flag_is_forwarded(self):
        got = self._run(["search", "stale", "prices", "--hypothetical", "CDN copies expire only after their TTL."])
        assert got["query"] == "stale prices"
        assert got["hypothetical"] == "CDN copies expire only after their TTL."

    def test_absent_flag_forwards_none(self):
        got = self._run(["search", "stale", "prices"])
        assert got["query"] == "stale prices"          # run_search really was called
        assert got["hypothetical"] is None
        assert got["hyde_sparse"] is None              # config decides (#162)

    def test_hyde_sparse_flag_is_tri_state(self):
        assert self._run(["search", "q", "--hypothetical", "h", "--hyde-sparse"])["hyde_sparse"] is True
        assert self._run(["search", "q", "--hypothetical", "h", "--no-hyde-sparse"])["hyde_sparse"] is False


class TestCmdEvalJsonRerankGuard:
    """--json must not leave an unmarked file behind when the reranker failed open: A/B
    tooling reads the file, not stderr."""

    def _run(self, tmp_path, applied):
        import argparse
        from unittest.mock import patch
        from carta.cli import cmd_eval
        p = tmp_path / "eval.yaml"
        p.write_text('queries:\n  - q: "alpha"\n    expect: ["a.md"]\n')
        out = tmp_path / "m.json"
        cfg = {"project_name": "p", "qdrant_url": "http://localhost:6333",
               "embed": {"ollama_url": "http://localhost:11434", "ollama_model": "m"},
               "search": {"top_n": 5, "rerank": {"enabled": True}}}

        def fake_run_search(query, c, verbose=False, stats=None):
            stats["rerank_requested"] = True
            stats["rerank_applied"] = applied
            return [{"score": 1.0, "source": "docs/a.md", "excerpt": "", "type": "text"}]

        args = argparse.Namespace(eval_path=str(p), k=5, json=str(out))
        with patch("carta.cli.find_config", return_value=Path("/fake/.carta/config.yaml")), \
             patch("carta.config.load_config", return_value=cfg), \
             patch("carta.search.search.run_search", side_effect=fake_run_search):
            try:
                cmd_eval(args)
            except SystemExit:
                pass
        return out

    def test_total_fail_open_writes_no_json(self, tmp_path):
        assert not self._run(tmp_path, applied=False).exists()

    def test_json_records_rerank_state(self, tmp_path):
        import json
        m = json.loads(self._run(tmp_path, applied=True).read_text())
        assert m["rerank"] == {"requested": True, "applied": 1, "queries": 1}


class TestCmdRemember:
    def _args(self, **kw):
        import argparse
        kw.setdefault("text", "the bench PSU must be on")
        kw.setdefault("type", "quirk")
        kw.setdefault("title", "")
        kw.setdefault("tags", "")
        kw.setdefault("about", "")
        return argparse.Namespace(**kw)

    def _run(self, args, capture_result=None, capture_error=None):
        from unittest.mock import patch
        from carta.cli import cmd_remember
        cfg = {"project_name": "p", "qdrant_url": "http://localhost:6333"}
        kwargs = {}
        if capture_error:
            kwargs["side_effect"] = capture_error
        else:
            kwargs["return_value"] = capture_result or {
                "path": "docs/quirks/2026-06-11-x.md", "collection": "p_notes", "chunks": 2}
        with patch("carta.cli.find_config", return_value=Path("/fake/.carta/config.yaml")), \
             patch("carta.config.load_config", return_value=cfg), \
             patch("carta.memory.capture.capture_note", **kwargs) as cap:
            try:
                cmd_remember(args)
            except SystemExit as e:
                return e.code, cap
        return None, cap

    def test_happy_path_prints_path_and_collection(self, capsys):
        code, cap = self._run(self._args(tags="bench, can"))
        out = capsys.readouterr().out
        assert code is None
        assert "docs/quirks/2026-06-11-x.md" in out
        assert "p_notes" in out
        # comma-string tags become a list
        assert cap.call_args.kwargs["tags"] == ["bench", "can"]

    def test_no_tags_passes_none(self):
        code, cap = self._run(self._args(tags=""))
        assert cap.call_args.kwargs["tags"] is None

    def test_capture_error_exits_1(self, capsys):
        code, _ = self._run(self._args(), capture_error=ValueError("bad"))
        assert code == 1
        assert "bad" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# cmd_doctor — Corpus integrity section (Task 6)
# ---------------------------------------------------------------------------

class TestDoctorCorpusIntegrity:
    """cmd_doctor wires in a read-only corpus-integrity section."""

    _ISSUES_REPORT = {
        "slug_collisions": {"readme": ["docs/a/README.md", "docs/b/README.md"]},
        "empty_files": ["docs/scan.pdf"],
        "partial_empty_files": {},
        "count_mismatches": {},
        "stuck_stale": [],
        "affected_files": ["docs/a/README.md", "docs/b/README.md", "docs/scan.pdf"],
    }

    _CLEAN_REPORT = {
        "slug_collisions": {},
        "empty_files": [],
        "partial_empty_files": {},
        "count_mismatches": {},
        "stuck_stale": [],
        "affected_files": [],
    }

    _VISUAL_ISSUES_REPORT = {
        "slug_collisions": {},
        "empty_files": [],
        "partial_empty_files": {},
        "count_mismatches": {},
        "stuck_stale": [],
        "affected_files": [],
        "visual_count_mismatches": {"docs/scan.pdf": {"sidecar": 3, "qdrant": 1}},
        "orphaned_visual_files": ["docs/gone.pdf"],
    }

    _STALE_ENRICHMENT_ONLY_REPORT = {
        "slug_collisions": {},
        "empty_files": [],
        "partial_empty_files": {},
        "count_mismatches": {},
        "stuck_stale": [],
        "affected_files": [],
        "stale_enrichments": ["docs/schematic.pdf"],
    }

    _ORPHANED_ENRICHMENT_ONLY_REPORT = {
        "slug_collisions": {},
        "empty_files": [],
        "partial_empty_files": {},
        "count_mismatches": {},
        "stuck_stale": [],
        "affected_files": [],
        "orphaned_enrichments": [
            {"current_path": "docs/gone.pdf",
             "enrichment_path": "docs/gone.pdf.extraction.md"},
        ],
    }

    def _make_args(self, json_flag=False):
        from unittest.mock import MagicMock
        args = MagicMock()
        args.json = json_flag
        args.fix = False
        args.yes = True
        args.verbose = False
        return args

    def _make_preflight_mock(self, MockChecker):
        from unittest.mock import MagicMock
        result = MagicMock()
        result.fixable_failures = []
        result.critical_failures = []
        result.can_proceed.return_value = True
        result.is_healthy.return_value = True
        result.warnings = []
        instance = MagicMock()
        instance.run.return_value = result
        MockChecker.return_value = instance
        return result

    def test_doctor_prints_integrity_section_inside_project(self, tmp_path, capsys):
        from unittest.mock import patch, MagicMock
        from carta import cli

        cfg_file = tmp_path / ".carta" / "config.yaml"
        cfg_file.parent.mkdir()
        cfg_file.write_text(
            "project_name: test\nqdrant_url: http://localhost:6333\n"
        )

        with patch("carta.cli.find_config", return_value=cfg_file), \
             patch("carta.embed.integrity.scan_corpus_integrity",
                   return_value=self._ISSUES_REPORT) as mock_scan, \
             patch("carta.install.preflight.PreflightChecker") as MockChecker, \
             patch("carta.install.auto_fix.AutoInstaller"):
            self._make_preflight_mock(MockChecker)
            try:
                cli.cmd_doctor(self._make_args())
            except SystemExit:
                pass

        out = capsys.readouterr().out
        assert "Corpus integrity" in out
        assert "readme" in out
        assert "docs/scan.pdf" in out
        assert "carta embed --repair" in out

    def test_doctor_integrity_clean(self, tmp_path, capsys):
        from unittest.mock import patch
        from carta import cli

        cfg_file = tmp_path / ".carta" / "config.yaml"
        cfg_file.parent.mkdir()
        cfg_file.write_text(
            "project_name: test\nqdrant_url: http://localhost:6333\n"
        )

        with patch("carta.cli.find_config", return_value=cfg_file), \
             patch("carta.embed.integrity.scan_corpus_integrity",
                   return_value=self._CLEAN_REPORT), \
             patch("carta.install.preflight.PreflightChecker") as MockChecker, \
             patch("carta.install.auto_fix.AutoInstaller"):
            self._make_preflight_mock(MockChecker)
            try:
                cli.cmd_doctor(self._make_args())
            except SystemExit:
                pass

        out = capsys.readouterr().out
        assert "Corpus integrity" in out
        assert "no issues found" in out
        assert "carta embed --repair" not in out

    def test_doctor_reports_visual_issues(self, tmp_path, capsys):
        """Visual-only issues (no _doc problems) must still surface + nudge repair."""
        from unittest.mock import patch
        from carta import cli

        cfg_file = tmp_path / ".carta" / "config.yaml"
        cfg_file.parent.mkdir()
        cfg_file.write_text(
            "project_name: test\nqdrant_url: http://localhost:6333\n"
        )

        with patch("carta.cli.find_config", return_value=cfg_file), \
             patch("carta.embed.integrity.scan_corpus_integrity",
                   return_value=self._VISUAL_ISSUES_REPORT), \
             patch("carta.install.preflight.PreflightChecker") as MockChecker, \
             patch("carta.install.auto_fix.AutoInstaller"):
            self._make_preflight_mock(MockChecker)
            try:
                cli.cmd_doctor(self._make_args())
            except SystemExit:
                pass

        out = capsys.readouterr().out
        assert "no issues found" not in out
        assert "docs/scan.pdf" in out   # visual count mismatch surfaced
        assert "docs/gone.pdf" in out   # orphaned visual surfaced
        assert "carta embed --repair" in out

    def test_doctor_stale_enrichment_gets_distinct_hint_not_repair(self, tmp_path, capsys):
        """Enrichment-stale issues can't be fixed by `--repair` (it needs
        human/Claude re-verification of the extraction against the changed
        source) — the blanket repair hint must not follow these lines."""
        from unittest.mock import patch
        from carta import cli

        cfg_file = tmp_path / ".carta" / "config.yaml"
        cfg_file.parent.mkdir()
        cfg_file.write_text(
            "project_name: test\nqdrant_url: http://localhost:6333\n"
        )

        with patch("carta.cli.find_config", return_value=cfg_file), \
             patch("carta.embed.integrity.scan_corpus_integrity",
                   return_value=self._STALE_ENRICHMENT_ONLY_REPORT), \
             patch("carta.install.preflight.PreflightChecker") as MockChecker, \
             patch("carta.install.auto_fix.AutoInstaller"):
            self._make_preflight_mock(MockChecker)
            try:
                cli.cmd_doctor(self._make_args())
            except SystemExit:
                pass

        out = capsys.readouterr().out
        assert "no issues found" not in out
        assert "docs/schematic.pdf" in out
        assert "re-verification" in out
        assert "carta embed --repair" not in out

    def test_doctor_orphaned_enrichment_gets_relocate_hint_not_repair(self, tmp_path, capsys):
        """A missing/renamed enrichment source needs relocating or re-pointing —
        `--repair` can't recreate a source that's gone, so it must not be hinted."""
        from unittest.mock import patch
        from carta import cli

        cfg_file = tmp_path / ".carta" / "config.yaml"
        cfg_file.parent.mkdir()
        cfg_file.write_text(
            "project_name: test\nqdrant_url: http://localhost:6333\n"
        )

        with patch("carta.cli.find_config", return_value=cfg_file), \
             patch("carta.embed.integrity.scan_corpus_integrity",
                   return_value=self._ORPHANED_ENRICHMENT_ONLY_REPORT), \
             patch("carta.install.preflight.PreflightChecker") as MockChecker, \
             patch("carta.install.auto_fix.AutoInstaller"):
            self._make_preflight_mock(MockChecker)
            try:
                cli.cmd_doctor(self._make_args())
            except SystemExit:
                pass

        out = capsys.readouterr().out
        assert "no issues found" not in out
        assert "docs/gone.pdf" in out
        assert "docs/gone.pdf.extraction.md" in out
        assert "relocat" in out or "re-point" in out
        assert "carta embed --repair" not in out

    def test_doctor_outside_project(self, capsys):
        """find_config raises FileNotFoundError — doctor finishes, no integrity section."""
        from unittest.mock import patch
        from carta import cli

        with patch("carta.cli.find_config",
                   side_effect=FileNotFoundError("no config")), \
             patch("carta.install.preflight.PreflightChecker") as MockChecker, \
             patch("carta.install.auto_fix.AutoInstaller"):
            self._make_preflight_mock(MockChecker)
            try:
                cli.cmd_doctor(self._make_args())
            except SystemExit:
                pass

        out = capsys.readouterr().out
        assert "Corpus integrity" not in out

    def test_doctor_integrity_scan_error(self, tmp_path, capsys):
        """scan_corpus_integrity raises — doctor prints 'check skipped' and does not crash."""
        from unittest.mock import patch
        from carta import cli

        cfg_file = tmp_path / ".carta" / "config.yaml"
        cfg_file.parent.mkdir()
        cfg_file.write_text(
            "project_name: test\nqdrant_url: http://localhost:6333\n"
        )

        with patch("carta.cli.find_config", return_value=cfg_file), \
             patch("carta.embed.integrity.scan_corpus_integrity",
                   side_effect=RuntimeError("qdrant unreachable")), \
             patch("carta.install.preflight.PreflightChecker") as MockChecker, \
             patch("carta.install.auto_fix.AutoInstaller"):
            self._make_preflight_mock(MockChecker)
            try:
                cli.cmd_doctor(self._make_args())
            except SystemExit:
                pass

        out = capsys.readouterr().out
        assert "check skipped" in out

    def test_doctor_json_includes_corpus_integrity(self, tmp_path, capsys):
        """With --json, corpus_integrity key is merged into the single JSON document."""
        import json
        from unittest.mock import patch, MagicMock
        from carta import cli

        cfg_file = tmp_path / ".carta" / "config.yaml"
        cfg_file.parent.mkdir()
        cfg_file.write_text(
            "project_name: test\nqdrant_url: http://localhost:6333\n"
        )

        preflight_dict = {
            "status": "healthy",
            "can_proceed": True,
            "summary": {"total": 1, "passed": 1, "failed": 0,
                        "warnings": 0, "skipped": 0, "fixable": 0},
            "checks": [],
        }

        with patch("carta.cli.find_config", return_value=cfg_file), \
             patch("carta.embed.integrity.scan_corpus_integrity",
                   return_value=self._ISSUES_REPORT), \
             patch("carta.install.preflight.PreflightChecker") as MockChecker, \
             patch("carta.install.auto_fix.AutoInstaller"):
            mock_result = MagicMock()
            mock_result.fixable_failures = []
            mock_result.critical_failures = []
            mock_result.can_proceed.return_value = True
            mock_result.is_healthy.return_value = True
            mock_result.warnings = []
            mock_result.to_dict.return_value = preflight_dict
            mock_result.to_json.return_value = json.dumps(preflight_dict)
            instance = MagicMock()
            instance.run.return_value = mock_result
            MockChecker.return_value = instance
            try:
                cli.cmd_doctor(self._make_args(json_flag=True))
            except SystemExit:
                pass

        out = capsys.readouterr().out
        parsed = json.loads(out)
        assert "corpus_integrity" in parsed
        assert "slug_collisions" in parsed["corpus_integrity"]
        assert "readme" in parsed["corpus_integrity"]["slug_collisions"]


class TestDoctorIntegrityJsonScanError:
    """JSON mode must emit exactly one valid JSON document even when the
    integrity scan fails — empty stdout would break consumers."""

    def test_json_scan_error_still_emits_json(self, tmp_path, capsys):
        import json
        from unittest.mock import MagicMock, patch
        from carta import cli

        cfg_file = tmp_path / ".carta" / "config.yaml"
        cfg_file.parent.mkdir()
        cfg_file.write_text(
            "project_name: test\nqdrant_url: http://localhost:6333\n"
        )

        with patch("carta.cli.find_config", return_value=cfg_file), \
             patch("carta.embed.integrity.scan_corpus_integrity",
                   side_effect=RuntimeError("qdrant unreachable")), \
             patch("carta.install.preflight.PreflightChecker") as MockChecker, \
             patch("carta.install.auto_fix.AutoInstaller"):
            result = MagicMock()
            result.fixable_failures = []
            result.critical_failures = []
            result.can_proceed.return_value = True
            result.is_healthy.return_value = True
            result.warnings = []
            result.to_dict.return_value = {"checks": []}
            MockChecker.return_value.run.return_value = result

            args = MagicMock()
            args.json = True
            args.fix = False
            args.yes = True
            args.verbose = False
            try:
                cli.cmd_doctor(args)
            except SystemExit:
                pass

        out = capsys.readouterr().out
        doc = json.loads(out)
        assert doc["corpus_integrity"] == {"skipped": "qdrant unreachable"}


class TestDoctorJsonOutsideProject:
    def test_json_outside_project_emits_preflight_only(self, capsys):
        import json
        from unittest.mock import MagicMock, patch
        from carta import cli

        with patch("carta.cli.find_config", side_effect=FileNotFoundError("no project")), \
             patch("carta.install.preflight.PreflightChecker") as MockChecker, \
             patch("carta.install.auto_fix.AutoInstaller"):
            result = MagicMock()
            result.fixable_failures = []
            result.critical_failures = []
            result.can_proceed.return_value = True
            result.is_healthy.return_value = True
            result.warnings = []
            result.to_json.return_value = '{"checks": []}'
            MockChecker.return_value.run.return_value = result

            args = MagicMock()
            args.json = True
            args.fix = False
            args.yes = True
            args.verbose = False
            try:
                cli.cmd_doctor(args)
            except SystemExit:
                pass

        doc = json.loads(capsys.readouterr().out)
        assert "corpus_integrity" not in doc

    def test_json_stdout_stays_parseable_when_a_fix_runs(self, capsys):
        """A fixable failure runs the installer, which narrates to stdout. In --json
        mode that narration must go to stderr, or stdout is not JSON (#185: the
        wheel smoke job parses it)."""
        import json
        from unittest.mock import MagicMock, patch
        from carta import cli

        def noisy_fix_all(_result):
            print("Attempting to fix: qdrant_running")
            return {"qdrant_running": False}

        with patch("carta.cli.find_config", side_effect=FileNotFoundError("no project")), \
             patch("carta.install.preflight.PreflightChecker") as MockChecker, \
             patch("carta.install.auto_fix.AutoInstaller") as MockInstaller:
            result = MagicMock()
            result.fixable_failures = [MagicMock()]
            result.critical_failures = []
            result.can_proceed.return_value = True
            result.warnings = []
            result.to_json.return_value = '{"checks": []}'
            MockChecker.return_value.run.return_value = result
            MockInstaller.return_value.fix_all.side_effect = noisy_fix_all

            args = MagicMock()
            args.json = True
            args.fix = False
            args.yes = True
            args.verbose = False
            try:
                cli.cmd_doctor(args)
            except SystemExit:
                pass

        captured = capsys.readouterr()
        assert json.loads(captured.out) == {"checks": []}
        assert "Attempting to fix" in captured.err


class TestCmdStatus:
    """carta status: current project detail + other-project list."""

    def _project(self, tmp_path, name):
        root = tmp_path / name
        (root / ".carta" / "sidecars").mkdir(parents=True)
        (root / ".carta" / "config.yaml").write_text(
            f"project_name: {name}\nqdrant_url: http://localhost:6333\n"
        )
        return root

    def test_status_in_project_shows_detail_and_registers(self, tmp_path, monkeypatch, capsys):
        import argparse
        import json
        from carta.cli import cmd_status
        monkeypatch.setenv("CARTA_HOME", str(tmp_path / "home"))
        root = self._project(tmp_path, "alpha")
        monkeypatch.chdir(root)
        cmd_status(argparse.Namespace(check=False, json=False))
        out = capsys.readouterr().out
        assert "carta · alpha" in out
        reg = json.loads((tmp_path / "home" / "registry.json").read_text())
        assert any(e["name"] == "alpha" for e in reg["projects"].values())

    def test_status_lists_other_projects(self, tmp_path, monkeypatch, capsys):
        import argparse
        from carta.cli import cmd_status
        from carta.registry import register_project
        monkeypatch.setenv("CARTA_HOME", str(tmp_path / "home"))
        other = self._project(tmp_path, "beta")
        register_project(other, "beta", "http://localhost:6333", now=5.0)
        current = self._project(tmp_path, "alpha")
        monkeypatch.chdir(current)
        cmd_status(argparse.Namespace(check=False, json=False))
        out = capsys.readouterr().out
        assert "carta · alpha" in out
        assert "Other projects (1):" in out
        assert "beta" in out

    def test_status_outside_project_empty_registry(self, tmp_path, monkeypatch, capsys):
        import argparse
        from carta.cli import cmd_status
        monkeypatch.setenv("CARTA_HOME", str(tmp_path / "home"))
        empty = tmp_path / "nowhere"
        empty.mkdir()
        monkeypatch.chdir(empty)
        cmd_status(argparse.Namespace(check=False, json=False))
        out = capsys.readouterr().out
        assert "Not inside a carta project" in out

    def test_status_json_output(self, tmp_path, monkeypatch, capsys):
        import argparse
        import json
        from carta.cli import cmd_status
        monkeypatch.setenv("CARTA_HOME", str(tmp_path / "home"))
        root = self._project(tmp_path, "alpha")
        monkeypatch.chdir(root)
        cmd_status(argparse.Namespace(check=False, json=True))
        doc = json.loads(capsys.readouterr().out)
        assert doc["current"]["name"] == "alpha"
        assert doc["checked"] is False
        assert isinstance(doc["others"], list)

    def test_status_command_registered_in_help(self):
        result = run_carta(["status", "--help"])
        assert result.returncode == 0
        assert "--check" in result.stdout
        assert "--json" in result.stdout

    def test_status_outside_project_with_registered_others(self, tmp_path, monkeypatch, capsys):
        import argparse
        from carta.cli import cmd_status
        from carta.registry import register_project
        monkeypatch.setenv("CARTA_HOME", str(tmp_path / "home"))
        other = self._project(tmp_path, "gamma")
        register_project(other, "gamma", "http://localhost:6333", now=9.0)
        empty = tmp_path / "nowhere"
        empty.mkdir()
        monkeypatch.chdir(empty)
        cmd_status(argparse.Namespace(check=False, json=False))
        out = capsys.readouterr().out
        assert "Other projects (1):" in out
        assert "gamma" in out
        assert "carta ·" not in out  # no current-project header outside a project

    def test_status_json_outside_project(self, tmp_path, monkeypatch, capsys):
        import argparse
        import json
        from carta.cli import cmd_status
        monkeypatch.setenv("CARTA_HOME", str(tmp_path / "home"))
        empty = tmp_path / "nowhere"
        empty.mkdir()
        monkeypatch.chdir(empty)
        cmd_status(argparse.Namespace(check=False, json=True))
        doc = json.loads(capsys.readouterr().out)
        assert doc["current"] is None
        assert doc["others"] == []
        assert doc["checked"] is False


def test_cmd_hook_check_warn_only_exits_zero(tmp_path, monkeypatch, capsys):
    import carta.cli as cli
    from carta.hook.stale_scan import StaleFinding, StaleScanResult

    cfg_path = tmp_path / ".carta" / "config.yaml"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text("")  # contents irrelevant; load_config is patched

    cfg = {"hooks": {"stale_scan": {"enabled": True, "block_on_stale": False}}}
    monkeypatch.setattr(cli, "find_config", lambda: cfg_path)
    monkeypatch.setattr("carta.config.load_config", lambda p: cfg)
    monkeypatch.setattr("carta.hook.stale_scan.collect_staged", lambda r, c: [object()])
    result = StaleScanResult(findings=[StaleFinding("docs/a.md", "## A", "snip", "docs/b.md", 0.9)], scanned=1)
    monkeypatch.setattr("carta.hook.stale_scan.run_stale_scan", lambda r, c, d: result)

    args = type("A", (), {"command": "hook", "hook_action": "check", "stage": "pre-commit"})()
    with pytest.raises(SystemExit) as exc:
        cli.cmd_hook(args)
    assert exc.value.code == 0
    assert "may be stale" in capsys.readouterr().err


def test_cmd_hook_check_block_on_stale_exits_one(tmp_path, monkeypatch):
    import carta.cli as cli
    from carta.hook.stale_scan import StaleFinding, StaleScanResult

    cfg_path = tmp_path / ".carta" / "config.yaml"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text("")
    cfg = {"hooks": {"stale_scan": {"enabled": True, "block_on_stale": True}}}
    monkeypatch.setattr(cli, "find_config", lambda: cfg_path)
    monkeypatch.setattr("carta.config.load_config", lambda p: cfg)
    monkeypatch.setattr("carta.hook.stale_scan.collect_staged", lambda r, c: [object()])
    result = StaleScanResult(findings=[StaleFinding("docs/a.md", "## A", "s", "docs/b.md", 0.9)], scanned=1)
    monkeypatch.setattr("carta.hook.stale_scan.run_stale_scan", lambda r, c, d: result)

    args = type("A", (), {"command": "hook", "hook_action": "check", "stage": "pre-commit"})()
    with pytest.raises(SystemExit) as exc:
        cli.cmd_hook(args)
    assert exc.value.code == 1


def test_cmd_hook_check_disabled_exits_zero(tmp_path, monkeypatch):
    import carta.cli as cli
    cfg_path = tmp_path / ".carta" / "config.yaml"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text("")
    cfg = {"hooks": {"stale_scan": {"enabled": False}}}
    monkeypatch.setattr(cli, "find_config", lambda: cfg_path)
    monkeypatch.setattr("carta.config.load_config", lambda p: cfg)

    args = type("A", (), {"command": "hook", "hook_action": "check", "stage": "pre-commit"})()
    with pytest.raises(SystemExit) as exc:
        cli.cmd_hook(args)
    assert exc.value.code == 0


def test_cmd_hook_install_uses_git_root_not_carta_config(tmp_path):
    """install works in a plain git repo (no carta init) — repo root from git."""
    import subprocess
    import carta.cli as cli

    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, timeout=120)
    args = type("A", (), {"command": "hook", "hook_action": "install", "stage": "pre-push", "uninstall": False})()
    # cmd_hook resolves the repo root via `git rev-parse` from cwd
    import os
    cwd = os.getcwd()
    try:
        os.chdir(tmp_path)
        cli.cmd_hook(args)  # returns (no SystemExit) on success
    finally:
        os.chdir(cwd)
    assert (tmp_path / ".git" / "hooks" / "pre-push").exists()


def test_cmd_hook_check_diff_uses_collect_range(tmp_path, monkeypatch, capsys):
    import carta.cli as cli
    from carta.hook.stale_scan import StaleFinding, StaleScanResult

    cfg_path = tmp_path / ".carta" / "config.yaml"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text("")
    cfg = {"hooks": {"stale_scan": {"enabled": True, "block_on_stale": False}}}
    monkeypatch.setattr(cli, "find_config", lambda: cfg_path)
    monkeypatch.setattr("carta.config.load_config", lambda p: cfg)

    captured = {}
    def fake_collect_range(repo_root, c, range_spec):
        captured["range_spec"] = range_spec
        return [object()]
    monkeypatch.setattr("carta.hook.stale_scan.collect_range", fake_collect_range)
    monkeypatch.setattr("carta.hook.stale_scan.collect_staged", lambda r, c: (_ for _ in ()).throw(AssertionError("collect_staged should not be called")))
    monkeypatch.setattr("carta.hook.stale_scan.collect_pushed", lambda r, c, s: (_ for _ in ()).throw(AssertionError("collect_pushed should not be called")))
    result = StaleScanResult(findings=[StaleFinding("docs/a.md", "## A", "snip", "docs/b.md", 0.9)], scanned=1)
    monkeypatch.setattr("carta.hook.stale_scan.run_stale_scan", lambda r, c, d: result)

    args = type("A", (), {"command": "hook", "hook_action": "check", "stage": "pre-push",
                          "diff": "origin/main...HEAD", "fail_on_stale": False})()
    with pytest.raises(SystemExit) as exc:
        cli.cmd_hook(args)
    assert exc.value.code == 0
    assert captured["range_spec"] == "origin/main...HEAD"
    assert "may be stale" in capsys.readouterr().err


def test_cmd_hook_check_diff_default_range(tmp_path, monkeypatch):
    import carta.cli as cli
    from carta.hook.stale_scan import StaleScanResult

    cfg_path = tmp_path / ".carta" / "config.yaml"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text("")
    cfg = {"hooks": {"stale_scan": {"enabled": True, "block_on_stale": False}}}
    monkeypatch.setattr(cli, "find_config", lambda: cfg_path)
    monkeypatch.setattr("carta.config.load_config", lambda p: cfg)

    captured = {}
    def fake_collect_range(repo_root, c, range_spec):
        captured["range_spec"] = range_spec
        return [object()]
    monkeypatch.setattr("carta.hook.stale_scan.collect_range", fake_collect_range)
    monkeypatch.setattr("carta.hook.stale_scan.run_stale_scan", lambda r, c, d: StaleScanResult(scanned=1))

    args = type("A", (), {"command": "hook", "hook_action": "check", "stage": "pre-push",
                          "diff": "", "fail_on_stale": False})()
    with pytest.raises(SystemExit) as exc:
        cli.cmd_hook(args)
    assert exc.value.code == 0
    assert captured["range_spec"] == "main...HEAD"


def test_cmd_hook_check_diff_fail_on_stale_exits_one(tmp_path, monkeypatch):
    import carta.cli as cli
    from carta.hook.stale_scan import StaleFinding, StaleScanResult

    cfg_path = tmp_path / ".carta" / "config.yaml"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text("")
    cfg = {"hooks": {"stale_scan": {"enabled": True, "block_on_stale": False}}}
    monkeypatch.setattr(cli, "find_config", lambda: cfg_path)
    monkeypatch.setattr("carta.config.load_config", lambda p: cfg)
    monkeypatch.setattr("carta.hook.stale_scan.collect_range", lambda r, c, rng: [object()])
    result = StaleScanResult(findings=[StaleFinding("docs/a.md", "## A", "s", "docs/b.md", 0.9)], scanned=1)
    monkeypatch.setattr("carta.hook.stale_scan.run_stale_scan", lambda r, c, d: result)

    args = type("A", (), {"command": "hook", "hook_action": "check", "stage": "pre-push",
                          "diff": "origin/main...HEAD", "fail_on_stale": True})()
    with pytest.raises(SystemExit) as exc:
        cli.cmd_hook(args)
    assert exc.value.code == 1


def test_cmd_hook_check_diff_no_findings_exits_zero(tmp_path, monkeypatch):
    import carta.cli as cli
    from carta.hook.stale_scan import StaleScanResult

    cfg_path = tmp_path / ".carta" / "config.yaml"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text("")
    cfg = {"hooks": {"stale_scan": {"enabled": True, "block_on_stale": False}}}
    monkeypatch.setattr(cli, "find_config", lambda: cfg_path)
    monkeypatch.setattr("carta.config.load_config", lambda p: cfg)
    monkeypatch.setattr("carta.hook.stale_scan.collect_range", lambda r, c, rng: [object()])
    monkeypatch.setattr("carta.hook.stale_scan.run_stale_scan", lambda r, c, d: StaleScanResult(findings=[], scanned=1))

    args = type("A", (), {"command": "hook", "hook_action": "check", "stage": "pre-push",
                          "diff": "origin/main...HEAD", "fail_on_stale": True})()
    with pytest.raises(SystemExit) as exc:
        cli.cmd_hook(args)
    assert exc.value.code == 0


def test_cmd_embed_exits_nonzero_on_failed_or_partial(tmp_path):
    """A bulk embed that reports failed/partial files must warn and exit non-zero
    so an proj-a run can never report false-green (audit CA-1/4/7)."""
    from unittest.mock import patch
    from carta import cli

    cfg_file = tmp_path / ".carta" / "config.yaml"
    cfg_file.parent.mkdir()
    cfg_file.write_text("project_name: test\nqdrant_url: http://localhost:6333\n")

    cfg = {"project_name": "test", "qdrant_url": "http://localhost:6333",
           "modules": {"doc_embed": True}, "embed": {}}
    summary = {"embedded": 2, "skipped": 0, "extraction_failed": 0,
               "failed": ["bad.md"], "partial": [], "errors": [], "timed_out": []}
    args = type("A", (), {"repair": False, "visual": False, "files": None,
                          "timeout": None, "no_tune": True})()

    with patch("carta.cli.find_config", return_value=cfg_file), \
         patch("carta.config.load_config", return_value=cfg), \
         patch("carta.registry.register_project"), \
         patch("carta.cli._maybe_tune_workers", side_effect=lambda c, skip=False: c), \
         patch("carta.embed.orchestrator.run_embed", return_value=summary), \
         patch("carta.cli._notify_if_update"):
        with pytest.raises(SystemExit) as exc:
            cli.cmd_embed(args)
    assert exc.value.code == 1


class TestCmdFocus:
    def _cfg(self, tmp_path):
        return {"modules": {"doc_search": True}, "project_name": "p",
                "qdrant_url": "http://localhost:6333", "embed": {}}

    def test_outline_mode_prints_sections(self, tmp_path, capsys):
        import argparse
        from unittest.mock import patch
        from carta import cli
        outline = [{"score": 0.0, "source": "imu.pdf", "page": 1,
                    "section_heading": "Cover", "excerpt": "", "type": "outline"}]
        args = argparse.Namespace(source="imu.pdf", query=[], limit=15)
        with patch("carta.cli.find_config", return_value=tmp_path / ".carta" / "config.yaml"), \
             patch("carta.config.load_config", return_value=self._cfg(tmp_path)), \
             patch("carta.search.focus.run_focus", return_value=outline):
            cli.cmd_focus(args)
        out = capsys.readouterr().out
        assert "Outline of imu.pdf" in out and "Cover" in out

    def test_deep_mode_writes_image_and_prints_path(self, tmp_path, capsys):
        import argparse, base64
        from unittest.mock import patch
        from carta import cli
        (tmp_path / ".carta").mkdir()
        hits = [{"score": 0.9, "source": "imu.pdf", "page": 47,
                 "section_heading": "Gyro", "excerpt": "regs",
                 "type": "visual", "image_b64": base64.b64encode(b"PNG").decode()}]
        args = argparse.Namespace(source="imu.pdf", query=["gyro", "regs"], limit=15)
        with patch("carta.cli.find_config", return_value=tmp_path / ".carta" / "config.yaml"), \
             patch("carta.config.load_config", return_value=self._cfg(tmp_path)), \
             patch("carta.search.focus.run_focus", return_value=hits):
            cli.cmd_focus(args)
        out = capsys.readouterr().out
        assert "p.47" in out and "Gyro" in out
        img = tmp_path / ".carta" / "cache" / "focus" / "imu-p47.png"
        assert img.is_file() and img.read_bytes() == b"PNG"
        assert str(img) in out


class TestCmdSearchAnchors:
    def test_search_shows_page_when_present_omits_when_absent(self, tmp_path, capsys):
        import argparse
        from unittest.mock import patch
        from carta import cli
        results = [
            {"score": 0.8, "source": "docs/imu.pdf", "excerpt": "regs",
             "doc_type": "", "type": "text", "page": 47, "section_heading": "6.3 Gyro"},
            {"score": 0.7, "source": "docs/readme.md", "excerpt": "intro",
             "doc_type": "", "type": "text", "page": None, "section_heading": ""},
        ]
        args = argparse.Namespace(query=["gyro"], hops=0)
        with patch("carta.cli.find_config", return_value=tmp_path / ".carta" / "config.yaml"), \
             patch("carta.config.load_config", return_value={"modules": {"doc_search": True}}), \
             patch("carta.search.search.run_search", return_value=results):
            cli.cmd_search(args)
        lines = [l for l in capsys.readouterr().out.splitlines() if l.startswith("[")]
        assert "p.47" in lines[0] and "6.3 Gyro" in lines[0]
        assert "p." not in lines[1]   # no page -> no "p.N" noise on broad results

    def test_search_prints_runner_up_passages_under_their_result(self, tmp_path, capsys):
        """#153: the extra chunks of a file are shown, indented, below its result line."""
        import argparse
        from unittest.mock import patch
        from carta import cli
        results = [
            {"score": 0.8, "source": "docs/spec.md", "excerpt": "loose match", "doc_type": "",
             "type": "text", "page": None, "section_heading": "",
             "passages": [{"excerpt": "the answer", "page": 4, "section_heading": "Cutoff"}]},
            {"score": 0.7, "source": "docs/other.md", "excerpt": "o", "doc_type": "",
             "type": "text", "page": None, "section_heading": ""},
        ]
        args = argparse.Namespace(query=["x"], hops=0)
        with patch("carta.cli.find_config", return_value=tmp_path / ".carta" / "config.yaml"), \
             patch("carta.config.load_config", return_value={"modules": {"doc_search": True}}), \
             patch("carta.search.search.run_search", return_value=results):
            cli.cmd_search(args)
        lines = capsys.readouterr().out.splitlines()
        i = next(n for n, l in enumerate(lines) if "docs/spec.md" in l)
        assert lines[i + 1].startswith("    ") and "the answer" in lines[i + 1]
        assert "p.4" in lines[i + 1] and "Cutoff" in lines[i + 1]
        assert "docs/other.md" in lines[i + 2]

    def test_search_marks_ocr_visual_hits_with_caveat(self, tmp_path, capsys):
        import argparse
        from unittest.mock import patch
        from carta import cli
        results = [
            {"score": 0.8, "source": "docs/board.pdf", "excerpt": "32M Hz", "doc_type": "image_description",
             "type": "text", "page": 3, "section_heading": "", "text_source": "ocr_visual"},
            {"score": 0.7, "source": "docs/spec.md", "excerpt": "intro", "doc_type": "",
             "type": "text", "page": 2, "section_heading": "Intro", "text_source": "text_layer"},
        ]
        args = argparse.Namespace(query=["x"], hops=0)
        with patch("carta.cli.find_config", return_value=tmp_path / ".carta" / "config.yaml"), \
             patch("carta.config.load_config", return_value={"modules": {"doc_search": True}}), \
             patch("carta.search.search.run_search", return_value=results):
            cli.cmd_search(args)
        lines = [l for l in capsys.readouterr().out.splitlines() if l.startswith("[")]
        assert "OCR" in lines[0] and "carta focus" in lines[0]   # doubted hit caveated
        assert "OCR" not in lines[1]                              # trusted hit clean


def test_cmd_claude_md_check_prints_json(tmp_path, monkeypatch, capsys):
    import json
    from carta import cli

    cfg_path = tmp_path / ".carta" / "config.yaml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text("project_name: demo\n", encoding="utf-8")

    monkeypatch.setattr(cli, "find_config", lambda: cfg_path)
    monkeypatch.setattr("carta.config.load_config", lambda p: {"project_name": "demo"})
    monkeypatch.setattr(
        "carta.hook.claude_md.scan_claude_md",
        lambda repo_root, cfg, **kw: {"scanned": True, "findings": [], "skipped_pinned": 0,
                                      "skipped_unchanged": 0, "judge_calls": 0},
    )

    args = type("A", (), {"claude_md_action": "check"})()
    with pytest.raises(SystemExit) as ex:
        cli.cmd_claude_md(args)
    assert ex.value.code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["scanned"] is True


def test_cmd_claude_md_record_prints_json(tmp_path, monkeypatch, capsys):
    import json
    from carta import cli

    cfg_path = tmp_path / ".carta" / "config.yaml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text("project_name: demo\n", encoding="utf-8")

    monkeypatch.setattr(cli, "find_config", lambda: cfg_path)
    monkeypatch.setattr("carta.config.load_config", lambda p: {"project_name": "demo"})

    record_calls = []

    def _fake_record_sync(repo_root, now_iso):
        record_calls.append((repo_root, now_iso))
        return {}

    monkeypatch.setattr("carta.hook.claude_md.record_sync", _fake_record_sync)

    args = type("A", (), {"claude_md_action": "record"})()
    with pytest.raises(SystemExit) as ex:
        cli.cmd_claude_md(args)
    assert ex.value.code == 0
    assert len(record_calls) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["recorded"] is True
    assert "last_synced" in payload


def test_cmd_claude_md_record_fail_open(tmp_path, monkeypatch, capsys):
    """record_sync failure must not propagate — exit 0 with recorded:False envelope."""
    import json
    from carta import cli

    cfg_path = tmp_path / ".carta" / "config.yaml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text("project_name: demo\n", encoding="utf-8")

    monkeypatch.setattr(cli, "find_config", lambda: cfg_path)
    monkeypatch.setattr("carta.config.load_config", lambda p: {"project_name": "demo"})
    monkeypatch.setattr(
        "carta.hook.claude_md.record_sync",
        lambda repo_root, now_iso: (_ for _ in ()).throw(OSError("permission denied")),
    )

    args = type("A", (), {"claude_md_action": "record"})()
    with pytest.raises(SystemExit) as ex:
        cli.cmd_claude_md(args)
    assert ex.value.code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["recorded"] is False
    assert "reason" in payload


def test_hook_check_emits_claude_md_nudge(tmp_path, capsys):
    from carta.cli import _maybe_claude_md_nudge

    (tmp_path / "CLAUDE.md").write_text("# x\n", encoding="utf-8")
    result = type("R", (), {"scanned": 2})()
    _maybe_claude_md_nudge(result, {"claude_md_nudge": True}, tmp_path)

    err = capsys.readouterr().err
    assert "CLAUDE.md may need a sync" in err


def test_hook_check_nudge_silent_when_disabled(tmp_path, capsys):
    from carta.cli import _maybe_claude_md_nudge

    (tmp_path / "CLAUDE.md").write_text("# x\n", encoding="utf-8")
    result = type("R", (), {"scanned": 2})()
    _maybe_claude_md_nudge(result, {"claude_md_nudge": False}, tmp_path)

    assert "sync" not in capsys.readouterr().err


def test_cmd_import_registers_project(tmp_path, monkeypatch):
    """cmd_import must register the imported project so `carta status` lists it
    system-wide without first cd-ing into it (#80)."""
    import argparse
    from unittest.mock import patch
    from carta import cli

    monkeypatch.chdir(tmp_path)  # fresh-machine path: carta_dir = ./.carta
    fake_summary = {
        "project": "myproj", "restored": [], "sidecars_written": 0,
        "qdrant_url": "http://localhost:6333",
    }
    args = argparse.Namespace(bundle=str(tmp_path / "b.tar.gz"), project=None, force=False)

    with patch("carta.cli.find_config", side_effect=FileNotFoundError), \
         patch("carta.share.run_import", return_value=fake_summary), \
         patch("carta.registry.register_project") as reg:
        cli.cmd_import(args)

    assert reg.called, "import must register the project"
    assert Path(reg.call_args.args[0]) == tmp_path        # repo_root = carta_dir.parent
    assert reg.call_args.args[1] == "myproj"              # project name from summary


def test_flag_command_lifecycle(tmp_path):
    """carta flag: flag -> list -> clear -> list-empty, plus the missing-path error exit."""
    (tmp_path / ".carta").mkdir()
    (tmp_path / ".carta" / "config.yaml").write_text(
        "project_name: t\nqdrant_url: http://localhost:6333\n", encoding="utf-8"
    )
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "x.md").write_text("# hello\n", encoding="utf-8")

    result = run_carta(["flag", "docs/x.md", "--reason", "r"], cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "flagged high-priority" in result.stdout

    result = run_carta(["flag"], cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "docs/x.md" in result.stdout

    result = run_carta(["flag", "docs/x.md", "--clear"], cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "cleared" in result.stdout

    result = run_carta(["flag"], cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "no flagged documents" in result.stdout

    result = run_carta(["flag", "docs/missing.pdf", "--reason", "r"], cwd=tmp_path)
    assert result.returncode == 1
    assert "error" in result.stderr.lower()


class TestDoctorRetiredConfigKeys:
    """doctor names config keys Carta no longer reads (#190), in one line."""

    def _write(self, tmp_path, extra):
        import yaml
        cfg_path = tmp_path / ".carta" / "config.yaml"
        cfg_path.parent.mkdir(parents=True)
        cfg_path.write_text(yaml.dump({"project_name": "p", "qdrant_url": "http://q", **extra}))
        return cfg_path

    def test_prints_one_line_naming_retired_keys(self, tmp_path, capsys):
        from carta.cli import _doctor_retired_config_keys
        cfg_path = self._write(tmp_path, {
            "embed": {"classification": {"text_threshold": 0.7},
                      "chunking": {"preserve_tables": True}}})
        found = _doctor_retired_config_keys(cfg_path, quiet=False)
        assert found == ["embed.classification", "embed.chunking.preserve_tables"]
        out = capsys.readouterr().out.strip().splitlines()
        assert len(out) == 1
        assert "embed.classification" in out[0] and "embed.chunking.preserve_tables" in out[0]

    def test_silent_when_clean_or_quiet(self, tmp_path, capsys):
        from carta.cli import _doctor_retired_config_keys
        assert _doctor_retired_config_keys(self._write(tmp_path, {}), quiet=False) == []
        assert capsys.readouterr().out == ""

    def test_quiet_returns_keys_without_printing(self, tmp_path, capsys):
        from carta.cli import _doctor_retired_config_keys
        cfg_path = self._write(tmp_path, {"cross_project_recall": {"scope": ["quirk"]}})
        assert _doctor_retired_config_keys(cfg_path, quiet=True) == ["cross_project_recall.scope"]
        assert capsys.readouterr().out == ""

    def test_unreadable_config_never_raises(self, tmp_path):
        from carta.cli import _doctor_retired_config_keys
        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text(": not yaml : [")
        assert _doctor_retired_config_keys(cfg_path, quiet=False) == []


def test_every_subcommand_has_a_handler_and_every_handler_a_subcommand():
    """main() dispatches through carta.cli.COMMANDS (#191): a parser entry with
    no handler would print help and exit 1; a handler with no parser entry is
    unreachable."""
    import argparse

    from carta import cli

    parser = cli.build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    assert set(sub.choices) == set(cli.COMMANDS)
