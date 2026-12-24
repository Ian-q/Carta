"""`carta status` collapses git worktrees under their main project (#175).

Worktrees share the main checkout's collections and their committed sidecars
lag it, so a row per worktree is noise. By default each main project row
carries a worktree count instead; `--worktrees` lists them.
"""

import argparse
import json
import shutil
import subprocess

import pytest

from carta import status
from carta.cli import cmd_status
from carta.registry import register_project

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _project(root, name, url="http://qdrant.example:6333"):
    (root / ".carta" / "sidecars").mkdir(parents=True, exist_ok=True)
    (root / ".carta" / "config.yaml").write_text(f"project_name: {name}\nqdrant_url: {url}\n")
    return root


def _git(repo, *args):
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True, capture_output=True,
    )


def _repo_with_worktrees(base, name, n):
    """A git repo at base/name with a carta config and n linked worktrees that carry one."""
    repo = base / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    _project(repo, name)
    wts = []
    for i in range(n):
        wt = repo / ".worktrees" / f"feat-{i}"
        _git(repo, "worktree", "add", "-q", str(wt))
        _project(wt, name)
        wts.append(wt)
    return repo, wts


def _args(**kw):
    base = {"check": False, "json": True, "scan": None, "worktrees": False}
    base.update(kw)
    return argparse.Namespace(**base)


def _run_json(capsys, **kw):
    cmd_status(_args(**kw))
    return json.loads(capsys.readouterr().out)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CARTA_HOME", str(tmp_path / "carta-home"))
    monkeypatch.setenv("HOME", str(tmp_path))
    nowhere = tmp_path / "nowhere"
    nowhere.mkdir()
    monkeypatch.chdir(nowhere)
    return tmp_path


def test_worktree_layout_same_answer_from_main_and_linked(tmp_path):
    repo, (wt0, wt1) = _repo_with_worktrees(tmp_path, "alpha", 2)
    for where in (repo, wt0):
        main, linked = status.worktree_layout(where)
        assert main.resolve() == repo.resolve()
        assert [p.resolve() for p in linked] == [wt0.resolve(), wt1.resolve()]


def test_worktree_layout_non_git_dir(tmp_path):
    assert status.worktree_layout(tmp_path) == (None, [])


def test_worktrees_collapsed_by_default(home, capsys):
    repo, _ = _repo_with_worktrees(home, "alpha", 3)
    register_project(repo, "alpha", "http://qdrant.example:6333")
    doc = _run_json(capsys)
    (row,) = doc["others"]
    assert row["path"] == str(repo.resolve())
    assert row["worktrees"] == 3


def test_registered_worktree_is_collapsed_too(home, capsys):
    # Running any carta command inside a worktree registers it; it is still a worktree.
    repo, (wt0, _) = _repo_with_worktrees(home, "alpha", 2)
    register_project(wt0, "alpha", "http://qdrant.example:6333")
    doc = _run_json(capsys)
    (row,) = doc["others"]
    assert row["path"] == str(repo.resolve())
    assert row["worktrees"] == 2


def test_scan_does_not_resurface_worktrees(home, capsys):
    repo, _ = _repo_with_worktrees(home / "src", "alpha", 2)
    doc = _run_json(capsys, scan=str(home / "src"))
    (row,) = doc["others"]
    assert row["path"] == str(repo.resolve())
    assert row["worktrees"] == 2


def test_worktrees_flag_lists_them_after_their_main(home, capsys):
    repo, wts = _repo_with_worktrees(home, "alpha", 2)
    other = _project(home / "beta", "beta")
    register_project(other, "beta", "http://qdrant.example:6333", now=2)
    register_project(repo, "alpha", "http://qdrant.example:6333", now=1)
    doc = _run_json(capsys, worktrees=True)
    paths = [r["path"] for r in doc["others"]]
    assert paths == [str(other.resolve()), str(repo.resolve())] + [str(w.resolve()) for w in wts]
    for r in doc["others"][2:]:
        assert r["source"] == "worktree"
        assert r["worktree_of"] == str(repo.resolve())


