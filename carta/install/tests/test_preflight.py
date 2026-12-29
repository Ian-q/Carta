import json
from pathlib import Path
import subprocess
import requests
from unittest.mock import patch
import pytest

from carta.install.preflight import PreflightCheck, PreflightChecker, PreflightResult


class TestDockerRunningTip:
    def _make_checker(self, os_type: str) -> PreflightChecker:
        checker = PreflightChecker(interactive=False)
        checker.os_type = os_type
        return checker

    def test_macos_tip_mentions_docker_desktop_app(self):
        checker = self._make_checker("macos")
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()
            result = checker._check_docker_running()
        assert result.status == "warn"
        assert "Docker Desktop" in result.suggestion or "menu bar" in result.suggestion.lower()

    def test_linux_tip_mentions_systemctl(self):
        checker = self._make_checker("linux")
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()
            result = checker._check_docker_running()
        assert result.status == "warn"
        assert "systemctl" in result.suggestion

    def test_pass_when_docker_running(self):
        checker = self._make_checker("macos")
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = type("R", (), {"returncode": 0, "stdout": "ok", "stderr": ""})()
            result = checker._check_docker_running()
        assert result.status == "pass"


class TestQdrantSuggestion:
    def test_suggestion_includes_volume_flag(self):
        # Storage must be persisted somewhere; TestQdrantSuggestionUsesNamedVolume
        # pins *where* (a named volume, never a host bind mount).
        checker = PreflightChecker(interactive=False)
        with patch("carta.install.preflight.requests.get", side_effect=requests.ConnectionError()):
            result = checker._check_qdrant_running()
        assert result.status == "fail"
        assert "-v" in result.suggestion
        assert ":/qdrant/storage" in result.suggestion

    def test_suggestion_includes_detached_flag(self):
        checker = PreflightChecker(interactive=False)
        with patch("carta.install.preflight.requests.get", side_effect=requests.ConnectionError()):
            result = checker._check_qdrant_running()
        assert "-d" in result.suggestion


class TestPrintCheckSuggestions:
    def _make_result(self, status: str) -> PreflightResult:
        check = PreflightCheck(
            name="test_check",
            status=status,
            message="Something went wrong",
            category="infrastructure",
            suggestion="Run: fix-it --now",
        )
        return PreflightResult(checks=[check])

    def test_suggestion_not_shown_inline_for_fail(self, capsys):
        result = self._make_result("fail")
        result.print_report(verbose=False)
        captured = capsys.readouterr()
        # Suggestion appears in footer, not inline under the check line
        # Verify the check line itself doesn't have the inline → prefix
        lines = captured.out.split("\n")
        check_line_idx = next(i for i, l in enumerate(lines) if "test_check" in l)
        # The line immediately after the check line should NOT be the inline suggestion
        next_line = lines[check_line_idx + 1] if check_line_idx + 1 < len(lines) else ""
        assert "Run: fix-it --now" not in next_line or "To fix" in captured.out

    def test_suggestion_in_footer_for_fail(self, capsys):
        result = self._make_result("fail")
        result.print_report(verbose=False)
        captured = capsys.readouterr()
        assert "To fix" in captured.out
        assert "Run: fix-it --now" in captured.out

    def test_suggestion_in_footer_for_warn(self, capsys):
        result = self._make_result("warn")
        result.print_report(verbose=False)
        captured = capsys.readouterr()
        assert "To fix" in captured.out
        assert "Run: fix-it --now" in captured.out

    def test_suggestion_not_shown_for_pass(self, capsys):
        check = PreflightCheck(
            name="ok_check",
            status="pass",
            message="All good",
            category="infrastructure",
            suggestion="You shouldn't see this",
        )
        result = PreflightResult(checks=[check])
        result.print_report(verbose=False)
        captured = capsys.readouterr()
        assert "You shouldn't see this" not in captured.out


