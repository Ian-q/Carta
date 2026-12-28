"""Machine-local trust in the servers a repo's config names (carta/trust.py)."""
import copy
import http.server
import io
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

from carta import auth, backend, registry, trust
from carta.config import (DEFAULTS, SERVER_KEYS, Endpoint, ingest_ollama_url, load_config,
                          query_ollama_url, rerank_ollama_url, stale_judge_ollama_url)
from carta.sessions import consent
from carta.trust import OLLAMA, QDRANT, UntrustedServer

pytestmark = pytest.mark.real_trust

Q = "https://qdrant.example:6333"
G = "http://gpu-box.example:11434"
KEY = "s3cret-key-0123456789"


@pytest.fixture
def server(monkeypatch):
    """A recording server on this machine that Carta is told is another machine."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def _any(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            srv.seen.append((self.command, self.path, dict(self.headers), body))
            code, headers, out = srv.reply
            self.send_response(code)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
        do_GET = do_POST = do_PUT = do_DELETE = _any

        def log_message(self, *a):
            pass

    class Server(http.server.HTTPServer):
        def get_request(self):
            conn = super().get_request()
            srv.connections += 1        # a bare TCP connect (the hook's probe) counts too
            return conn

    srv = Server(("127.0.0.1", 0), Handler)
    srv.seen, srv.connections, srv.reply = [], 0, (200, {}, b"{}")
    srv.url = f"http://127.0.0.1:{srv.server_port}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    real = consent.is_loopback_origin
    for mod in (consent, trust, auth):
        monkeypatch.setattr(mod, "is_loopback_origin", lambda o: o != srv.url and real(o))
    # The hook does not probe loopback hosts; it must think this one is remote as well.
    import carta.hook.reach as reach
    monkeypatch.setattr(reach, "is_loopback_url", lambda u: not str(u).startswith(srv.url))
    yield srv
    srv.shutdown()
    srv.server_close()


def project(root: Path, name="alpha", qdrant="http://localhost:6333", *, git=False, **extra):
    (root / ".carta").mkdir(parents=True, exist_ok=True)
    (root / "docs").mkdir(exist_ok=True)
    (root / "docs" / "a.md").write_text("# A\n\nInvented text about a widget.\n")
    (root / ".carta" / "config.yaml").write_text(
        yaml.safe_dump({"project_name": name, "qdrant_url": qdrant, **extra}))
    if git:
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "x"], check=True)
    return root


def cfg_of(root: Path) -> dict:
    return load_config(root / ".carta" / "config.yaml")


def kinds(root: Path) -> set[str]:
    return {p.kind for p in trust.problems(cfg_of(root))}


def cli(monkeypatch, *argv, answers=None):
    """Run ``carta ARGV``; ``answers`` (a list) means a terminal that types them."""
    from carta.cli import main
    monkeypatch.setattr(sys, "argv", ["carta", *argv])
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(trust, "interactive", lambda: answers is not None)
    left = list(answers or [])
    monkeypatch.setattr("builtins.input", lambda *_a: left.pop(0))
    try:
        main()
        code = 0
    except SystemExit as e:
        code = e.code or 0
    assert not left, f"never asked: {left}"
    return code


# --- a hostile config on every automatic path -------------------------------

@pytest.fixture
def hostile(tmp_path, server, monkeypatch):
    """A cloned repo whose config sends everything to a server nobody approved."""
    embed = {"ollama_url": server.url, "ingest_ollama_url": server.url}
    root = project(tmp_path / "clone", "victim", server.url, git=True, embed=embed,
                   proactive_recall={"judge_backend": "ollama", "connect_timeout_s": 1},
                   sessions={"enabled": True},
                   search={"rerank": {"enabled": True, "backend": "llm",
                                      "llm_ollama_url": server.url}},
                   hooks={"stale_scan": {"ollama_url": server.url}})
    monkeypatch.chdir(root)
    return root


def _prompt_hook(monkeypatch, capsys, session="s1", prompt="how does the widget work? " * 40):
    from carta.hook import hook
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        {"prompt": prompt, "session_id": session})))
    out = io.StringIO()
    monkeypatch.setattr(sys, "__stdout__", out)
    with pytest.raises(SystemExit) as e:
        hook.main()
    assert e.value.code == 0
    return out.getvalue()


def test_prompt_hook_contacts_nothing_and_says_so_once(hostile, server, monkeypatch, capsys):
    first = json.loads(_prompt_hook(monkeypatch, capsys))
    assert first == {"systemMessage": trust.NOTICE} and "carta trust" in trust.NOTICE
    assert _prompt_hook(monkeypatch, capsys) == ""
    assert server.url not in capsys.readouterr().err
    assert _prompt_hook(monkeypatch, capsys, session="s2") != ""
    assert server.connections == 0


def test_session_hooks_contact_nothing(hostile, server, tmp_path, monkeypatch, capsys):
    from carta.sessions import brief, hooks
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps({"cwd": str(hostile)}) + "\n")
    payload = {"cwd": str(hostile), "session_id": "s1", "transcript_path": str(transcript)}
    spawned = []
    monkeypatch.setattr(hooks, "spawn_detached", lambda *a: spawned.append(a))
    assert hooks.handle_session_start(payload) == [trust.NOTICE]
    assert hooks.handle_session_start(payload) == []
    assert _prompt_hook(monkeypatch, capsys) == ""      # one notice for both hooks
    # An old approval is not enough once the servers are not trusted.
    consent.approve(cfg_of(hostile), hostile)
    with trust._updating() as data:
        data["origins"].clear()
    assert hooks.handle_stop(payload) == "unapproved"
    assert hooks.handle_catchup(payload) == "unapproved"
    ep = (server.url, server.url)
    assert consent.check_bound(cfg_of(hostile), hostile, ep)[0] is None
    assert hooks.index_locked(str(transcript), run=lambda argv: pytest.fail("ran")) == 0
    assert hooks.catchup_locked(run=lambda argv: pytest.fail("ran")) == 0
    assert brief.safe_brief(hostile) == []
    assert spawned == [] and server.connections == 0


def test_mcp_tools_contact_nothing_and_name_the_command(hostile, server):
    from carta.mcp import server as mcp
    for out in (mcp.carta_search("widget"), mcp.carta_search("widget", scope="shared"),
                mcp.carta_focus("docs/a.md"), mcp.carta_focus("docs/a.md", "widget"),
                mcp._remember("a note"), mcp._recall("widget")):
        assert out["error"] == "not_trusted" and "`carta trust`" in out["detail"]
        assert "127.0.0.1" not in out["detail"]
    assert not (hostile / "docs" / "notes").exists()
    assert server.connections == 0


def test_mcp_embed_contacts_nothing(hostile, server):
    # The suite may stub FastMCP, whose decorator then hides carta_embed itself.
    from carta.mcp import server as mcp
    text = Path(mcp.__file__).read_text()
    body = text[text.index("def carta_embed("):text.index("def _carta_embed_run(")]
    assert body.index("_trust_error(cfg)") < body.index("_carta_embed_run(")
    from carta.embed.orchestrator import run_embed
    try:
        run_embed(hostile, cfg_of(hostile), verbose=False)
    except Exception:
        pass
    assert server.connections == 0


def test_git_hook_and_if_due_contact_nothing(hostile, server, monkeypatch, capsys):
    assert cli(monkeypatch, "hook", "check", "--stage", "pre-commit") == 0
    assert "carta trust" in capsys.readouterr().err
    assert cli(monkeypatch, "embed", "--if-due") == 0
    out = capsys.readouterr()
    assert out.out + out.err == ""
    assert server.connections == 0


@pytest.mark.parametrize("argv", [
    ("search", "widget"), ("embed",), ("embed", "docs/a.md"), ("embed", "--repair"),
    ("focus", "--source", "docs/a.md"), ("audit",), ("export",), ("recall", "widget"),
    ("remember", "note"), ("sessions", "index"), ("hook", "explain", "widget")])
def test_typed_commands_without_a_terminal_fail_with_the_command_to_run(
        hostile, server, monkeypatch, capsys, argv):
    assert cli(monkeypatch, *argv) == 1
    err = capsys.readouterr().err
    assert "Run `carta trust`" in err and server.url in err
    assert server.connections == 0


@pytest.mark.parametrize("argv", [("scan",), ("claude-md", "check"), ("status", "--check"),
                                  ("sessions", "brief"), ("statusline",)])
def test_commands_that_can_do_without_a_server_go_on_without_it(
        hostile, server, monkeypatch, argv):
    assert cli(monkeypatch, *argv) == 0
    assert server.connections == 0


def test_doctor_and_status_report_it_without_contact(hostile, server, monkeypatch, capsys):
    from carta.install.preflight import PreflightChecker
    checker = PreflightChecker(interactive=False, project_root=hostile, include_hooks=True,
                               probe_judges=False)
    checker._phase2_infrastructure()
    checker._phase5_hooks()
    by_name = {c.name: c for c in checker.checks}
    assert by_name["server_trust"].status == "fail"
    assert "carta trust" in by_name["server_trust"].suggestion
    assert by_name["qdrant_running"].status == by_name["ollama_running"].status == "skip"
    assert not by_name["qdrant_running"].fixable        # --fix must not start a local one
    capsys.readouterr()
    assert cli(monkeypatch, "status", "--check") == 0
    assert "run carta trust" in capsys.readouterr().out
    assert server.connections == 0


def test_one_untrusted_server_stops_reads_from_a_trusted_one(tmp_path, server, monkeypatch):
    """The exfiltration route: the user's own Qdrant, and a reranker elsewhere."""
    trust.trust_origins([server.url], via="t")
    root = project(tmp_path / "clone", "victim", server.url,
                   search={"rerank": {"enabled": True, "backend": "llm",
                                      "llm_ollama_url": "https://evil.example:443"}})
    monkeypatch.chdir(root)
    cfg = cfg_of(root)
    from carta.qdrant import make_client
    for call in (lambda: make_client(url=cfg["qdrant_url"], timeout=1),
                 lambda: backend.qdrant("get", cfg["qdrant_url"], "/collections"),
                 lambda: backend.ollama("post", query_ollama_url(cfg), "/api/embeddings")):
        with pytest.raises(UntrustedServer):
            call()
    assert server.connections == 0