def test_current_project_carries_worktree_count(home, capsys, monkeypatch):
    repo, _ = _repo_with_worktrees(home, "alpha", 2)
    monkeypatch.chdir(repo)
    doc = _run_json(capsys)
    assert doc["current"]["worktrees"] == 2
    assert doc["others"] == []


def test_inside_a_worktree_main_is_listed_and_siblings_collapse(home, capsys, monkeypatch):
    repo, (wt0, _wt1) = _repo_with_worktrees(home, "alpha", 2)
    monkeypatch.chdir(wt0)
    doc = _run_json(capsys)
    assert doc["current"]["path"] == str(wt0.resolve())
    (row,) = doc["others"]
    assert row["path"] == str(repo.resolve())
    assert row["worktrees"] == 2


def test_text_output_shows_count_and_hint(home, capsys):
    repo, _ = _repo_with_worktrees(home, "alpha", 3)
    register_project(repo, "alpha", "http://qdrant.example:6333")
    cmd_status(_args(json=False))
    out = capsys.readouterr().out
    assert "+3 worktrees" in out
    assert "--worktrees" in out
    assert "feat-0" not in out


def test_text_output_lists_worktrees_with_flag(home, capsys):
    repo, _ = _repo_with_worktrees(home, "alpha", 2)
    register_project(repo, "alpha", "http://qdrant.example:6333")
    cmd_status(_args(json=False, worktrees=True))
    out = capsys.readouterr().out
    assert "feat-0" in out and "feat-1" in out
    assert "[worktree]" in out


def test_worktrees_flag_in_help():
    from carta.tests.test_cli import run_carta
    result = run_carta(["status", "--help"])
    assert result.returncode == 0
    assert "--worktrees" in result.stdout


def _bare_with_worktrees(base, names):
    """A bare repo at base/alpha.git with one linked worktree per name, each with a config."""
    seed = base / "seed"
    seed.mkdir(parents=True)
    _git(seed, "init", "-q")
    _git(seed, "commit", "-q", "--allow-empty", "-m", "init")
    bare = base / "alpha.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(bare)],
                   check=True, capture_output=True)
    wts = []
    for n in names:
        wt = base / n
        _git(bare, "worktree", "add", "-q", "-b", f"br-{n}", str(wt))
        _project(wt, n)
        wts.append(wt)
    return bare, wts


def test_worktree_layout_bare_repo_has_no_main(tmp_path):
    bare, (a, b) = _bare_with_worktrees(tmp_path, ["a", "b"])
    main, linked = status.worktree_layout(a)
    assert main is None
    assert [p.resolve() for p in linked] == [a.resolve(), b.resolve()]


def test_bare_repo_worktrees_are_still_discovered(home, capsys):
    # #117 regression: a bare repo has no main checkout to collapse under, so its
    # worktrees must still be listed as their own rows, not dropped.
    bare, (a, b) = _bare_with_worktrees(home / "src", ["a", "b"])
    register_project(a, "a", "http://qdrant.example:6333")
    doc = _run_json(capsys)
    paths = sorted(r["path"] for r in doc["others"])
    assert paths == sorted([str(a.resolve()), str(b.resolve())])
    for r in doc["others"]:
        assert "worktree_of" not in r


def test_bare_repo_worktrees_discovered_from_inside_one(home, capsys, monkeypatch):
    bare, (a, b) = _bare_with_worktrees(home / "src", ["a", "b"])
    monkeypatch.chdir(a)
    doc = _run_json(capsys)
    assert doc["current"]["path"] == str(a.resolve())
    assert [r["path"] for r in doc["others"]] == [str(b.resolve())]


def test_current_worktree_names_its_main(home, capsys, monkeypatch):
    repo, (wt0, _wt1) = _repo_with_worktrees(home, "alpha", 2)
    monkeypatch.chdir(wt0)
    doc = _run_json(capsys)
    assert doc["current"]["worktree_of"] == str(repo.resolve())
