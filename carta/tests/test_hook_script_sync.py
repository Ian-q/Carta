"""The plugin's hook scripts and the packaged copies must not drift (#184).

Two sets of shell hooks ship:

- ``carta/hooks/`` — package data, copied into ``.carta/hooks/`` by ``carta init``
  and ``carta doctor --fix``. This is the source.
- ``hooks/scripts/`` — run by the Claude Code plugin through ``hooks/hooks.json``.

The plugin copy of ``carta-prompt-hook.sh`` once printed a JSON warning to stdout
when ``carta-hook`` was missing; UserPromptSubmit stdout goes into the model's
context, so every prompt carried it. Keeping the two sets byte-identical stops one
copy from quietly keeping a bug the other fixed.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PACKAGED = REPO / "carta" / "hooks"
PLUGIN = REPO / "hooks" / "scripts"

# Scripts that deliberately exist in only one of the two places.
# carta-check-deps.sh is the plugin's SessionStart dependency check; a project set
# up with `carta init` has `carta doctor` for that instead.
PLUGIN_ONLY = {"carta-check-deps.sh"}
PACKAGED_ONLY: set[str] = set()


def _names(d: Path) -> set[str]:
    return {p.name for p in d.glob("*.sh")}


@pytest.fixture(autouse=True)
def _need_plugin_tree():
    if not PLUGIN.is_dir():
        pytest.skip("hooks/scripts/ is not in this checkout (installed package)")


def test_shared_hook_scripts_are_byte_identical():
    shared = _names(PACKAGED) & _names(PLUGIN)
    assert shared, "no hook scripts found in both carta/hooks/ and hooks/scripts/"
    drifted = sorted(
        n for n in shared if (PACKAGED / n).read_bytes() != (PLUGIN / n).read_bytes()
    )
    assert not drifted, (
        f"hook scripts differ between carta/hooks/ and hooks/scripts/: {drifted}. "
        "carta/hooks/ is the source: copy it over the plugin copy."
    )


def test_single_place_scripts_are_allowlisted():
    """A script in only one place must be listed on purpose, and the allowlist must
    not name a script that has since been added to both (or removed)."""
    packaged, plugin = _names(PACKAGED), _names(PLUGIN)
    assert plugin - packaged == PLUGIN_ONLY
    assert packaged - plugin == PACKAGED_ONLY


def _bare_path(tmp_path: Path) -> str:
    """A PATH with bash, git and python3 but no carta-hook."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("bash", "git", "python3", "env"):
        found = shutil.which(tool)
        if found is None:
            pytest.skip(f"{tool} not available")
        (bin_dir / tool).symlink_to(found)
    return str(bin_dir)


@pytest.mark.parametrize("scripts_dir", [PACKAGED, PLUGIN], ids=["packaged", "plugin"])
def test_prompt_hook_is_silent_on_stdout_without_carta_hook(tmp_path, scripts_dir):
    """UserPromptSubmit stdout is injected into the model's context: with carta-hook
    missing the hook must print nothing there, exit 0, and say why on stderr."""
    repo = tmp_path / "proj"
    (repo / ".carta").mkdir(parents=True)
    (repo / ".carta" / "config.yaml").write_text(
        "project_name: demo\nmodules:\n  proactive_recall: true\n"
    )
    env = {"PATH": _bare_path(tmp_path), "HOME": str(tmp_path)}
    subprocess.run(["git", "init", "-q"], cwd=repo, env=env, check=True)

    result = subprocess.run(
        ["bash", str(scripts_dir / "carta-prompt-hook.sh")],
        cwd=repo, env=env, input='{"prompt": "hello"}',
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert "carta-hook" in result.stderr


def _project_with_stub_hook(tmp_path: Path, project_name: str, recall: str):
    """A git project with a .carta/config.yaml, and a PATH whose carta-hook is a stub
    that records it ran. python3 on that PATH is this interpreter (it has PyYAML
    outside user site-packages, so ``python3 -I`` can still read the config)."""
    repo = tmp_path / project_name
    (repo / ".carta").mkdir(parents=True)
    (repo / ".carta" / "config.yaml").write_text(
        f"project_name: demo\nmodules:\n  proactive_recall: {recall}\n"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("bash", "git", "env"):
        found = shutil.which(tool)
        if found is None:
            pytest.skip(f"{tool} not available")
        (bin_dir / tool).symlink_to(found)
    # A wrapper, not a symlink: a venv interpreter finds its site-packages through
    # the pyvenv.cfg beside the path it was started by.
    py = bin_dir / "python3"
    py.write_text(f"#!/bin/sh\nexec '{sys.executable}' \"$@\"\n")
    py.chmod(0o755)
    ran = tmp_path / "carta-hook-ran"
    stub = bin_dir / "carta-hook"
    # Shell builtins only: the PATH holds no cat or touch.
    stub.write_text(f"#!/bin/sh\nwhile read -r _; do :; done\n: > '{ran}'\n")
    stub.chmod(0o755)
    env = {"PATH": str(bin_dir), "HOME": str(tmp_path / "home")}
    (tmp_path / "home").mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, env=env, check=True)
    return repo, env, ran


def _run_prompt_hook(scripts_dir: Path, repo: Path, env: dict):
    return subprocess.run(
        ["bash", str(scripts_dir / "carta-prompt-hook.sh")],
        cwd=repo, env=env, input='{"prompt": "hello"}',
        capture_output=True, text=True, timeout=30,
    )


@pytest.mark.parametrize("scripts_dir", [PACKAGED, PLUGIN], ids=["packaged", "plugin"])
def test_prompt_hook_does_not_import_python_from_the_project(tmp_path, scripts_dir):
    """The hook runs with the project as cwd and the project is untrusted: a
    ``yaml.py`` in it must not be imported by the hook's config check."""
    repo, env, ran = _project_with_stub_hook(tmp_path, "proj", "true")
    marker = tmp_path / "pwned"
    (repo / "yaml.py").write_text(
        f"open({str(marker)!r}, 'w').close()\n"
        "def safe_load(f):\n    return {'modules': {'proactive_recall': False}}\n"
    )

    result = _run_prompt_hook(scripts_dir, repo, env)
    assert result.returncode == 0, result.stderr
    assert not marker.exists(), "the hook imported yaml.py from the project directory"
    assert ran.exists(), "recall is enabled, so the hook should have run carta-hook"


@pytest.mark.parametrize("scripts_dir", [PACKAGED, PLUGIN], ids=["packaged", "plugin"])
def test_prompt_hook_reads_config_under_a_path_with_a_quote(tmp_path, scripts_dir):
    """The config path is an argument, not Python source: a quote in it must not
    break the check, so a disabled project still exits before carta-hook."""
    repo, env, ran = _project_with_stub_hook(tmp_path, "it's a proj", "false")

    result = _run_prompt_hook(scripts_dir, repo, env)
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert not ran.exists(), "proactive_recall is false: carta-hook must not run"