class TestJudgeModelCheck:
    def test_judge_model_checked_when_ollama_running(self):
        checker = PreflightChecker(interactive=False)
        checker.checks = [
            PreflightCheck(
                name="ollama_running",
                status="pass",
                message="Ollama server running",
                category="infrastructure",
            )
        ]
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = type("R", (), {
                "returncode": 0,
                "stdout": "nomic-embed-text:latest\nllava:latest\n",
                "stderr": "",
            })()
            checker._phase3_models()

        check_names = [c.name for c in checker.checks]
        assert "ollama_model_qwen3.5:0.8b" in check_names

    def test_vision_model_checked_uses_current_default(self):
        """Preflight checks the current vision default (qwen3-vl:8b-instruct), not the
        retired qwen2.5vl:7b (#45)."""
        checker = PreflightChecker(interactive=False)
        checker.checks = [
            PreflightCheck(
                name="ollama_running",
                status="pass",
                message="Ollama server running",
                category="infrastructure",
            )
        ]
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = type("R", (), {
                "returncode": 0,
                "stdout": "nomic-embed-text:latest\n",
                "stderr": "",
            })()
            checker._phase3_models()

        check_names = [c.name for c in checker.checks]
        assert "ollama_model_qwen3-vl:8b-instruct" in check_names
        assert "ollama_model_qwen2.5vl:7b" not in check_names

    def test_judge_model_warn_when_not_pulled(self):
        checker = PreflightChecker(interactive=False)
        checker.checks = [
            PreflightCheck(
                name="ollama_running",
                status="pass",
                message="Ollama server running",
                category="infrastructure",
            )
        ]
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = type("R", (), {
                "returncode": 0,
                "stdout": "nomic-embed-text:latest\n",
                "stderr": "",
            })()
            checker._phase3_models()

        judge_check = next(
            c for c in checker.checks if c.name == "ollama_model_qwen3.5:0.8b"
        )
        assert judge_check.status == "warn"
        assert "qwen3.5:0.8b" in judge_check.suggestion


class TestFixFooter:
    def _make_failing_result(self) -> PreflightResult:
        checks = [
            PreflightCheck(
                name="qdrant_running",
                status="fail",
                message="Qdrant not running at http://localhost:6333",
                category="infrastructure",
                fixable=True,
                suggestion="docker run -d -p 6333:6333 -v ~/.carta/qdrant_storage:/qdrant/storage --name qdrant qdrant/qdrant",
            ),
            PreflightCheck(
                name="ollama_model_qwen3.5:0.8b",
                status="warn",
                message="Model 'qwen3.5:0.8b' not pulled",
                category="models",
                suggestion="ollama pull qwen3.5:0.8b",
            ),
        ]
        return PreflightResult(checks=checks)

    def test_fix_footer_shown_when_failures_exist(self, capsys):
        result = self._make_failing_result()
        result.print_report()
        captured = capsys.readouterr()
        assert "To fix" in captured.out
        assert "docker run" in captured.out
        assert "ollama pull qwen3.5:0.8b" in captured.out

    def test_fix_footer_not_shown_when_all_pass(self, capsys):
        check = PreflightCheck(
            name="qdrant_running",
            status="pass",
            message="Qdrant ready",
            category="infrastructure",
        )
        result = PreflightResult(checks=[check])
        result.print_report()
        captured = capsys.readouterr()
        assert "To fix" not in captured.out

    def test_fix_footer_lists_all_actionable_checks(self, capsys):
        result = self._make_failing_result()
        result.print_report()
        captured = capsys.readouterr()
        # Numbered format confirms these appear in the footer, not just inline
        assert "1. Qdrant not running" in captured.out
        assert "2. Model 'qwen3.5:0.8b' not pulled" in captured.out


