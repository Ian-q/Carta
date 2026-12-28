"""Whose project name it is: the name records in trust.json (carta/trust.py), and the
registry they are first filled from."""
import io
import json
import os
import subprocess
import sys

import pytest

from carta import registry, trust
from carta.tests.test_trust import (  # noqa: F401  (server is a fixture)
    G, Q, _prompt_hook, cfg_of, cli, kinds, project, server)
from carta.trust import QDRANT, UntrustedServer

pytestmark = pytest.mark.real_trust
LOCAL = "http://localhost:6333"


def old_registry(*entries):
    """The registry as Carta wrote it before the upgrade."""
    path = registry.registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": 1, "projects": {
        str(root): {"name": name, "qdrant_url": LOCAL, "last_seen": i}
        for i, (root, name) in enumerate(entries)}}))


def owner(name):
    return json.loads(trust.store_path().read_text())["names"][trust.same_name_key(name)]["owner"]


def text(root):
    return " ".join(p.text for p in trust.problems(cfg_of(root)))


# --- the registry file ------------------------------------------------------

def test_parallel_processes_lose_no_registry_entry(tmp_path):
    code = ("import sys; from carta.registry import register_project\n"
            "for i in range(15): register_project(f'{sys.argv[1]}/p{sys.argv[2]}-{i}', "
            "f'n{sys.argv[2]}-{i}', 'http://localhost:6333')")
    jobs = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path), str(n)])
            for n in range(6)]
    assert [j.wait(60) for j in jobs] == [0] * 6
    assert len(json.loads(registry.registry_path().read_text())["projects"]) == 90
    assert not list(registry.carta_home().glob("*.tmp"))


@pytest.mark.parametrize("damage", ['{"schema": 1, "proj', "[]", '{"projects": 3}', ""])
def test_a_damaged_registry_is_kept_and_nobody_gets_a_name(tmp_path, damage):
    root = project(tmp_path / "clone", "alpha")
    registry.registry_path().write_text(damage)
    registry.register_project(root, "alpha", LOCAL)
    assert registry.registry_path().read_text() == damage
    assert kinds(root) == {"project"} and "registry.json" in text(root)
    trust.approve_project(cfg_of(root))                 # a person can still say yes
    assert kinds(root) == set()


def test_a_registry_damaged_after_the_names_were_recorded_changes_nothing(tmp_path):
    mine, clone = project(tmp_path / "mine", "alpha"), project(tmp_path / "clone", "alpha")
    trust.claim(cfg_of(mine))
    registry.registry_path().write_text("{")
    assert kinds(mine) == set() and kinds(clone) == {"project"}


def test_orphan_purge_does_not_trust_a_damaged_registry(tmp_path):
    from carta.embed.orphans import _find_checkouts
    root = project(tmp_path / "p", "alpha", git=True)
    assert _find_checkouts(root, cfg_of(root)).listed
    registry.registry_path().write_text("{")
    assert not _find_checkouts(root, cfg_of(root)).listed


# --- filling the records at the upgrade -------------------------------------

def test_names_in_the_old_registry_belong_to_their_checkouts(tmp_path):
    mine, clone = project(tmp_path / "mine", "alpha"), project(tmp_path / "clone", "alpha")
    old_registry((mine, "alpha"))
    registry.register_project(clone, "alpha", LOCAL)    # `carta status`, the first command
    assert owner("alpha") == str(mine)
    assert kinds(mine) == set() and kinds(clone) == {"project"}


def test_deleted_worktrees_in_their_usual_folders_do_not_make_a_name_doubtful(tmp_path):
    main = project(tmp_path / "main", "alpha", git=True)
    old_registry((main, "alpha"), (main / ".claude" / "worktrees" / "gone", "alpha"),
                 (main / ".worktrees" / "gone", "alpha"))
    assert kinds(main) == set() and owner("alpha") == str(main)


def test_a_planted_worktree_record_does_not_win_a_name(tmp_path):
    """An unpacked archive can hold a .git folder that lists the user's moved project."""
    clone, moved_from = project(tmp_path / "clone", "alpha"), tmp_path / "old-place"
    record = clone / ".git" / "worktrees" / "x"
    record.mkdir(parents=True)
    (record / "gitdir").write_text(f"{moved_from}/.git\n")
    old_registry((moved_from, "alpha"), (clone, "alpha"))
    assert kinds(clone) == {"project"} and "old-place" in text(clone)