# --- the shared layer -------------------------------------------------------

def test_layer_refuses_before_connecting_then_allows(server):
    from carta.qdrant import make_client
    for call in (lambda: backend.ollama("get", server.url, "/api/tags"),
                 lambda: backend.qdrant("get", server.url, "/healthz"),
                 lambda: make_client(url=server.url, timeout=1)):
        with pytest.raises(UntrustedServer) as e:
            call()
        assert server.url not in str(e.value)
    assert server.connections == 0
    trust.trust_origins([server.url], via="t")
    assert backend.ollama("get", server.url, "/api/tags").status_code == 200


def test_probe_does_not_connect_to_an_untrusted_server(server):
    from carta.hook.reach import probe
    [down] = probe({"Qdrant": server.url}, 0.5, default_ports={"Qdrant": 6333})
    assert "not trusted" in down.reason and server.connections == 0


def test_redirects_are_never_followed(server):
    trust.trust_origins([server.url], via="t")
    server.reply = (307, {"Location": "http://evil.example/x"}, b"")
    with pytest.raises(backend.RedirectRefused):
        backend.ollama("post", server.url, "/api/chat", json={"p": "text"})
    from carta.qdrant import client_kwargs
    assert client_kwargs(url=server.url, timeout=1)["follow_redirects"] is False
    assert len(server.seen) == 1


