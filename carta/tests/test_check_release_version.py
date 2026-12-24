"""scripts/check_release_version.py: the release workflow's version gate (#187)."""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "check_release_version.py"

if not SCRIPT.is_file():
    pytest.skip("scripts/ is not in this checkout (installed package)", allow_module_level=True)

_spec = importlib.util.spec_from_file_location("check_release_version", SCRIPT)
crv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(crv)


CHANGELOG = """\
# Changelog

## [Unreleased]

## [1.2.3] — 2030-01-02

**A lead sentence.**

### Fixed

- **A fix.** Detail (#1).

## [1.2.2] — 2030-01-01

- Older entry.
"""


def make_tree(root: Path, *, init="1.2.3", plugin="1.2.3", meta="1.2.3",
              entry="1.2.3", changelog=CHANGELOG) -> Path:
    (root / "carta").mkdir(parents=True)
    (root / "carta" / "__init__.py").write_text(
        "from carta._compat import x\n\n"
        f'__version__ = "{init}"\n')
    (root / ".claude-plugin").mkdir()
    (root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "carta-cc", "version": plugin}))
    (root / ".claude-plugin" / "marketplace.json").write_text(json.dumps({
        "name": "carta-cc",
        "metadata": {"version": meta},
        "plugins": [{"name": "carta-cc", "source": "./", "version": entry}],
    }))
    (root / "CHANGELOG.md").write_text(changelog)
    return root


def test_consistent_tree_passes(tmp_path):
    root = make_tree(tmp_path)
    errors, notes = crv.check(root, "1.2.3")
    assert errors == []
    assert notes.startswith("**A lead sentence.**")
    assert "- **A fix.** Detail (#1)." in notes
    assert "Older entry" not in notes
    assert "## [1.2.3]" not in notes


@pytest.mark.parametrize("field, label", [
    ("init", "carta/__init__.py"),
    ("plugin", ".claude-plugin/plugin.json"),
    ("meta", "metadata.version"),
    ("entry", "plugins[0].version"),
])
def test_each_version_file_mismatch_is_reported(tmp_path, field, label):
    root = make_tree(tmp_path, **{field: "1.2.2"})
    errors, _ = crv.check(root, "1.2.3")
    assert len(errors) == 1, errors
    assert label in errors[0]
    assert "1.2.2" in errors[0]


def test_missing_changelog_section_fails(tmp_path):
    root = make_tree(tmp_path, changelog=CHANGELOG.replace("## [1.2.3]", "## [Unreleased-ish]"))
    errors, notes = crv.check(root, "1.2.3")
    assert any("CHANGELOG.md" in e and "## [1.2.3]" in e for e in errors)
    assert notes is None


def test_empty_changelog_section_fails(tmp_path):
    root = make_tree(tmp_path, changelog="# Changelog\n\n## [1.2.3] — 2030-01-02\n\n## [1.2.2]\n- x\n")
    errors, _ = crv.check(root, "1.2.3")
    assert any("empty" in e for e in errors)


def test_version_prefix_does_not_match_longer_version(tmp_path):
    # "## [1.2.30]" must not satisfy a check for 1.2.3.
    root = make_tree(tmp_path, changelog=CHANGELOG.replace("## [1.2.3]", "## [1.2.30]"))
    errors, _ = crv.check(root, "1.2.3")
    assert any("CHANGELOG.md" in e for e in errors)


def test_last_section_runs_to_end_of_file(tmp_path):
    root = make_tree(tmp_path, init="1.2.2", plugin="1.2.2", meta="1.2.2", entry="1.2.2")
    errors, notes = crv.check(root, "1.2.2")
    assert errors == []
    assert notes == "- Older entry."


def test_missing_file_is_an_error_not_a_crash(tmp_path):
    root = make_tree(tmp_path)
    (root / ".claude-plugin" / "plugin.json").unlink()
    errors, _ = crv.check(root, "1.2.3")
    assert any("plugin.json" in e for e in errors)


@pytest.mark.parametrize("raw, expected", [
    ("v1.2.3", "1.2.3"),
    ("1.2.3", "1.2.3"),
    ("v0.21.0rc1", "0.21.0rc1"),
])
def test_normalize_version_accepts_tags(raw, expected):
    assert crv.normalize_version(raw) == expected


@pytest.mark.parametrize("raw", ["", "v1.2", "release-1.2.3", "1.2.3; rm -rf /", "v1.2.3\n"])
def test_normalize_version_rejects_garbage(raw):
    with pytest.raises(ValueError):
        crv.normalize_version(raw)


def test_cli_writes_notes_and_exits_zero(tmp_path):
    root = make_tree(tmp_path / "repo")
    notes_out = tmp_path / "notes.md"
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "v1.2.3", "--root", str(root),
         "--notes-out", str(notes_out)],
        capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert notes_out.read_text().startswith("**A lead sentence.**")


def test_cli_exits_nonzero_and_lists_every_error(tmp_path):
    root = make_tree(tmp_path / "repo", init="1.0.0", plugin="1.0.0")
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "v1.2.3", "--root", str(root)],
        capture_output=True, text=True)
    assert proc.returncode == 1
    assert "carta/__init__.py" in proc.stderr
    assert "plugin.json" in proc.stderr


def test_cli_rejects_bad_tag(tmp_path):
    root = make_tree(tmp_path / "repo")
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "latest", "--root", str(root)],
        capture_output=True, text=True)
    assert proc.returncode == 2


def test_this_checkout_is_release_consistent():
    """The version files and CHANGELOG in the repo agree with each other.

    A bump PR that misses one file (or the CHANGELOG heading) fails here, in
    the PR's CI, rather than at tag time.
    """
    init = (REPO / "carta" / "__init__.py").read_text()
    version = crv.read_init_version(init)
    errors, _ = crv.check(REPO, version)
    assert errors == []