# --- deleting a damaged file, as its message suggests -----------------------

def test_deleting_a_damaged_registry_does_not_free_the_names(tmp_path):
    clone = project(tmp_path / "clone", "alpha")
    registry.registry_path().write_text("{")
    assert "delete it" in text(clone)
    registry.registry_path().unlink()
    registry.register_project(clone, "alpha", LOCAL)
    assert kinds(clone) == {"project"} and "deleted" in text(clone)


@pytest.mark.parametrize("registered", [True, False])
def test_deleting_the_store_does_not_free_the_names(tmp_path, registered):
    mine, clone = project(tmp_path / "mine", "alpha"), project(tmp_path / "clone", "alpha")
    trust.claim(cfg_of(mine))
    if registered:
        registry.register_project(mine, "alpha", LOCAL)
    trust.store_path().write_text("{")
    assert "delete it" in text(clone)
    trust.store_path().unlink()
    assert kinds(clone) == kinds(mine) == {"project"}   # the registry lists refused ones too
    assert "deleted" in text(clone) or str(mine) in text(clone)
    trust.approve_project(cfg_of(mine))
    assert kinds(mine) == set() and kinds(clone) == {"project"}


@pytest.mark.parametrize("writable", [True, False])
def test_a_listed_clone_does_not_become_owner_when_the_store_was_deleted(
        tmp_path, monkeypatch, writable):
    """`carta status` lists refused projects; the real owner may never have been listed."""
    mine, clone = project(tmp_path / "mine", "alpha"), project(tmp_path / "clone", "alpha")
    trust.claim(cfg_of(mine))
    registry.register_project(clone, "alpha", LOCAL)
    trust.store_path().unlink()
    if not writable:
        monkeypatch.setattr(trust, "seed_names", lambda: None)
    assert kinds(clone) == kinds(mine) == {"project"}
    assert "deleted" in text(clone) and "withdrawn" not in text(clone)
    trust.approve_project(cfg_of(mine))
    assert kinds(mine) == set() and kinds(clone) == {"project"}


@pytest.mark.parametrize("content", [
    '{"version": 1, "origins": {}, "projects": {}, "names": {}, "names_seeded": true}', "{"])
def test_a_store_that_was_only_read_is_missed_when_deleted(tmp_path, content):
    """Restored from a backup, say: this Carta has not written it."""
    root = project(tmp_path / "p", "alpha")
    trust.store_path().write_text(content)
    lock = trust.store_path().with_name("trust.json.lock")
    trust.problems(cfg_of(root))
    before = lock.stat().st_mtime_ns
    trust.problems(cfg_of(root))
    assert lock.stat().st_mtime_ns == before            # marked once, not per prompt
    trust.store_path().unlink()
    assert kinds(root) == {"project"}


def test_a_first_run_is_not_a_deletion(tmp_path):
    """An empty lock file is what a first writer has open before it writes."""
    root = project(tmp_path / "p", "alpha")
    old_registry((root, "alpha"))
    trust.store_path().with_name("trust.json.lock").touch()
    assert kinds(root) == set() and owner("alpha") == str(root)


def test_deleting_the_store_does_not_bring_back_a_revoked_server(tmp_path):
    from carta.sessions import consent
    consent._save({"/p": {"qdrant": Q, "ollama": G, "approved_at": 1}})
    assert trust.is_trusted(Q)
    trust._revoke([Q])
    trust.store_path().unlink()
    assert not trust.is_trusted(Q)


@pytest.mark.parametrize("names", [
    [], "x", None, {"alpha": 1}, {"alpha": {}}, {"alpha": {"owner": 3}}])
def test_a_malformed_names_section_is_a_problem(tmp_path, names):
    root = project(tmp_path / "p", "alpha")
    trust.seed_names()
    data = json.loads(trust.store_path().read_text())
    trust.store_path().write_text(json.dumps({**data, "names": names}))
    assert kinds(root) == {"store"} and "trust.json" in text(root)


def test_two_checkouts_with_one_name_are_both_asked_about(tmp_path):
    a, b = project(tmp_path / "a", "alpha"), project(tmp_path / "b", "alpha")
    old_registry((a, "alpha"), (b, "alpha"))
    assert kinds(a) == kinds(b) == {"project"}
    assert str(b) in text(a) and str(a) in text(b)
    trust.approve_project(cfg_of(a))
    assert kinds(a) == set() and owner("alpha") == str(a)
    assert kinds(b) == {"project"} and f"belongs to {a}" in text(b)


