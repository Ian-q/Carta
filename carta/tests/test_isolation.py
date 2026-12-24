"""The suite's isolation guarantees (#186), checked so they cannot silently rot.

The root ``conftest.py`` blocks real network (in-process and in Python
subprocesses), points HOME / XDG / git config at throwaway dirs and turns off
the passive PyPI update notice. These tests pin each of those.
"""
import os
import pwd
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest


def _real_home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


# --- network ---------------------------------------------------------------

def test_remote_connect_is_refused_fast():
    t0 = time.monotonic()
    with pytest.raises(OSError):
        socket.create_connection(("pypi.org", 443), timeout=30)
    # No DNS round trip and no TCP handshake: the guard refuses before either.
    assert time.monotonic() - t0 < 5


def test_remote_ip_connect_is_refused():
    with pytest.raises(ConnectionRefusedError, match="netguard"):
        socket.create_connection(("192.0.2.1", 80), timeout=30)


@pytest.mark.parametrize("port", [6333, 6334, 11434])
def test_local_qdrant_and_ollama_ports_are_refused(port):
    with pytest.raises(ConnectionRefusedError, match="netguard"):
        socket.create_connection(("127.0.0.1", port), timeout=30)
    with pytest.raises(ConnectionRefusedError, match="netguard"):
        socket.create_connection(("localhost", port), timeout=30)


def test_requests_to_ollama_fail_without_reaching_it():
    import requests
    with pytest.raises(requests.ConnectionError):
        requests.get("http://localhost:11434/api/tags", timeout=30)


def test_loopback_on_other_ports_still_works():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    try:
        client = socket.create_connection(server.getsockname(), timeout=5)
        client.close()
    finally:
        server.close()


def test_python_subprocess_inherits_the_guard():
    code = (
        "import socket\n"
        "try:\n"
        "    socket.create_connection(('127.0.0.1', 11434), timeout=30)\n"
        "except ConnectionRefusedError as e:\n"
        "    print('refused:', e)\n"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert "netguard" in r.stdout, r.stdout + r.stderr


# --- the user's machine ----------------------------------------------------

def test_home_is_a_throwaway_dir():
    assert Path.home() != _real_home()
    assert Path(os.environ["HOME"]) == Path.home()
    assert Path("~").expanduser() == Path.home()


@pytest.mark.parametrize("var", ["XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"])
def test_xdg_dirs_live_under_the_fake_home(var):
    assert Path(os.environ[var]).is_relative_to(Path.home())


def test_git_global_config_is_isolated_and_unsigned(tmp_path):
    cfg = Path(os.environ["GIT_CONFIG_GLOBAL"])
    assert cfg.is_relative_to(Path.home())
    assert os.environ.get("GIT_CONFIG_NOSYSTEM") == "1"

    def git(*args):
        return subprocess.run(["git", *args], cwd=tmp_path, capture_output=True, text=True,
                              timeout=60)

    assert git("config", "--get", "commit.gpgsign").stdout.strip() == "false"
    assert git("config", "--get", "tag.gpgsign").stdout.strip() == "false"
    git("init", "-q")
    r = git("commit", "-q", "--allow-empty", "-m", "x")
    assert r.returncode == 0, r.stderr


def test_passive_update_check_is_off():
    from unittest.mock import patch
    from carta.update.checker import maybe_notify

    with patch("carta.update.checker.check_for_update") as check:
        maybe_notify(None, {"update_check": True})
    check.assert_not_called()


# --- timeouts --------------------------------------------------------------

def test_a_default_per_test_timeout_is_configured(request):
    assert float(request.config.getini("timeout")) > 0
