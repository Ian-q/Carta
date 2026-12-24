"""The wheel must carry the non-Python files the installed tool copies out."""
import fnmatch
import subprocess
import sys
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _package_data() -> list[str]:
    data = tomllib.loads((REPO / "pyproject.toml").read_text())
    return data["tool"]["setuptools"]["package-data"]["carta"]


def test_hook_scripts_are_packaged():
    """`carta init` and `carta doctor --fix` copy these out of the installed package.
    Without them in package-data a wheel install has nothing to copy, and doctor
    reports a dead recall hook as not fixable."""
    patterns = _package_data()
    scripts = sorted((REPO / "carta" / "hooks").glob("*.sh"))
    assert scripts, "no hook scripts found in carta/hooks"
    for s in scripts:
        rel = s.relative_to(REPO / "carta").as_posix()
        assert any(fnmatch.fnmatch(rel, p) for p in patterns), f"{rel} is not in package-data"


def test_skills_are_packaged():
    patterns = _package_data()
    for s in (REPO / "carta" / "skills").glob("*/SKILL.md"):
        rel = s.relative_to(REPO / "carta").as_posix()
        assert any(fnmatch.fnmatch(rel, p) for p in patterns), rel


def _pyproject() -> dict:
    return tomllib.loads((REPO / "pyproject.toml").read_text())


def test_every_runtime_data_file_is_packaged():
    """Every tracked non-Python file under carta/ (tests excepted) must reach the
    wheel. A file left out works from a checkout and fails only once installed --
    e.g. the supersession eval's cases file and the `carta eval` example sets (#185)."""
    patterns = _package_data()
    tracked = subprocess.run(["git", "ls-files", "carta"], cwd=REPO, check=True,
                             capture_output=True, text=True).stdout.split()
    missing = []
    for path in tracked:
        rel = Path(path).relative_to("carta")
        if rel.suffix == ".py" or rel.name == ".gitkeep" or "tests" in rel.parts:
            continue
        if not any(fnmatch.fnmatch(rel.as_posix(), p) for p in patterns):
            missing.append(rel.as_posix())
    assert not missing, f"not in package-data: {missing}"


def test_requires_python_is_311_or_newer():
    """Python 3.10 is end of life (#188)."""
    assert _pyproject()["project"]["requires-python"] == ">=3.11"


def test_psutil_is_an_optional_extra():
    """The memory preflight imports psutil when present and skips without it; the
    dependency is declared as an extra so it is installable by name (#185)."""
    extras = _pyproject()["project"]["optional-dependencies"]
    assert any(d.startswith("psutil") for d in extras["visual"])