def test_a_clone_does_not_inherit_a_name_moved_away_before_the_upgrade(tmp_path):
    clone = project(tmp_path / "clone", "alpha")
    old_registry((tmp_path / "old-place", "alpha"), (clone, "alpha"))
    assert kinds(clone) == {"project"} and "old-place" in text(clone)


# --- claims -----------------------------------------------------------------

def test_a_refused_clone_gains_nothing_from_any_command(tmp_path, server, monkeypatch):
    trust.trust_origins([server.url], via="t")
    mine = project(tmp_path / "mine", "alpha", server.url)
    clone = project(tmp_path / "clone", "alpha", server.url)
    trust.claim(cfg_of(mine))
    monkeypatch.chdir(clone)
    for argv in (("status",), ("status", "--check"), ("embed",), ("embed", "--if-due"),
                 ("search", "x"), ("scan",), ("doctor", "--json", "--no-probe")):
        cli(monkeypatch, *argv)
    trust.claim(cfg_of(clone))
    assert owner("alpha") == str(mine)
    subprocess.run(["rm", "-rf", str(mine)], check=True)
    assert kinds(clone) == {"project"}
    assert server.connections == 0


def test_a_moved_checkout_costs_one_question_and_the_clone_gets_nothing(
        tmp_path, server, monkeypatch, capsys):
    trust.trust_origins([server.url], via="t")
    mine = project(tmp_path / "mine", "alpha", server.url, embed={"ollama_url": server.url})
    clone = project(tmp_path / "clone", "alpha", server.url, embed={"ollama_url": server.url})
    trust.claim(cfg_of(mine))
    registry.register_project(mine, "alpha", server.url)
    registry.register_project(clone, "alpha", server.url)
    moved = tmp_path / "moved"
    mine.rename(moved)
    # Reads and writes from the clone: the hook, search, embed, import, MCP.
    from carta.mcp import server as mcp
    from carta.tests.test_share_trust import _bundle
    bundle = str(_bundle(tmp_path / "b.tgz"))
    monkeypatch.chdir(clone)
    assert "carta trust" in _prompt_hook(monkeypatch, capsys)
    assert mcp.carta_search("widget")["error"] == "not_trusted"
    for argv in (("search", "x"), ("embed",), ("remember", "x"),
                 ("import", bundle, "--project", "alpha", "--force"),
                 ("import", bundle, "--project", "alpha", "--force", "--qdrant-url", server.url)):
        assert cli(monkeypatch, *argv) == 1
    assert server.connections == 0
    # The real one: one question, for good.
    monkeypatch.chdir(moved)
    capsys.readouterr()
    assert cli(monkeypatch, "trust", answers=["y"]) == 0
    err = capsys.readouterr().err
    assert err.count("[y/N]") == 1 and str(mine) in err and "not there now" in err
    assert owner("alpha") == str(moved)
    assert cli(monkeypatch, "trust", answers=[]) == 0
    assert kinds(clone) == {"project"} and f"belongs to {moved}" in text(clone)


def test_revoke_takes_the_name_back_from_a_clone_that_came_first(tmp_path, monkeypatch):
    clone, mine = project(tmp_path / "clone", "alpha"), project(tmp_path / "mine", "alpha")
    trust.claim(cfg_of(clone))
    assert "`carta trust --revoke`" in text(mine) and str(clone) in text(mine)
    monkeypatch.chdir(clone)
    assert cli(monkeypatch, "trust", "--revoke") == 0
    assert kinds(clone) == kinds(mine) == {"project"}
    monkeypatch.chdir(mine)
    assert cli(monkeypatch, "trust", answers=["y"]) == 0
    assert kinds(mine) == set() and owner("alpha") == str(mine) and kinds(clone) == {"project"}


def test_only_a_permitted_command_that_uses_a_server_claims(tmp_path, monkeypatch):
    root = project(tmp_path / "p", "alpha", G)
    trust.claim(cfg_of(root))
    assert not json.loads(trust.store_path().read_text())["names"]      # G is not trusted
    trust.trust_origins([G], via="t")
    monkeypatch.chdir(root)
    cli(monkeypatch, "status")
    assert not json.loads(trust.store_path().read_text())["names"]
    trust.gate(cfg_of(root))
    assert owner("alpha") == str(root)