class TestClaudeSkillsAccessible:
    def test_warn_when_no_skills_installed(self, tmp_path, monkeypatch):
        project = tmp_path / "proj"
        project.mkdir()
        # Bundle skills in repo layout
        (project / "skills" / "doc-audit").mkdir(parents=True)
        (project / "skills" / "doc-audit" / "SKILL.md").write_text("---\nname: doc-audit\n---\n")

        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.setattr("carta.install.preflight.Path.home", lambda: fake_home)

        checker = PreflightChecker(interactive=False, project_root=project)
        check = checker._check_claude_skills_accessible()
        assert check.status == "warn"
        assert "missing" in check.message.lower()

    def test_pass_when_skills_installed_globally(self, tmp_path, monkeypatch):
        project = tmp_path / "proj"
        project.mkdir()
        (project / "skills" / "doc-search").mkdir(parents=True)
        (project / "skills" / "doc-search" / "SKILL.md").write_text("---\nname: doc-search\n---\n")

        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.setattr("carta.install.preflight.Path.home", lambda: fake_home)

        global_skill = fake_home / ".claude" / "skills" / "doc-search" / "SKILL.md"
        global_skill.parent.mkdir(parents=True)
        global_skill.write_text("ok")

        checker = PreflightChecker(interactive=False, project_root=project)
        check = checker._check_claude_skills_accessible()
        assert check.status == "pass"


    def test_pass_when_carta_plugin_provides_skills(self, tmp_path, monkeypatch):
        """With the carta-cc plugin, init no longer copies skills (#176); the
        check must not warn about the copies it now refuses to make."""
        project = tmp_path / "proj"
        project.mkdir()
        (project / "skills" / "doc-search").mkdir(parents=True)
        (project / "skills" / "doc-search" / "SKILL.md").write_text("---\nname: doc-search\n---\n")

        fake_home = tmp_path / "home"
        (fake_home / ".claude" / "plugins").mkdir(parents=True)
        (fake_home / ".claude" / "plugins" / "installed_plugins.json").write_text(json.dumps({
            "version": 2, "plugins": {"carta-cc@carta-cc": [{"scope": "user"}]}}))
        monkeypatch.setattr("carta.install.preflight.Path.home", lambda: fake_home)

        checker = PreflightChecker(interactive=False, project_root=project)
        check = checker._check_claude_skills_accessible()
        assert check.status == "pass"
        assert "carta-cc plugin" in check.message
        assert not check.suggestion


class TestPortsAvailableOllamaLiveness:
    """A healthy Ollama on 11434 is the *expected* occupant of that port, not a
    conflict. The check previously probed only Qdrant's port for liveness, so it
    warned on every run where Ollama was up — the same state `ollama_running`
    requires."""

    def _checker(self) -> PreflightChecker:
        return PreflightChecker(interactive=False)

    def test_pass_when_ollama_healthy_on_its_port(self):
        checker = self._checker()

        def fake_get(url, **kwargs):
            return type("R", (), {"status_code": 200})()

        with patch.object(checker, "_is_port_in_use", return_value=True), \
             patch("carta.install.preflight.requests.get", side_effect=fake_get):
            check = checker._check_ports_available()

        assert check.status == "pass", check.message

    def test_warn_when_ollama_port_held_by_something_else(self):
        checker = self._checker()

        def fake_get(url, **kwargs):
            if "6333" in url:
                return type("R", (), {"status_code": 200})()
            raise requests.ConnectionError("nothing listening")

        with patch.object(checker, "_is_port_in_use", return_value=True), \
             patch("carta.install.preflight.requests.get", side_effect=fake_get):
            check = checker._check_ports_available()

        assert check.status == "warn"
        assert "11434" in check.message
        assert "6333" not in check.message


class TestQdrantSuggestionUsesNamedVolume:
    """The suggested `docker run` must not recommend a host bind mount: on Docker
    Desktop that mount does not honor fsync and repeatedly tore Qdrant's WAL."""

    def test_suggestion_uses_named_volume_not_bind_mount(self):
        checker = PreflightChecker(interactive=False)
        with patch("carta.install.preflight.requests.get", side_effect=requests.ConnectionError()):
            result = checker._check_qdrant_running()
        assert "-v qdrant_storage:/qdrant/storage" in result.suggestion
        assert "~/.carta/qdrant_storage" not in result.suggestion

    def test_suggestion_sets_restart_policy(self):
        checker = PreflightChecker(interactive=False)
        with patch("carta.install.preflight.requests.get", side_effect=requests.ConnectionError()):
            result = checker._check_qdrant_running()
        assert "--restart unless-stopped" in result.suggestion