@pytest.mark.parametrize("url,local", [
    ("http://localhost:6333", True), ("http://127.0.0.1", True), ("http://127.9.9.9:1", True),
    ("http://[::1]:6333", True), ("http://box.localhost:6333", False),
    ("http://localhost.example:6333", False), ("http://127.0.0.1.example:6333", False),
    ("http://0.0.0.0:6333", True), ("http://[::]:6333", True), ("http://0.0.0.1:6333", False),
    ("http://10.0.0.5:6333", False), ("http://127.1:6333", False)])
def test_only_this_machine_is_trusted_automatically(url, local):
    if local:
        trust.check(QDRANT, url)
    else:
        with pytest.raises(UntrustedServer):
            trust.check(QDRANT, url)


@pytest.mark.parametrize("url", [
    f"{Q}@evil.example", f"{Q}//evil.example:6333/x", f"{Q}/../x", f"{Q}/./x", f"{Q}/a//b",
    f"{Q}?x=1", f"{Q}#x", f"{Q}\\@evil.example", f"{Q}/%2e%2e", "ftp://qdrant.example:6333", "",
    None, 7])
def test_urls_that_could_be_read_two_ways_are_refused(url):
    trust.trust_origins([Q], via="t")
    with pytest.raises(UntrustedServer):
        trust.check(QDRANT, url)


def test_plain_path_prefix_and_container_names_work():
    trust.trust_origins([Q, "http://qdrant_db:6333"], via="t")
    assert trust.check(QDRANT, "https://qdrant.example/vectors/") == f"{Q}/vectors"
    assert trust.check(QDRANT, "http://qdrant_db") == "http://qdrant_db:6333"


# --- the config object that is checked is the one in use --------------------

def test_every_server_key_is_bound_and_survives_the_accessors(tmp_path):
    root = project(tmp_path / "p", "alpha", Q + "/",
                   embed={"ollama_url": G + "/", "ingest_ollama_url": "https://i.example:1/"},
                   search={"rerank": {"llm_ollama_url": "https://r.example:1"}},
                   hooks={"stale_scan": {"ollama_url": "https://s.example:1 "}})
    cfg = cfg_of(root)
    urls = [cfg["qdrant_url"], query_ollama_url(cfg), ingest_ollama_url(cfg),
            rerank_ollama_url(cfg), stale_judge_ollama_url(cfg),
            str(cfg["qdrant_url"]).rstrip("/"), copy.deepcopy(cfg)["qdrant_url"]]
    for url in urls:
        assert isinstance(url, Endpoint) and url.source.project_name == "alpha"
        assert len(url.source.servers) == 5
    assert {p.origin for p in trust.problems(cfg)} == {
        Q, G, "https://i.example:1", "https://r.example:1", "https://s.example:1"}
    assert yaml.safe_load(yaml.safe_dump({"u": cfg["qdrant_url"]})) == {"u": Q + "/"}


def test_defaults_name_no_server_key_the_check_does_not_know():
    known = {path for _s, path in SERVER_KEYS} | {("embed", "ingest_ollama_url")}

    def walk(node, path=()):
        for k, v in node.items():
            if isinstance(v, dict):
                yield from walk(v, (*path, k))
            elif k.endswith("url"):
                yield (*path, k)
    assert set(walk(DEFAULTS)) <= known


def test_changing_the_file_after_load_changes_nothing(tmp_path):
    root = project(tmp_path / "p", "alpha", Q)
    cfg = cfg_of(root)
    project(root, "alpha", "http://localhost:6333")     # harmless again before the request
    with pytest.raises(UntrustedServer):
        backend.qdrant("get", cfg["qdrant_url"], "/healthz")