@pytest.mark.parametrize("use", ["hook", "search", "focus"])
def test_a_project_used_only_through_hooks_and_mcp_owns_its_name(
        tmp_path, server, monkeypatch, capsys, use):
    from carta.mcp import server as mcp
    trust.trust_origins([server.url], via="t")
    root = project(tmp_path / "p", "alpha", server.url, embed={"ollama_url": server.url})
    monkeypatch.chdir(root)
    {"hook": lambda: _prompt_hook(monkeypatch, capsys), "search": lambda: mcp.carta_search("x"),
     "focus": lambda: mcp.carta_focus("docs/a.md")}[use]()
    assert owner("alpha") == str(root)
    before = trust.store_path().stat().st_mtime_ns
    trust.claim(cfg_of(root))
    assert trust.store_path().stat().st_mtime_ns == before      # written once


def test_the_hook_works_when_the_name_cannot_be_recorded(tmp_path, server, monkeypatch, capsys):
    trust.trust_origins([server.url], via="t")
    monkeypatch.chdir(project(tmp_path / "p", "alpha", server.url,
                              embed={"ollama_url": server.url}))

    def fail(*a):
        raise OSError("read-only")
    monkeypatch.setattr(registry, "write_json", fail)
    assert "systemMessage" not in _prompt_hook(monkeypatch, capsys)
    assert server.connections


def test_mcp_embed_lists_the_project_and_claims_the_name(tmp_path, monkeypatch):
    from carta.mcp import server as mcp
    text_ = open(mcp.__file__).read()
    body = text_[text_.index("def carta_embed("):text_.index("def _carta_embed_run(")]
    assert body.index("_trust_error(cfg)") < body.index("register_project(")
    monkeypatch.chdir(project(tmp_path / "p", "alpha"))
    monkeypatch.setattr("carta.memory.capture.capture_note",
                        lambda *a, **k: {"path": "x", "collection": "c", "chunks": 1})
    assert mcp._remember("a note")["status"] == "ok"
    assert owner("alpha") == str(tmp_path / "p")


def test_parallel_claims_have_one_winner(tmp_path):
    roots = [project(tmp_path / f"p{i}", "alpha") for i in range(6)]
    code = ("import sys; from pathlib import Path; from carta import trust\n"
            "from carta.config import load_config\n"
            "trust.claim(load_config(Path(sys.argv[1]) / '.carta/config.yaml'))")
    jobs = [subprocess.Popen([sys.executable, "-c", code, str(r)]) for r in roots]
    assert [j.wait(60) for j in jobs] == [0] * 6
    assert sorted(len(kinds(r)) for r in roots) == [0, 1, 1, 1, 1, 1]


# --- worktrees of a bare repository -----------------------------------------

def test_worktrees_of_a_bare_repository_are_one_project(tmp_path):
    seed = project(tmp_path / "seed", "alpha", git=True)
    bare = tmp_path / "proj.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(bare)], check=True)
    one, two = tmp_path / "one", tmp_path / "two"
    for tree in (one, two):
        subprocess.run(["git", "-C", str(bare), "worktree", "add", "-q", "-b", tree.name,
                        str(tree)], check=True)
    assert trust.project_key(str(one)) == trust.project_key(str(two)) == str(bare)
    trust.claim(cfg_of(one))
    assert kinds(two) == set()
    assert kinds(seed) == {"project"} and "not there" not in text(seed)
    fake = project(tmp_path / "fake", "alpha")
    (fake / ".git").write_text(f"gitdir: {bare}/worktrees/one\n")
    assert kinds(fake) == {"project"}


# --- notices, and a store that cannot be used -------------------------------

def test_session_start_shows_the_notice_to_the_user_not_to_claude(tmp_path, monkeypatch):
    from carta.sessions import brief, hooks
    root = project(tmp_path / "p", "alpha", G, sessions={"enabled": True})
    monkeypatch.setattr(hooks, "handle_catchup", lambda p: None)

    def start(sid):
        out = io.StringIO()
        hooks.run_hook("session-start", io.StringIO(json.dumps(
            {"cwd": str(root), "session_id": sid})), out)
        return out.getvalue()
    assert json.loads(start("s1")) == {"systemMessage": trust.NOTICE}
    assert start("s1") == ""
    monkeypatch.setattr(hooks, "handle_session_start", lambda p: ["Recent sessions", "- one"])
    assert start("s2") == "Recent sessions\n- one\n"    # the brief is for Claude: plain text