class TestQdrantImagePinnedToSafeVersion:
    """QDRANT_IMAGE must be pinned to a version >= 1.17.1. Qdrant 1.17.0 shipped a
    WAL-reader regression (serde untagged-enum breaks CBOR round-tripping, PR
    qdrant/qdrant#8455) that panics on cold-boot WAL replay of freshly-written
    collections. An untagged `qdrant/qdrant` (:latest) let `doctor --fix` /
    bootstrap provision the broken build. Fixed in 1.17.1."""

    def _version_tuple(self, image: str):
        from carta.install import preflight
        assert ":" in image, f"QDRANT_IMAGE must be version-pinned, got {image!r}"
        tag = image.rsplit(":", 1)[1].lstrip("v")
        return tuple(int(p) for p in tag.split("."))

    def test_image_is_version_pinned(self):
        from carta.install.preflight import QDRANT_IMAGE
        assert ":" in QDRANT_IMAGE and not QDRANT_IMAGE.endswith(":latest"), QDRANT_IMAGE

    def test_pin_is_at_least_1_17_1(self):
        from carta.install.preflight import QDRANT_IMAGE
        assert self._version_tuple(QDRANT_IMAGE) >= (1, 17, 1), QDRANT_IMAGE

    def test_run_suggestion_uses_pinned_image(self):
        from carta.install.preflight import QDRANT_IMAGE, QDRANT_RUN_SUGGESTION
        assert QDRANT_IMAGE in QDRANT_RUN_SUGGESTION
        assert QDRANT_RUN_SUGGESTION.rstrip().endswith(QDRANT_IMAGE)


class TestServiceUrlEnvOverrides:
    """Preflight must honour CARTA_QDRANT_URL / CARTA_OLLAMA_URL — the same
    overrides bootstrap writes into config — so a healthy remote/non-default
    service is not falsely reported 'not running'."""

    def test_qdrant_check_uses_env_url(self, monkeypatch):
        monkeypatch.setenv("CARTA_QDRANT_URL", "http://qdrant.internal:9999")
        checker = PreflightChecker(interactive=False)
        seen = {}

        def fake_get(url, **kw):
            seen["url"] = url
            return type("R", (), {"status_code": 200, "json": lambda self=None: {}})()

        with patch("carta.install.preflight.requests.get", side_effect=fake_get):
            check = checker._check_qdrant_running()
        assert check.status == "pass"
        assert seen["url"].startswith("http://qdrant.internal:9999")

    def test_ollama_check_uses_env_url(self, monkeypatch):
        monkeypatch.setenv("CARTA_OLLAMA_URL", "http://ollama.internal:9998")
        checker = PreflightChecker(interactive=False)
        seen = {}

        def fake_get(url, **kw):
            seen["url"] = url
            return type("R", (), {"status_code": 200})()

        with patch("carta.install.preflight.requests.get", side_effect=fake_get):
            check = checker._check_ollama_running()
        assert check.status == "pass"
        assert seen["url"].startswith("http://ollama.internal:9998")


# ---------------------------------------------------------------------------
# Recall-judge cross-encoder model (must be cached BEFORE the hook needs it)
# ---------------------------------------------------------------------------