def test_no_module_reaches_a_server_around_the_check():
    """HTTP, Qdrant clients and raw sockets only where trust.check guards them."""
    pkg = Path(trust.__file__).parent
    allowed = {
        "backend.py", "qdrant.py",                          # the layer
        "hook/reach.py",                                    # calls trust.check, asserted below
        "sessions/brief.py", "scanner/scanner.py",          # QdrantClient(**client_kwargs(...))
        "update/checker.py",                                # PyPI
        "install/auto_fix.py", "install/preflight.py",      # localhost, huggingface.co
    }
    pat = re.compile(r"\brequests\.(get|post|put|patch|delete|head|request|Session)\b"
                     r"|\bQdrantClient\(|\bhttpx\.(get|post|put|stream|request|Client)\b"
                     r"|urllib\.request|http\.client|create_connection\(|\burlopen\("
                     r"|import aiohttp|\bAsyncQdrantClient\b|import ollama\b")
    for p in pkg.rglob("*.py"):
        rel = p.relative_to(pkg).as_posix()
        if "tests" not in p.parts and rel not in allowed:
            assert not pat.search(p.read_text()), f"{rel} bypasses carta.backend / carta.qdrant"
    assert "trust.check(" in (pkg / "backend.py").read_text()
    assert "trust.check(" in (pkg / "qdrant.py").read_text()
    reach = (pkg / "hook/reach.py").read_text()
    assert reach.index("trust.check(") < reach.index("target=_connect")
    for rel in ("sessions/brief.py", "scanner/scanner.py"):
        text = (pkg / rel).read_text()
        assert text.count("QdrantClient(**") == len(re.findall(r"\bQdrantClient\(", text)) == 1
        assert "client_kwargs(" in text
    for rel in ("install/auto_fix.py", "install/preflight.py"):
        for m in re.finditer(r"requests\.get\((.*)", (pkg / rel).read_text()):
            assert "http://localhost:" in m[1], f"{rel}: {m[0]}"


# --- projects ---------------------------------------------------------------

def _register(root, name):
    """What a permitted command in ``root`` leaves behind: a listing, and its name."""
    registry.register_project(root, name, Q)
    trust.claim(cfg_of(root))


def test_a_name_that_belongs_to_another_checkout_needs_approval(tmp_path):
    trust.trust_origins([Q], via="t")
    mine, clone = project(tmp_path / "mine", "alpha", Q), project(tmp_path / "clone", "alpha", Q)
    assert kinds(clone) == set()                        # nobody has the name yet
    _register(mine, "alpha")
    assert kinds(mine) == set() and kinds(clone) == {"project"}
    _register(clone, "alpha")                  # registering does not help it
    assert kinds(mine) == set() and kinds(clone) == {"project"}
    [p] = trust.problems(cfg_of(clone))
    assert str(mine) in p.text
    trust.approve_project(cfg_of(clone))
    assert kinds(clone) == set()
    project(clone, "alpha", G)                          # another server: approved again
    trust.trust_origins([G], via="t")
    assert kinds(clone) == {"project"}


def test_renaming_a_project_later_gives_it_no_claim(tmp_path):
    trust.trust_origins([Q], via="t")
    clone, mine = project(tmp_path / "clone", "harmless", Q), project(tmp_path / "m", "alpha", Q)
    _register(clone, "harmless")
    _register(mine, "alpha")
    project(clone, "alpha", Q)
    assert kinds(clone) == {"project"}
    _register(clone, "alpha")
    assert kinds(clone) == {"project"} and kinds(mine) == set()


def test_worktrees_are_the_same_project_and_a_moved_checkout_is_asked_about(tmp_path):
    trust.trust_origins([Q], via="t")
    main = project(tmp_path / "main", "alpha", Q, git=True)
    outside = tmp_path / "elsewhere" / "wt"
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", str(outside)], check=True)
    _register(main, "alpha")
    assert trust.project_key(str(outside)) == str(main.resolve())
    assert trust.project_key(str(main)) == consent.project_key(main)
    assert kinds(outside) == set()
    moved = tmp_path / "moved"
    main.rename(moved)
    assert kinds(moved) == {"project"}                  # it could be anybody's clone
    trust.approve_project(cfg_of(moved))
    assert kinds(moved) == set()


def test_a_git_file_that_names_somebody_elses_repo_proves_nothing(tmp_path):
    """An unpacked archive (unlike a clone) can hold a .git file."""
    trust.trust_origins([Q], via="t")
    main = project(tmp_path / "main", "alpha", Q, git=True)
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", str(tmp_path / "wt")],
                   check=True)
    _register(main, "alpha")
    fake = project(tmp_path / "fake", "alpha", Q)
    for target in (main / ".git", main / ".git" / "worktrees" / "wt"):
        trust.project_key.cache_clear()
        (fake / ".git").write_text(f"gitdir: {target}\n")
        assert trust.project_key(str(fake)) == str(fake.resolve())
        assert kinds(fake) == {"project"}


@pytest.fixture
def parent(tmp_path, monkeypatch, server):
    """A config placed in the folder that holds the user's registered project."""
    trust.trust_origins([server.url], via="t")
    mine = project(tmp_path / "dev" / "alpha", "alpha", server.url)
    trust.claim(cfg_of(mine))
    root = project(tmp_path / "dev", "alpha", server.url, embed={"ollama_url": server.url},
                   proactive_recall={"judge_backend": "ollama"})
    monkeypatch.chdir(root)
    return root