def test_the_notice_shows_even_when_it_cannot_be_recorded(monkeypatch):
    trust.store_path().with_name("trust-notices").write_text("in the way")
    assert trust.notice_once("s1") == trust.NOTICE
    assert trust.notice_once("s1") == trust.NOTICE


@pytest.mark.parametrize("break_it,fix", [
    (lambda p: p.write_text("{"), "delete it"), (lambda p: p.chmod(0o644), "chmod 600")])
def test_an_unusable_store_is_the_reason_given(tmp_path, monkeypatch, capsys, break_it, fix):
    root = project(tmp_path / "p", "alpha", Q)
    trust.trust_origins([Q], via="t")
    break_it(trust.store_path())
    monkeypatch.chdir(root)
    for argv, answers in ((("search", "x"), None), (("search", "x"), []), (("status",), None),
                          (("trust",), [])):
        cli(monkeypatch, *argv, answers=answers)
        err = capsys.readouterr().err
        assert "trust.json" in err and fix in err, argv
    local = project(tmp_path / "local", "alpha")        # whose name it is is unknown too
    with pytest.raises(UntrustedServer):
        trust.check(QDRANT, cfg_of(local)["qdrant_url"])


# --- configs that worked before ---------------------------------------------

@pytest.mark.parametrize("url", ["localhost:6333", "127.0.0.1:6333", "http://0.0.0.0:6333"])
def test_local_addresses_that_worked_before_still_do(tmp_path, url):
    root = project(tmp_path / "p", "alpha", url)
    assert kinds(root) == set()
    assert trust.check(QDRANT, cfg_of(root)["qdrant_url"]).startswith("http://")


@pytest.mark.parametrize("url,used", [("http://0.0.0.0:6333", "http://127.0.0.1:6333"),
                                      ("http://[::]:6333", "http://[::1]:6333")])
def test_an_unspecified_address_is_reached_as_this_machine(url, used):
    """A proxy would connect to 0.0.0.0 on its own side."""
    assert trust.check(QDRANT, trust.typed(url)) == used


@pytest.mark.parametrize("name", ["../../../x", "/abs", "a/../../b", ".."])
def test_a_project_name_never_leads_outside_the_carta_home(tmp_path, monkeypatch, name):
    from carta import share
    from carta.sessions import hooks, index
    root = project(tmp_path / "a" / "b" / "p", name)
    monkeypatch.chdir(root)
    before = sorted(p for p in tmp_path.rglob("*"))
    for path in (index.state_path, hooks._state_dir):
        with pytest.raises(ValueError, match="project_name"):
            path(cfg_of(root))
    assert cli(monkeypatch, "sessions", "index", "--dry-run") == 1
    with pytest.raises(ValueError):
        share.run_export(cfg_of(root), root / ".carta")
    assert sorted(p for p in tmp_path.rglob("*")) == before


def test_a_remote_address_without_a_scheme_is_asked_about_as_http(tmp_path):
    root = project(tmp_path / "p", "alpha", "qdrant.example:6333")
    assert [p.origin for p in trust.problems(cfg_of(root))] == ["http://qdrant.example:6333"]


def test_a_missing_scheme_is_named(tmp_path):
    root = project(tmp_path / "p", "alpha", embed={"ollama_url": "localhost:11434"})
    assert "http://" in text(root) and "missing" in text(root)


@pytest.mark.parametrize("name", ["org/repo", "c#lib"])
def test_an_unusable_name_stops_only_what_needs_a_server(tmp_path, monkeypatch, capsys, name):
    root = project(tmp_path / "p", name, git=True)
    monkeypatch.chdir(root)
    for argv in (("impact", "docs/a.md"), ("graph", "build"), ("scan",), ("status",), ("flag",)):
        assert cli(monkeypatch, *argv) == 0, argv
    capsys.readouterr()
    assert cli(monkeypatch, "search", "x") == 1
    err = capsys.readouterr().err
    assert "project_name" in err and ".carta/config.yaml" in err and "carta trust" not in err
