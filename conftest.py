import os
import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Suite isolation (#186): no real network, no real Qdrant/Ollama, no reads or
# writes of the developer's HOME, git config or update cache.
# ---------------------------------------------------------------------------

_NETGUARD_DIR = Path(__file__).resolve().parent / "testsupport" / "netguard"


def pytest_configure(config):
    """Install the network guard for the whole session, here and in children.

    Session-wide rather than per-test so network calls made at import or
    collection time are caught too. ``CARTA_TEST_ALLOW_NETWORK=1`` opts out (for
    a deliberate local experiment; never set it in CI).
    """
    if os.environ.get("CARTA_TEST_ALLOW_NETWORK") == "1":
        return
    sys.path.insert(0, str(_NETGUARD_DIR))
    import carta_netguard

    carta_netguard.install()
    # Python subprocesses (``python -m carta.cli``, hook scripts that run carta)
    # import sitecustomize.py from this directory and install the same guard.
    os.environ["CARTA_TEST_NETGUARD"] = "1"
    existing = os.environ.get("PYTHONPATH")
    os.environ["PYTHONPATH"] = (str(_NETGUARD_DIR) if not existing
                                else f"{_NETGUARD_DIR}{os.pathsep}{existing}")


_GITCONFIG = """\
[user]
\tname = Carta Test
\temail = test@example.invalid
[commit]
\tgpgsign = false
[tag]
\tgpgsign = false
"""


@pytest.fixture(autouse=True)
def isolate_user_machine(tmp_path_factory, monkeypatch):
    """Point HOME, the XDG dirs and git's global config at a throwaway dir.

    Nothing a test does may read or write the developer's ``~/.claude``,
    ``~/.carta``, ``~/.config`` or global git config. Git gets an identity and
    signing switched off, so ``git commit`` in a test repo never prompts for a
    key or fails for want of ``user.email``. The passive PyPI update notice is
    off (``CARTA_UPDATE_CHECK=0``); tests of it re-enable it themselves.
    """
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    for var, sub in (("XDG_CONFIG_HOME", ".config"), ("XDG_CACHE_HOME", ".cache"),
                     ("XDG_DATA_HOME", ".local/share"), ("XDG_STATE_HOME", ".local/state")):
        d = home / sub
        d.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(var, str(d))
    gitconfig = home / ".gitconfig"
    gitconfig.write_text(_GITCONFIG)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("CARTA_UPDATE_CHECK", "0")


@pytest.fixture(autouse=True)
def isolate_carta_home(tmp_path_factory, monkeypatch):
    """Point ``CARTA_HOME`` at a throwaway dir for every test.

    ``~/.carta`` is machine-level carta state (the project registry, and now the
    hook's retrieval traces). No test may read or write the developer's real
    one — a hook test that runs ``main()`` would otherwise append a trace record
    to the actual ``~/.carta/traces/``. Tests that care about the location set
    ``CARTA_HOME`` themselves; this fixture only guarantees a safe default.
    """
    monkeypatch.setenv("CARTA_HOME", str(tmp_path_factory.mktemp("carta-home")))


class _AnyServer(set):
    """Stands in for ``carta.trust._process_origins``: every server is trusted."""

    def __contains__(self, origin):
        return True


@pytest.fixture(autouse=True)
def trust_fake_servers(monkeypatch, request):
    """Tests name made-up remote hosts and mock the requests to them, so by default
    every server counts as trusted. ``@pytest.mark.real_trust`` keeps the real check;
    URL parsing, project approval and the saved-key rules are always real."""
    from carta import trust
    trust._cache.clear()
    trust.project_key.cache_clear()
    real = request.node.get_closest_marker("real_trust") is not None
    monkeypatch.setattr(trust, "_process_origins", set() if real else _AnyServer())


class _OfflineBM25:
    """Stand-in for fastembed's ``SparseTextEmbedding``: bag-of-words term counts over
    hashed tokens, no download. Same interface the encoder in carta/embed/sparse.py uses."""

    def __init__(self, model_name: str = ""):
        self.model_name = model_name

    @staticmethod
    def _vec(text: str):
        import hashlib
        from types import SimpleNamespace
        counts: dict[int, float] = {}
        for w in text.lower().split():
            i = int(hashlib.md5(w.encode()).hexdigest()[:6], 16)
            counts[i] = counts.get(i, 0.0) + 1.0
        idx = sorted(counts)
        return SimpleNamespace(indices=idx, values=[counts[i] for i in idx])

    def embed(self, texts):
        return (self._vec(t) for t in texts)

    def query_embed(self, texts):
        return (self._vec(t) for t in texts)


@pytest.fixture(autouse=True)
def offline_bm25(monkeypatch):
    """Never load the real BM25 model in tests (#180).

    fastembed is a core dependency, so every install — CI included — creates hybrid
    collections and encodes BM25 vectors. The real ``Qdrant/bm25`` model downloads from
    the Hugging Face hub on first use; tests must not touch the network. Opt back in for
    the real-model tests with CARTA_REAL_MODEL_TESTS=1.
    """
    import os
    if os.environ.get("CARTA_REAL_MODEL_TESTS"):
        return
    from carta.embed import sparse
    monkeypatch.setattr(sparse, "_model", lambda model_name: _OfflineBM25(model_name))


@pytest.fixture
def minimal_cfg():
    """Canonical minimal config dict for tests across the carta package."""
    return {
        "project_name": "test-project",
        "qdrant_url": "http://localhost:6333",
        "docs_root": "docs/",
        "stale_threshold_days": 30,
        "needs_input_at_audit_count": 3,
        "anchor_doc": "CLAUDE.md",
        "excluded_paths": ["node_modules/", ".venv/", "*.tmp"],
        "contradiction_types": ["version numbers"],
        "search": {"top_n": 5},
        "embed": {
            "reference_docs_path": "docs/reference/",
            "audio_path": "docs/audio/",
            "ollama_url": "http://localhost:11434",
            "ollama_model": "nomic-embed-text:latest",
            "chunking": {"max_tokens": 800, "overlap_fraction": 0.15},
        },
        "proactive_recall": {
            "similarity_threshold": 0.78,
            "max_results": 3,
            "ollama_judge": False,
            "ollama_model": "phi3.5-mini",
        },
        "cross_project_recall": {
            "enabled": False,
            "project_filter": {"mode": "all", "projects": []},
        },
        "modules": {
            "doc_audit": True,
            "doc_embed": True,
            "doc_search": True,
            "session_memory": True,
            "proactive_recall": True,
        },
    }


@pytest.fixture
def minimal_config_yaml():
    """Canonical minimal config as a YAML string for tests that need file content."""
    return (
        "project_name: test-project\n"
        "qdrant_url: http://localhost:6333\n"
    )