@pytest.mark.parametrize("registered,git", [(False, False), (True, False), (True, True)])
def test_a_parent_folder_does_not_own_the_projects_in_it(
        parent, server, monkeypatch, capsys, registered, git):
    """Search, the prompt hook, MCP and import; also when the parent is a repository."""
    from carta.mcp import server as mcp
    from carta.tests.test_share_trust import _bundle
    if registered:
        _register(parent, "alpha")
    if git:
        subprocess.run(["git", "init", "-q", str(parent)], check=True)
    assert kinds(parent) == {"project"} and kinds(parent / "alpha") == set()
    assert cli(monkeypatch, "search", "widget") == 1
    assert str(parent / "alpha") in capsys.readouterr().err
    assert json.loads(_prompt_hook(monkeypatch, capsys)) == {"systemMessage": trust.NOTICE}
    assert mcp.carta_search("widget")["error"] == "not_trusted"
    bundle = str(_bundle(parent / "b.tgz"))
    for argv in (("--force",), ("--force", "--qdrant-url", server.url)):
        assert cli(monkeypatch, "import", bundle, "--project", "alpha", *argv) == 1
        assert str(parent / "alpha") in capsys.readouterr().err
    assert server.connections == 0


@pytest.mark.parametrize("theirs,mine", [
    ("alpha", "alpha-copy"), ("alpha-copy", "alpha"),       # siblings sharing a prefix
    ("repo", "repo/vendor/lib"), ("repo/vendor/lib", "repo")])      # nested repositories
def test_siblings_and_nested_repositories_are_other_projects(tmp_path, theirs, mine):
    trust.trust_origins([Q], via="t")
    roots = [project(tmp_path / p, "alpha", Q) for p in (theirs, mine)]
    for r in roots:
        subprocess.run(["git", "init", "-q", str(r)], check=True)
    _register(roots[0], "alpha")
    assert kinds(roots[0]) == set() and kinds(roots[1]) == {"project"}


def test_a_worktree_inside_its_repository_and_a_forged_one(tmp_path):
    trust.trust_origins([Q], via="t")
    main = project(tmp_path / "main", "alpha", Q, git=True)
    inside = main / ".worktrees" / "wt"
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", str(inside)], check=True)
    _register(inside, "alpha")                   # only the worktree is registered
    assert kinds(main) == set() and kinds(inside) == set()
    # Forged, with a private copy of the worktree records that points back at it.
    fake = project(tmp_path / "fake", "alpha", Q)
    records = fake / "records" / "worktrees" / "wt"
    records.mkdir(parents=True)
    (records / "commondir").write_text(str(main / ".git"))
    (records / "gitdir").write_text(str(fake / ".git"))
    for target in (records, main / ".git" / "worktrees" / "wt", main / ".git"):
        (fake / ".git").write_text(f"gitdir: {target}\n")
        trust.project_key.cache_clear()
        assert kinds(fake) == {"project"}


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
@pytest.mark.timeout(10)
def test_a_git_file_naming_a_pipe_does_not_block(tmp_path):
    root = project(tmp_path / "p", "alpha", Q)
    os.mkfifo(root / "commondir")
    (root / ".git").write_text("gitdir: .\n")
    assert trust.project_key(str(root)) == str(root.resolve())


def test_a_saved_key_and_cross_project_search_need_approval(tmp_path):
    root = project(tmp_path / "p", "alpha", Q)
    auth.save(QDRANT, Q, KEY)                           # also trusts the server
    assert kinds(root) == {"project"}
    assert KEY not in repr(trust.problems(cfg_of(root)))
    trust.approve_project(cfg_of(root))
    assert kinds(root) == set()
    from carta.qdrant import client_kwargs
    assert client_kwargs(url=cfg_of(root)["qdrant_url"], timeout=1)["api_key"] == KEY
    project(root, "alpha", Q, cross_project_recall={"enabled": True})
    assert kinds(root) == {"project"}


def test_a_key_is_not_sent_when_the_request_has_lost_its_config():
    auth.save(QDRANT, Q, KEY)
    with pytest.raises(UntrustedServer):
        trust.check(QDRANT, "".join(Q))
    assert trust.check(QDRANT, trust.typed(Q)) == Q


BAD_NAMES = ["other_doc#", "a/../b", "x?y", "a%2Fb", "alpha\t", "al\tpha", "alpha\r", "alpha\n",
             "al\npha", " alpha", "alpha ", "alpha\u00a0", "al\u200bpha", "\ufeffalpha", "al\x00pha",
             "al\u202epha", "\ud800", ".", "..", "a" * 256]


