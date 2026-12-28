"""Machine-local credentials for remote Qdrant/Ollama, bound to one origin (#192)."""
import json
import os
import re
import stat
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from carta import auth, backend
from carta.auth import OLLAMA, QDRANT
from carta.qdrant import client_kwargs, make_client
from carta.trust import UntrustedServer, typed

KEY = "s3cret-key-0123456789"
Q = "https://qdrant.example:6333"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for var in auth.ENV_VARS.values():
        monkeypatch.delenv(var, raising=False)
    auth._warned.clear()


@pytest.fixture
def server():
    """A loopback server that records request headers; ``srv.reply`` sets the answer."""
    class Handler(BaseHTTPRequestHandler):
        def _any(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            srv.seen.append((self.path, dict(self.headers)))
            code, headers, body = srv.reply
            self.send_response(code)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        do_GET = do_POST = _any

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    srv.seen, srv.reply = [], (200, {}, b"{}")
    srv.url = typed(f"http://127.0.0.1:{srv.server_port}")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


# --- storage and binding ----------------------------------------------------

def test_saved_file_is_private_and_round_trips():
    auth.save(QDRANT, "https://Qdrant.example/", KEY)
    assert stat.S_IMODE(auth.credentials_path().stat().st_mode) == 0o600
    assert auth.lookup(QDRANT, Q).key == KEY          # port 6333 is Qdrant's default
    assert auth.lookup(OLLAMA, Q) is None             # bound to the service too
    assert auth.remove(QDRANT, Q) and auth.lookup(QDRANT, Q) is None


@pytest.mark.parametrize("url", [
    "https://evil.example:6333", "https://qdrant.example:6334", "http://qdrant.example:6333",
    "https://qdrant.example.evil.example:6333", "https://qdrant.example:6333@evil.example",
    "https://qdrant.example:6333//evil.example/x", "https://qdrant.example:6333/prefix",
    "https://qdrant.example:6333\\@evil.example", "https://qdrant.example:6333?x=1",
    "https://qdrant.example:6333#@evil.example", "", None, 7,
])
def test_key_never_follows_the_config_elsewhere(url):
    auth.save(QDRANT, Q, KEY)
    assert auth.lookup(QDRANT, url) is None
    try:
        kwargs = client_kwargs(url=url, timeout=1)
    except UntrustedServer as e:            # not a usable URL at all
        kwargs = {"error": str(e)}
    assert KEY not in repr(kwargs)


def test_plain_http_needs_opt_in(capsys):
    url = "http://gpu-box.example:11434"
    with pytest.raises(auth.CredentialError) as e:
        auth.save(OLLAMA, url, KEY)
    assert KEY not in str(e.value)
    auth.save(OLLAMA, url, KEY, allow_http=True)
    assert auth.lookup(OLLAMA, url).key == KEY
    # The opt-in is stored per origin: without it the key is withheld, and said so once.
    p = auth.credentials_path()
    data = json.loads(p.read_text())
    data["services"][OLLAMA][url]["allow_http"] = "yes"     # only a real true counts
    p.write_text(json.dumps(data))
    assert auth.lookup(OLLAMA, url) is None and auth.lookup(OLLAMA, url) is None
    err = capsys.readouterr().err
    assert err.count("was not sent") == 1 and KEY not in err


def test_loopback_http_is_allowed_but_not_dot_localhost_names():
    assert auth.save(QDRANT, "http://localhost:6333", KEY)
    assert auth.save(QDRANT, "http://[::1]:6333", KEY)
    with pytest.raises(auth.CredentialError):
        auth.save(QDRANT, "http://box.localhost:6333", KEY)


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
def test_group_readable_file_is_refused_and_not_overwritten(capsys):
    auth.save(QDRANT, Q, KEY)
    auth.credentials_path().chmod(0o640)
    assert auth.lookup(QDRANT, Q) is None
    assert "chmod 600" in capsys.readouterr().err
    with pytest.raises(auth.CredentialError):
        auth.save(QDRANT, Q, "other")


def test_env_value_carries_its_own_origin(monkeypatch, capsys):
    monkeypatch.setenv("CARTA_QDRANT_AUTH", f"{Q} {KEY}")
    assert auth.lookup(QDRANT, Q).key == KEY
    assert auth.lookup(QDRANT, "https://evil.example:6333") is None
    monkeypatch.setenv("CARTA_QDRANT_AUTH", KEY)            # a bare key is sent nowhere
    assert auth.lookup(QDRANT, Q) is None
    err = capsys.readouterr().err
    assert "ignored" in err and KEY not in err
    monkeypatch.setenv("CARTA_OLLAMA_AUTH", f"http://gpu-box.example:11434 {KEY} allow-http")
    assert auth.lookup(OLLAMA, "http://gpu-box.example:11434").key == KEY


@pytest.mark.parametrize("key", ["", "two words", "new\nline", "caf\u00e9"])
def test_bad_keys_are_refused(key):
    with pytest.raises(auth.CredentialError):
        auth.save(QDRANT, Q, key)


# --- requests ---------------------------------------------------------------

def test_ollama_request_sends_bearer_despite_netrc(server, monkeypatch, tmp_path):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login a password b\n")
    monkeypatch.setenv("NETRC", str(netrc))
    auth.save(OLLAMA, server.url, KEY)
    from carta.embed.embed import get_embedding
    server.reply = (200, {}, b'{"embedding": [0.5]}')
    assert get_embedding("x", ollama_url=server.url) == [0.5]
    path, headers = server.seen[0]
    assert path == "/api/embeddings" and headers["Authorization"] == f"Bearer {KEY}"


def test_no_saved_key_sends_none(server):
    backend.ollama("get", server.url, "/api/tags")
    backend.qdrant("get", server.url, "/collections")
    for _, headers in server.seen:
        assert "Authorization" not in headers and "api-key" not in headers


def test_plain_http_key_bypasses_the_proxy(server, monkeypatch):
    for var in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(var, "http://proxy.invalid:3128")
    for var in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(var, raising=False)
    auth.save(QDRANT, server.url, KEY)
    assert backend.qdrant("get", server.url, "/collections").status_code == 200
    server.reply = (200, {}, b'{"result": {"collections": []}, "status": "ok", "time": 0}')
    make_client(url=server.url, timeout=5).get_collections()
    assert all(h.get("api-key") == KEY for _, h in server.seen) and len(server.seen) == 2


def test_redirects_are_not_followed_with_a_key(server):
    server.reply = (307, {"Location": f"{server.url}/elsewhere"}, b"")
    auth.save(QDRANT, server.url, KEY)
    with pytest.raises(backend.RedirectRefused):
        backend.qdrant("get", server.url, "/healthz")
    with pytest.raises(Exception) as e:
        make_client(url=server.url, timeout=5).get_collections()
    assert KEY not in str(e.value)
    assert [p for p, _ in server.seen] == ["/healthz", "/collections"]


def test_echoed_key_is_scrubbed_from_errors(server):
    server.reply = (401, {}, f'{{"error": "bad key {KEY}"}}'.encode())
    auth.save(QDRANT, server.url, KEY)
    auth.save(OLLAMA, server.url, KEY)
    from carta.embed.embed import get_embedding
    for call in (lambda: get_embedding("x", ollama_url=server.url),
                 lambda: make_client(url=server.url, timeout=5).get_collections()):
        with pytest.raises(Exception) as e:
            call()
        assert "[redacted]" in str(e.value) and KEY not in str(e.value) + repr(e.value)


@pytest.mark.parametrize("escape", [json.dumps, lambda s: json.dumps(s).replace("/", "\\/"),
                                    lambda s: json.dumps(s).replace("<", "\\u003C")])
def test_json_escaped_echo_is_scrubbed(server, escape):
    key = 'ab"c\\d/e<f.g'
    server.reply = (401, {}, f'{{"error": {escape("bad key " + key)}, "n": "keep"}}'.encode())
    auth.save(QDRANT, server.url, key)
    body = backend.qdrant("get", server.url, "/collections").text
    assert json.loads(body) == {"error": "bad key [redacted]", "n": "keep"}
    with pytest.raises(Exception) as e:
        make_client(url=server.url, timeout=5).get_collections()
    assert "[redacted]" in str(e.value) and "e<f" not in str(e.value)


def test_client_builders_outside_the_factory_attach_the_key(server, minimal_cfg):
    from carta.sessions.brief import build_brief
    auth.save(QDRANT, server.url, KEY)
    server.reply = (404, {}, b"{}")
    try:
        build_brief({**minimal_cfg, "qdrant_url": server.url}, Path.cwd())
    except Exception:
        pass
    assert server.seen and all(h.get("api-key") == KEY for _, h in server.seen)


def test_no_request_bypasses_the_shared_paths():
    """Every Ollama/Qdrant request goes through carta.backend or carta.qdrant."""
    pkg = Path(auth.__file__).parent
    allowed = {
        "backend.py", "qdrant.py", "update/checker.py",         # PyPI
        "install/auto_fix.py", "install/preflight.py",          # localhost /healthz only
        "sessions/brief.py", "scanner/scanner.py",              # client_kwargs, checked below
    }
    pat = re.compile(r"requests\.(get|post|put|delete|request|Session)\(|\bQdrantClient\(")
    for p in pkg.rglob("*.py"):
        rel = p.relative_to(pkg).as_posix()
        if "tests" in p.parts or rel in allowed:
            continue
        assert not pat.search(p.read_text()), f"{rel} bypasses carta.backend / carta.qdrant"
    for rel in ("sessions/brief.py", "scanner/scanner.py"):
        text = (pkg / rel).read_text()
        assert text.count("QdrantClient(") == text.count("QdrantClient(**") == 1


# --- surfaces ---------------------------------------------------------------

def _carta(monkeypatch, *argv, stdin=""):
    import io
    import sys
    from carta.cli import main
    monkeypatch.setattr(sys, "argv", ["carta", *argv])
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    try:
        main()
    except SystemExit as e:
        return e.code or 0
    return 0


def test_cli_never_prints_the_key(monkeypatch, capsys):
    assert _carta(monkeypatch, "auth", "set", "qdrant", "--url", Q, stdin=KEY + "\n") == 0
    assert _carta(monkeypatch, "auth", "set", "ollama", "--url", "http://gpu-box.example:11434",
                  stdin=KEY) == 1
    assert _carta(monkeypatch, "auth", "list") == 0
    out = capsys.readouterr()
    assert Q in out.out and "--allow-http" in out.err
    assert KEY not in out.out + out.err
    assert _carta(monkeypatch, "auth", "remove", "qdrant", "--url", Q) == 0
    assert _carta(monkeypatch, "auth", "list") == 0
    assert "No keys saved" in capsys.readouterr().out


def test_doctor_reports_the_key_state_without_the_key(server, minimal_cfg):
    from carta.hook.health import check_endpoints
    cfg = {**minimal_cfg, "qdrant_url": server.url,
           "embed": {**minimal_cfg["embed"], "ollama_url": server.url}}
    server.reply = (200, {}, b'{"models": []}')
    auth.save(QDRANT, server.url, KEY)
    items = {i.name: i for i in check_endpoints(cfg)}
    assert items["endpoint_qdrant_auth"].status == "pass"
    assert KEY not in repr(items)
    auth.remove(QDRANT, server.url)
    assert "endpoint_qdrant_auth" not in {i.name for i in check_endpoints(cfg)}
    server.reply = (401, {}, b"")
    items = {i.name: i for i in check_endpoints(cfg)}
    assert items["endpoint_ollama_query_auth"].status == "fail"
    assert "none is saved" in items["endpoint_ollama_query_auth"].message


@pytest.mark.parametrize("code", [307, 404, 503])
def test_doctor_does_not_call_a_key_accepted_unless_the_server_said_so(server, code):
    from carta.hook.health import _auth_items
    auth.save(QDRANT, server.url, KEY)
    server.reply = (code, {}, b"")
    [item] = _auth_items("x", QDRANT, server.url, "/collections")
    assert item.status == "warn" and str(code) in item.message


def test_doctor_suggests_only_a_canonical_origin_from_repo_config(server):
    from carta.hook.health import _auth_items
    server.reply = (401, {}, b"")
    [item] = _auth_items("x", QDRANT, server.url + "/", "/collections")
    assert item.suggestion.endswith(f"carta auth set qdrant --url {server.url}")
    assert "this repo's config" in item.suggestion
    [item] = _auth_items("x", QDRANT, server.url + "/prefix", "/collections")
    assert item.status == "fail" and "auth set" not in item.suggestion
