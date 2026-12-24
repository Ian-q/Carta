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