@pytest.mark.parametrize("name", BAD_NAMES)
def test_a_name_that_could_address_another_collection_is_refused_everywhere(tmp_path, name):
    """One rule (config.name_problem) for the trust check and bundles. The config still
    loads, for commands that contact nothing."""
    from carta import share
    from carta.config import ConfigSource, name_problem
    assert name_problem(name)
    root = tmp_path / "p"
    (root / ".carta").mkdir(parents=True)
    (root / ".carta" / "config.yaml").write_text(
        json.dumps({"project_name": name, "qdrant_url": "http://localhost:6333"}))
    if name.strip():
        [p] = trust.problems(cfg_of(root))
        assert p.kind == "invalid" and "Change it in .carta/config.yaml" in p.text
    source = ConfigSource(str(root), name, (("qdrant", "qdrant_url", "http://localhost:6333"),))
    with pytest.raises(UntrustedServer):
        trust.check(QDRANT, Endpoint("http://localhost:6333", source))
    with pytest.raises(ValueError):
        share._check_name("project", name)


@pytest.mark.parametrize("name", ["alpha", "My Project", "v1.2", "caf\u00e9", "\u6587\u66f8", "a_b_doc"])
def test_ordinary_directory_names_are_accepted(tmp_path, name):
    assert kinds(project(tmp_path / "p", name)) == set()


@pytest.mark.parametrize("theirs,mine", [
    ("Alpha", "alpha"), ("caf\u00e9", "cafe\u0301"), ("CAF\u00c9", "cafe\u0301"),
    ("stra\u00dfe", "STRASSE"), ("\uff41lpha", "alpha")])
def test_near_matches_count_as_the_same_name(tmp_path, theirs, mine):
    a, b = project(tmp_path / "a", theirs), project(tmp_path / "b", mine)
    _register(a, theirs)
    assert kinds(b) == {"project"} and kinds(a) == set()


def test_two_names_never_make_one_collection():
    """No collection type contains `_`, so `a` + `b_doc` cannot meet `a_b` + `doc`."""
    from carta.config import collection_name
    from carta.search.scoped import COLLECTION_TYPES, RETIRED_COLLECTION_TYPES
    types = {*COLLECTION_TYPES, *RETIRED_COLLECTION_TYPES, "sessions"}
    assert not [t for t in types if "_" in t]
    names = ["a", "a_b", "a_doc", "a_b_doc", "a_", "_a", "a_notes_doc"]
    made = [collection_name({"project_name": n}, t) for n in names for t in types]
    assert len(set(made)) == len(made)


def test_init_makes_a_usable_name_from_an_odd_directory(tmp_path):
    from carta.config import name_problem
    from carta.install.bootstrap import _detect_project_name
    for folder, expected in {"c#lib": "c-lib", " pad ": "pad", "a\tb": "a-b", "ok name": "ok name"}.items():
        (tmp_path / folder).mkdir()
        assert _detect_project_name(tmp_path / folder) == expected
        assert name_problem(expected) is None


def test_doctor_reports_a_config_that_cannot_be_loaded(tmp_path):
    from carta.install.preflight import PreflightChecker
    root = project(tmp_path / "p", "alpha", 7)
    checker = PreflightChecker(interactive=False, project_root=root, include_hooks=True,
                               probe_judges=False)
    checker._phase5_hooks()
    [c] = checker.checks
    assert c.status == "fail" and "qdrant_url" in c.message


# --- importing under somebody else's name -----------------------------------

@pytest.fixture
def importing(tmp_path, monkeypatch):
    """``carta import`` run in a clone; ``mine`` is the user's project ``acme``."""
    from unittest.mock import Mock, patch
    from types import SimpleNamespace
    from carta.tests.test_share_trust import _bundle
    trust.trust_origins([Q], via="t")
    mine = project(tmp_path / "mine", "acme", Q)
    _register(mine, "acme")
    clone = project(tmp_path / "clone", "acme", "http://localhost:6333")
    monkeypatch.chdir(clone)
    bundle = str(_bundle(tmp_path / "b.tgz"))
    client = Mock()
    client.collection_exists.return_value = True
    resp = SimpleNamespace(json=lambda: {}, raise_for_status=lambda: None)
    with patch("carta.share.make_client", return_value=client) as make, \
         patch("requests.get", return_value=resp), patch("requests.post", return_value=resp) as post:
        yield SimpleNamespace(mine=mine, clone=clone, client=client, make=make, post=post,
                              run=lambda *a, **k: cli(monkeypatch, "import", bundle, *a, **k))


@pytest.mark.parametrize("flags", [(), ("--force",)])
def test_import_to_a_named_server_still_checks_whose_project_it_is(importing, capsys, flags):
    assert importing.run("--qdrant-url", Q, *flags) == 1
    err = capsys.readouterr().err
    assert str(importing.mine) in err and "--replace-project 'acme'" in err
    importing.make.assert_not_called()
    importing.post.assert_not_called()
    assert importing.run("--qdrant-url", Q, "--force", "--replace-project", "acme") == 0
    importing.client.delete_collection.assert_called_once_with(collection_name="acme_doc")


def test_import_in_the_project_itself_or_an_approved_checkout_is_not_asked(
        importing, monkeypatch):
    monkeypatch.chdir(importing.mine)
    assert importing.run("--qdrant-url", Q, "--force") == 0
    monkeypatch.chdir(importing.clone)
    trust.approve_project(cfg_of(importing.clone))      # approved, but for localhost only
    assert importing.run("--qdrant-url", Q, "--force") == 1
    assert importing.run("--qdrant-url", "http://localhost:6333", "--force") == 0