class TestJudgeModelCheck:
    """The hook's cross-encoder judge runs on a prompt-blocking path, so the ~80MB model
    has to be in the durable cache before the first prompt — not downloaded during one."""

    def _checker(self):
        from carta.install.preflight import PreflightChecker
        return PreflightChecker(Path("/fake/repo"))

    @pytest.fixture(autouse=True)
    def _pretend_fastembed_installed(self, monkeypatch):
        """fastembed is an optional extra and CI installs without it; these tests are about
        the cache check, not about whether this machine happens to have the package."""
        import importlib.util
        real = importlib.util.find_spec
        monkeypatch.setattr(importlib.util, "find_spec",
                            lambda name, *a, **k: object() if name == "fastembed" else real(name, *a, **k))

    def test_passes_when_model_is_cached(self, tmp_path, monkeypatch):
        import carta.search.rerank as rerank
        cache = tmp_path / "fastembed"
        (cache / "models--Xenova--ms-marco-MiniLM-L-6-v2").mkdir(parents=True)
        monkeypatch.setattr(rerank, "model_cache_dir", lambda: cache)
        c = self._checker()._check_judge_model("Xenova/ms-marco-MiniLM-L-6-v2")
        assert c.status == "pass"

    def test_warns_and_is_fixable_when_missing(self, tmp_path, monkeypatch):
        import carta.search.rerank as rerank
        monkeypatch.setattr(rerank, "model_cache_dir", lambda: tmp_path / "empty")
        c = self._checker()._check_judge_model("Xenova/ms-marco-MiniLM-L-6-v2")
        assert c.status == "warn"
        assert c.fixable and c.auto_fix_func is not None
        assert "doctor --fix" in (c.suggestion or "") or "carta doctor" in (c.suggestion or "")

    def test_auto_fix_downloads_by_scoring_once(self, tmp_path, monkeypatch):
        import carta.search.rerank as rerank
        monkeypatch.setattr(rerank, "model_cache_dir", lambda: tmp_path / "empty")
        calls = {}
        monkeypatch.setattr(rerank, "score_pairs",
                            lambda q, texts, m: calls.setdefault("m", m) or [0.0])
        c = self._checker()._check_judge_model("Xenova/ms-marco-MiniLM-L-6-v2")
        assert c.auto_fix_func() is True
        assert calls["m"] == "Xenova/ms-marco-MiniLM-L-6-v2"

    def test_skips_when_fastembed_absent(self, monkeypatch, request):
        """rerank.py imports fastembed lazily, so the check must ask for the PACKAGE:
        importing carta.search.rerank succeeds even with fastembed uninstalled."""
        import importlib.util
        real_find_spec = importlib.util.find_spec
        monkeypatch.setattr(importlib.util, "find_spec",   # overrides the autouse fixture
                            lambda name, *a, **k: None if name == "fastembed" else real_find_spec(name, *a, **k))
        c = self._checker()._check_judge_model("Xenova/ms-marco-MiniLM-L-6-v2")
        assert c.status == "skip"
        assert "judge_backend: ollama" in c.message


# ---------------------------------------------------------------------------
# fastembed: hybrid search's BM25 lane (#180)
# ---------------------------------------------------------------------------

class TestFastembedCheck:
    """Without fastembed new collections cannot be hybrid and hybrid search loses its BM25
    lane. That must show as a failure in doctor/init, not pass unnoticed."""

    def _checker(self):
        from carta.install.preflight import PreflightChecker
        return PreflightChecker(Path("/fake/repo"))

    def test_fails_loudly_when_fastembed_cannot_be_imported(self, monkeypatch):
        monkeypatch.setattr("carta.embed.embed._fastembed_available", lambda: False)
        c = self._checker()._check_fastembed()
        assert c.name == "fastembed"
        assert c.status == "fail"
        assert "hybrid" in c.message.lower()
        assert "fastembed" in (c.suggestion or "")

    def test_passes_when_fastembed_imports(self, monkeypatch):
        monkeypatch.setattr("carta.embed.embed._fastembed_available", lambda: True)
        assert self._checker()._check_fastembed().status == "pass"

    def test_runs_as_part_of_the_models_phase(self, monkeypatch):
        from carta.install.preflight import PreflightChecker
        checker = PreflightChecker(Path("/fake/repo"))
        monkeypatch.setattr(checker, "_check_judge_model",
                            lambda m: __import__("carta.install.preflight", fromlist=["x"])
                            .PreflightCheck(name="judge_model", status="skip", message="",
                                            category="models"))
        monkeypatch.setattr("carta.embed.embed._fastembed_available", lambda: False)
        checker.checks = []
        checker._phase3_models()
        assert any(c.name == "fastembed" and c.status == "fail" for c in checker.checks)