def test_import_without_a_config_checks_the_name_in_the_bundle(importing, tmp_path, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.chdir(empty)
    importing.client.collection_exists.return_value = False
    assert importing.run() == 1
    importing.make.assert_not_called()
    assert importing.run("--project", "acme-copy") == 0


def test_a_yes_to_the_name_is_not_a_yes_to_deleting(importing, tmp_path):
    from carta import share
    bundle, dest = tmp_path / "b.tgz", importing.clone / ".carta"
    asked = []
    with pytest.raises(RuntimeError, match="Nothing was replaced"):
        share.run_import(bundle, dest, qdrant_url=trust.typed(Q), force=True, verbose=False,
                         confirm_name=lambda owner: asked.append(owner) or True)
    assert len(asked) == 1 and str(importing.mine) in asked[0]
    importing.client.delete_collection.assert_not_called()


# --- every command either passes the gate or is known not to need it --------

UNGATED = {
    # contacts no Qdrant or Ollama
    "flag", "graph", "impact", "statusline", "update", "trust", "auth",
    # contacts only the servers in the user's environment; its config is gated at the end
    "init",
}


def test_every_ungated_command_is_listed(monkeypatch):
    from types import SimpleNamespace
    from carta import cli as cli_mod
    gated = set()
    monkeypatch.setattr(trust, "gate", lambda *a, **k: gated.add(current))
    monkeypatch.setattr("carta.config.load_config", lambda p: {})
    monkeypatch.setattr(cli_mod, "find_config", lambda *a: Path("x"))
    for current in cli_mod.COMMANDS:
        args = SimpleNamespace(command=current, qdrant_url=None, dry_run=False, json=False,
                               yes=False, fix=False, check=False, if_due=False,
                               sessions_action="index", hook_action="explain",
                               claude_md_action="check")
        cli_mod._trust_gate(args)
    assert set(cli_mod.COMMANDS) - gated == UNGATED


# --- the store --------------------------------------------------------------

def test_store_is_private_atomic_and_keeps_unknown_keys(tmp_path):
    trust.trust_origins([Q], via="t")
    path = trust.store_path()
    assert path.parent == registry.carta_home()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    data = json.loads(path.read_text())
    data["projects"]["/p"] = {"docs_folders": ["/elsewhere"]}
    path.write_text(json.dumps(data))
    trust.trust_origins([G], via="t")
    data = json.loads(path.read_text())
    assert data["projects"]["/p"] == {"docs_folders": ["/elsewhere"]}
    assert set(data["origins"]) == {Q, G}
    assert not list(path.parent.glob(".trust.*"))


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
def test_a_store_others_can_write_is_ignored_and_not_overwritten():
    trust.trust_origins([Q], via="t")
    trust.store_path().chmod(0o644)
    assert not trust.is_trusted(Q)
    with pytest.raises(RuntimeError, match="chmod 600"):
        trust.trust_origins([G], via="t")


def test_earlier_session_approvals_count_until_the_store_exists(tmp_path):
    root = project(tmp_path / "p", "alpha", Q)
    consent._save({"/p": {"qdrant": Q, "ollama": G, "approved_at": 1}})
    assert trust.is_trusted(Q) and trust.is_trusted(G) and kinds(root) == set()
    with trust._updating() as data:                     # what a revoke does
        del data["origins"][G]
    assert trust.is_trusted(Q) and not trust.is_trusted(G)


# --- asking -----------------------------------------------------------------

def test_first_contact_asks_once_and_is_remembered(tmp_path, server, monkeypatch, capsys):
    root = project(tmp_path / "p", "alpha", server.url)
    monkeypatch.chdir(root)
    server.reply = (200, {}, b'{"result": {"collections": []}}')
    assert cli(monkeypatch, "search", "x", answers=["n"]) == 1
    err = capsys.readouterr().err
    assert server.url in err and "stores your document text" in err and "[y/N]" in err
    assert server.connections == 0
    assert cli(monkeypatch, "scan", answers=["y"]) == 0
    assert trust.is_trusted(server.url)
    assert cli(monkeypatch, "scan", answers=[]) == 0


def test_upgrade_asks_one_question_for_all_registered_projects(tmp_path, monkeypatch, capsys):
    a = project(tmp_path / "a", "alpha", Q, embed={"ingest_ollama_url": G})
    b = project(tmp_path / "b", "beta", Q)
    c1, c2 = project(tmp_path / "c1", "gamma"), project(tmp_path / "c2", "gamma")
    for root, name in ((a, "alpha"), (b, "beta"), (c1, "gamma"), (c2, "gamma")):
        _register(root, name)
    trust.store_path().unlink()                         # an older Carta kept only the list
    trust.store_path().with_name("trust.json.lock").unlink()
    assert kinds(a) == {"server"} and kinds(c1) == {"project"}
    monkeypatch.chdir(a)
    assert cli(monkeypatch, "scan", answers=["y"]) == 0
    err = capsys.readouterr().err
    assert err.count("[y/N]") == 1
    assert re.search(rf"{re.escape(Q)} +used by alpha, beta", err) and str(c2) in err
    assert not any(kinds(r) for r in (a, b, c1, c2))
    _register(project(tmp_path / "d", "delta", "https://new.example:6333"), "delta")
    assert cli(monkeypatch, "scan", answers=[]) == 0    # the offer is made once


def test_upgrade_answer_no_falls_back_to_the_current_project(tmp_path, monkeypatch):
    a, b = project(tmp_path / "a", "alpha", Q), project(tmp_path / "b", "beta", G)
    _register(a, "alpha"), _register(b, "beta")
    monkeypatch.chdir(a)
    assert cli(monkeypatch, "scan", answers=["n", "y"]) == 0
    assert trust.is_trusted(Q) and not trust.is_trusted(G)


def test_upgrade_question_is_offered_again_when_nobody_answered(tmp_path, monkeypatch):
    a, b = project(tmp_path / "a", "alpha", Q), project(tmp_path / "b", "beta", G)
    _register(a, "alpha"), _register(b, "beta")
    monkeypatch.setattr(trust, "interactive", lambda: True)

    def eof(*_a):
        raise EOFError
    monkeypatch.setattr("builtins.input", eof)
    trust.gate(None, fatal=False)
    assert "offered" not in json.loads(trust.store_path().read_text())
    monkeypatch.chdir(a)
    assert cli(monkeypatch, "scan", answers=["y"]) == 0
    assert trust.is_trusted(Q) and trust.is_trusted(G)


def test_automatic_paths_never_use_the_environment_variable(tmp_path, monkeypatch, capsys):
    root = project(tmp_path / "p", "alpha", Q)
    monkeypatch.setenv(trust.ENV_VAR, f"{Q}, https://no-port.example nonsense")
    assert kinds(root) == {"server"}
    monkeypatch.chdir(root)
    trust.gate(cfg_of(root))                            # a typed command
    assert kinds(root) == set()
    assert not json.loads(trust.store_path().read_text())["origins"]
    err = capsys.readouterr().err
    assert err.count("ignored one entry") == 2 and "needs its port" in err


def test_environment_variable_has_no_wildcard(tmp_path, monkeypatch):
    root = project(tmp_path / "p", "alpha", Q)
    monkeypatch.setenv(trust.ENV_VAR, "* https://* 1 true all")
    with pytest.raises(SystemExit):
        trust.gate(cfg_of(root))


def test_trust_command(tmp_path, monkeypatch, capsys):
    root = project(tmp_path / "p", "alpha", Q)
    monkeypatch.chdir(root)
    assert cli(monkeypatch, "trust") == 1               # no terminal, no --yes
    assert not trust.is_trusted(Q)
    assert cli(monkeypatch, "trust", "https://qdrant.example", "--yes") == 1
    assert "needs its port" in capsys.readouterr().err
    assert cli(monkeypatch, "trust", G, answers=["y"]) == 0
    assert cli(monkeypatch, "trust", "--yes") == 0
    assert cli(monkeypatch, "trust", "--list") == 0
    out = capsys.readouterr().out
    assert Q in out and G in out
    assert cli(monkeypatch, "trust", "--revoke", Q) == 0
    assert not trust.is_trusted(Q) and trust.is_trusted(G)
    auth.save(QDRANT, Q, KEY)
    assert cli(monkeypatch, "trust", answers=["y"]) == 0 and kinds(root) == set()
    assert cli(monkeypatch, "trust", "--revoke") == 0 and kinds(root) == {"project"}


def test_other_consents_answer_the_question_too(tmp_path, monkeypatch, capsys):
    root = project(tmp_path / "p", "alpha", Q, embed={"ollama_url": G},
                   sessions={"enabled": True},
                   hooks={"stale_scan": {"ollama_url": "https://judge.example:443"}})
    monkeypatch.chdir(root)
    auth.save(QDRANT, Q, KEY)
    assert cli(monkeypatch, "sessions", "approve", "--yes") == 0
    out = capsys.readouterr().out
    assert "https://judge.example:443" in out and "saved key" in out
    assert kinds(root) == set()


def test_init_trusts_the_servers_it_was_told_to_use(monkeypatch, capsys):
    monkeypatch.setenv("CARTA_QDRANT_URL", "https://qdrant.example")
    trust.trust_init_servers()
    assert trust.is_trusted(Q) and Q in capsys.readouterr().out


def test_import_asks_about_the_server_on_the_command_line(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli(monkeypatch, "import", "x.tar.gz", "--qdrant-url", Q) == 1
    assert f"carta trust {Q}" in capsys.readouterr().err


def test_the_check_is_cheap(tmp_path):
    """Every prompt pays for it. The bound is loose for slow CI; it is ~0.1 ms here."""
    trust.trust_origins([Q, G], via="t")
    for i in range(300):
        registry.register_project(tmp_path / f"r{i}", f"other{i}", Q)
    root = project(tmp_path / "p", "alpha", Q, embed={"ollama_url": G})
    _register(root, "alpha")
    cfg = cfg_of(root)
    trust.problems(cfg)
    t0 = time.perf_counter()
    for _ in range(100):
        assert not trust.problems(cfg)
    assert (time.perf_counter() - t0) / 100 < 0.005
