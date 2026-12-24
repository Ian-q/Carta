"""Tests for MCP server scaffold and tool handlers."""
import ast
import concurrent.futures
import json
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock, Mock

import pytest

# Store the real module for reference
_REAL_SERVER_MODULE = None

def _get_server_module():
    """Import and return the carta.mcp.server module, clearing cache first."""
    global _REAL_SERVER_MODULE
    
    # Clear any cached carta.mcp modules
    modules_to_clear = [k for k in sys.modules.keys() if k.startswith('carta.mcp')]
    # Also clear the mocked mcp modules from test_mcp_server.py
    for mod in ['mcp', 'mcp.server', 'mcp.server.fastmcp']:
        if mod in sys.modules:
            modules_to_clear.append(mod)
    
    for mod in modules_to_clear:
        del sys.modules[mod]
    
    # Now import fresh
    from carta.mcp import server
    _REAL_SERVER_MODULE = server
    return server


# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------

_TEST_CFG = {
    "project_name": "test-project",
    "qdrant_url": "http://localhost:6333",
    "embed": {
        "ollama_url": "http://localhost:11434",
        "ollama_model": "nomic-embed-text:latest",
        "chunking": {"max_tokens": 800, "overlap_fraction": 0.15},
    },
    "search": {"top_n": 5},
    "cross_project_recall": {
        "enabled": False,
        "project_filter": {"mode": "all", "projects": []},
    },
}

_MOCK_REPO_ROOT = Path("/tmp/test-project")

# Helper to check if running in CI
def _running_in_ci():
    import os
    return os.environ.get("CI", "") == "true"


# ---------------------------------------------------------------------------
# Existing scaffold tests (must remain passing)
# ---------------------------------------------------------------------------

def test_server_module_has_no_print_calls():
    """MCP server must never call print() — stdout is JSON-RPC only."""
    server_path = Path(__file__).parent.parent / "server.py"
    tree = ast.parse(server_path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id == "print":
                assert False, f"server.py contains print() call at line {node.lineno}"


def test_server_module_has_no_sys_exit():
    """MCP server must never call sys.exit() — use structured errors."""
    server_path = Path(__file__).parent.parent / "server.py"
    tree = ast.parse(server_path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "exit":
                if isinstance(func.value, ast.Name) and func.value.id == "sys":
                    assert False, f"server.py contains sys.exit() call at line {node.lineno}"


def test_server_configures_stderr_logging():
    """All logging must go to stderr, not stdout."""
    server_path = Path(__file__).parent.parent / "server.py"
    source = server_path.read_text()
    assert "stream=sys.stderr" in source, "server.py must configure logging to stderr"


def test_mcp_json_exists_and_valid():
    """.mcp.json at project root registers carta-mcp.
    
    Note: This test runs from source checkout where .mcp.json should exist.
    Skip if running from installed package without a .mcp.json.
    """
    mcp_json_path = Path(__file__).parent.parent.parent.parent / ".mcp.json"
    if not mcp_json_path.exists():
        pytest.skip(f".mcp.json not found at {mcp_json_path} - run from project root")
    data = json.loads(mcp_json_path.read_text())
    assert "mcpServers" in data
    assert "carta" in data["mcpServers"]
    assert data["mcpServers"]["carta"]["command"] == "carta-mcp"


def test_server_main_is_callable():
    """main() must be importable and callable."""
    server = _get_server_module()
    assert callable(server.main)


# ---------------------------------------------------------------------------
# carta_search tests
# ---------------------------------------------------------------------------

def _patch_server_functions(server_module, **kwargs):
    """Helper to patch functions in the server module.
    
    This patches the module's __dict__ directly, which is what decorated
    functions use for global lookups.
    """
    patches = {}
    originals = {}
    
    for name, mock_or_value in kwargs.items():
        if isinstance(mock_or_value, Mock):
            # It's already a Mock/MagicMock, use it directly
            mock = mock_or_value
        elif callable(mock_or_value) and not isinstance(mock_or_value, (Mock, type)):
            # It's a function/side_effect callable (not a Mock and not a class)
            mock = MagicMock(side_effect=mock_or_value)
        else:
            # It's a return value
            mock = MagicMock(return_value=mock_or_value)
        
        originals[name] = server_module.__dict__.get(name)
        server_module.__dict__[name] = mock
        patches[name] = mock
    
    return patches, originals


def _restore_server_functions(server_module, originals):
    """Restore original functions after test."""
    for name, original in originals.items():
        if original is not None:
            server_module.__dict__[name] = original
        else:
            # Wasn't there before, remove it
            server_module.__dict__.pop(name, None)


# carta_search delegates to the CLI's run_search (#179); ranking parity against a fake
# Qdrant lives in test_search_parity.py. These cover the wrapper: shape, depth, scope.

def _fake_run_search(hits):
    """A run_search stand-in that honours the requested depth like the real one."""
    def fake(query, cfg, **kwargs):
        return [dict(h) for h in hits][:cfg["search"]["top_n"]]
    return fake


def test_carta_search_returns_scored_results():
    """Happy path: returns list of dicts with score, source, excerpt keys."""
    server = _get_server_module()
    hits = [
        {"score": 0.95, "source": "docs/spec.pdf", "excerpt": "some text here"},
        {"score": 0.88, "source": "docs/ref.pdf", "excerpt": "other text"},
        {"score": 0.72, "source": "docs/guide.pdf", "excerpt": "guide text"},
    ]
    patches, originals = _patch_server_functions(
        server, _load_cfg=_TEST_CFG, _repo_root_from_cfg=_MOCK_REPO_ROOT,
        run_search=_fake_run_search(hits),
    )
    try:
        result = server.carta_search("test query")
        assert [r["source"] for r in result] == [h["source"] for h in hits]
        for item in result:
            assert {"score", "source", "excerpt", "page", "section_heading"} <= item.keys()
    finally:
        _restore_server_functions(server, originals)


def test_carta_search_truncates_excerpt():
    """Excerpts longer than 300 chars are truncated to 300."""
    server = _get_server_module()
    patches, originals = _patch_server_functions(
        server, _load_cfg=_TEST_CFG, _repo_root_from_cfg=_MOCK_REPO_ROOT,
        run_search=_fake_run_search([{"score": 0.9, "source": "a.pdf", "excerpt": "x" * 500}]),
    )
    try:
        assert len(server.carta_search("query")[0]["excerpt"]) == 300
    finally:
        _restore_server_functions(server, originals)


def test_carta_search_respects_top_k():
    """top_k becomes run_search's depth (search.top_n)."""
    server = _get_server_module()
    hits = [{"score": 0.9 - i * 0.1, "source": f"doc{i}.pdf", "excerpt": "t"} for i in range(5)]
    patches, originals = _patch_server_functions(
        server, _load_cfg=_TEST_CFG, _repo_root_from_cfg=_MOCK_REPO_ROOT,
        run_search=_fake_run_search(hits),
    )
    try:
        assert len(server.carta_search("query", top_k=2)) == 2
        assert patches["run_search"].call_args.args[1]["search"]["top_n"] == 2
    finally:
        _restore_server_functions(server, originals)


def test_carta_search_rounds_score():
    """Scores are rounded to 4 decimal places."""
    server = _get_server_module()
    patches, originals = _patch_server_functions(
        server, _load_cfg=_TEST_CFG, _repo_root_from_cfg=_MOCK_REPO_ROOT,
        run_search=_fake_run_search([{"score": 0.123456789, "source": "a.pdf", "excerpt": "t"}]),
    )
    try:
        assert server.carta_search("query")[0]["score"] == round(0.123456789, 4)
    finally:
        _restore_server_functions(server, originals)


def test_carta_search_empty_results_is_an_empty_list():
    """Nothing embedded yet (every collection missing) is [] — not an error."""
    server = _get_server_module()
    patches, originals = _patch_server_functions(
        server, _load_cfg=_TEST_CFG, _repo_root_from_cfg=_MOCK_REPO_ROOT,
        run_search=_fake_run_search([]),
    )
    try:
        assert server.carta_search("query") == []
    finally:
        _restore_server_functions(server, originals)


def test_carta_search_config_not_found():
    """FileNotFoundError from _load_cfg returns service_unavailable error dict."""
    server = _get_server_module()

    def raise_not_found(*args, **kwargs):
        raise FileNotFoundError("no config")

    patches, originals = _patch_server_functions(
        server, _load_cfg=raise_not_found, _repo_root_from_cfg=_MOCK_REPO_ROOT,
    )
    try:
        result = server.carta_search("query")
        assert result["error"] == "service_unavailable"
        assert "detail" in result
    finally:
        _restore_server_functions(server, originals)


@pytest.mark.parametrize("scope", ["repo", "shared"])
def test_carta_search_forwards_scope(scope):
    server = _get_server_module()
    patches, originals = _patch_server_functions(
        server, _load_cfg=_TEST_CFG, _repo_root_from_cfg=_MOCK_REPO_ROOT,
        run_search=_fake_run_search([{"score": 0.9, "source": "a.pdf", "excerpt": "t"}]),
    )
    try:
        assert isinstance(server.carta_search("query", scope=scope), list)
        assert patches["run_search"].call_args.kwargs["scope"] == scope
    finally:
        _restore_server_functions(server, originals)


def test_carta_search_invalid_scope():
    """Invalid scope returns invalid_request error, without searching."""
    server = _get_server_module()
    patches, originals = _patch_server_functions(
        server, _load_cfg=_TEST_CFG, _repo_root_from_cfg=_MOCK_REPO_ROOT,
        run_search=_fake_run_search([]),
    )
    try:
        result = server.carta_search("query", scope="invalid")
        assert result["error"] == "invalid_request"
        patches["run_search"].assert_not_called()
    finally:
        _restore_server_functions(server, originals)


def test_carta_search_global_scope_is_removed_with_a_clear_message():
    """scope='global' searched carta_global_* collections nothing ever wrote (#190).
    The old value is still accepted by the schema and answered with an explanation."""
    server = _get_server_module()
    patches, originals = _patch_server_functions(
        server, _load_cfg=_TEST_CFG, _repo_root_from_cfg=_MOCK_REPO_ROOT,
        run_search=_fake_run_search([]),
    )
    try:
        result = server.carta_search("query", scope="global")
        assert result["error"] == "invalid_request"
        assert "removed" in result["detail"] and "'shared'" in result["detail"]
        patches["run_search"].assert_not_called()
    finally:
        _restore_server_functions(server, originals)


def test_carta_search_forwards_hypothetical():
    server = _get_server_module()
    patches, originals = _patch_server_functions(
        server, _load_cfg=_TEST_CFG, _repo_root_from_cfg=_MOCK_REPO_ROOT,
        run_search=_fake_run_search([]),
    )
    try:
        server.carta_search("why are prices stale",
                            hypothetical="CDN copies expire only after their TTL.")
        kwargs = patches["run_search"].call_args.kwargs
        assert kwargs["hypothetical"] == "CDN copies expire only after their TTL."
    finally:
        _restore_server_functions(server, originals)


def test_carta_search_keeps_one_visual_slot_for_agent_chosen_depth():
    """The visual cap is a fraction of top_k, so at a small agent-chosen top_k it
    rounds to 0; the MCP path asks run_search for a floor of one visual slot."""
    server = _get_server_module()
    patches, originals = _patch_server_functions(
        server, _load_cfg=_TEST_CFG, _repo_root_from_cfg=_MOCK_REPO_ROOT,
        run_search=_fake_run_search([]),
    )
    try:
        server.carta_search("query", top_k=2)
        assert patches["run_search"].call_args.kwargs["visual_floor"] == server._MCP_VISUAL_FLOOR == 1
    finally:
        _restore_server_functions(server, originals)


# ---------------------------------------------------------------------------
# carta_embed tests
# ---------------------------------------------------------------------------

def test_carta_embed_success():
    """Happy path: returns {"status": "ok", "chunks": N, "scope": "file"}."""
    server = _get_server_module()
    carta_embed = server.carta_embed
    
    patches, originals = _patch_server_functions(
        server,
        _load_cfg=_TEST_CFG,
        _repo_root_from_cfg=_MOCK_REPO_ROOT,
        run_embed_file={"status": "ok", "chunks": 5}
    )
    
    try:
        result = carta_embed("/tmp/test.pdf")
        assert result == {"status": "ok", "chunks": 5, "scope": "file"}
    finally:
        _restore_server_functions(server, originals)


def test_carta_embed_skipped():
    """Already-current file returns skipped dict."""
    server = _get_server_module()
    carta_embed = server.carta_embed
    
    skip_result = {"status": "skipped", "reason": "already embedded, file unchanged"}
    
    patches, originals = _patch_server_functions(
        server,
        _load_cfg=_TEST_CFG,
        _repo_root_from_cfg=_MOCK_REPO_ROOT,
        run_embed_file=skip_result
    )
    
    try:
        result = carta_embed("/tmp/test.pdf")
        assert result == skip_result
    finally:
        _restore_server_functions(server, originals)


def test_carta_embed_file_not_found():
    """FileNotFoundError returns file_not_found error dict."""
    server = _get_server_module()
    carta_embed = server.carta_embed
    
    def raise_not_found(*args, **kwargs):
        raise FileNotFoundError("no such file")
    
    patches, originals = _patch_server_functions(
        server,
        _load_cfg=_TEST_CFG,
        _repo_root_from_cfg=_MOCK_REPO_ROOT,
        run_embed_file=raise_not_found
    )
    
    try:
        result = carta_embed("/tmp/missing.pdf")
        assert isinstance(result, dict)
        assert result["error"] == "file_not_found"
        assert "detail" in result
    finally:
        _restore_server_functions(server, originals)


def test_carta_embed_timeout():
    """TimeoutError returns timeout error dict."""
    server = _get_server_module()
    carta_embed = server.carta_embed
    
    def raise_timeout(*args, **kwargs):
        raise concurrent.futures.TimeoutError()
    
    patches, originals = _patch_server_functions(
        server,
        _load_cfg=_TEST_CFG,
        _repo_root_from_cfg=_MOCK_REPO_ROOT,
        run_embed_file=raise_timeout
    )
    
    try:
        result = carta_embed("/tmp/test.pdf")
        assert isinstance(result, dict)
        assert result["error"] == "timeout"
        assert "detail" in result
    finally:
        _restore_server_functions(server, originals)


def test_carta_embed_service_unavailable():
    """RuntimeError returns service_unavailable error dict."""
    server = _get_server_module()
    carta_embed = server.carta_embed
    
    def raise_runtime(*args, **kwargs):
        raise RuntimeError("Cannot connect")
    
    patches, originals = _patch_server_functions(
        server,
        _load_cfg=_TEST_CFG,
        _repo_root_from_cfg=_MOCK_REPO_ROOT,
        run_embed_file=raise_runtime
    )
    
    try:
        result = carta_embed("/tmp/test.pdf")
        assert isinstance(result, dict)
        assert result["error"] == "service_unavailable"
        assert "detail" in result
    finally:
        _restore_server_functions(server, originals)


def test_carta_embed_force_passed():
    """force=True is forwarded to run_embed_file."""
    server = _get_server_module()
    carta_embed = server.carta_embed
    
    mock_embed = MagicMock(return_value={"status": "ok", "chunks": 3})
    
    patches, originals = _patch_server_functions(
        server,
        _load_cfg=_TEST_CFG,
        _repo_root_from_cfg=_MOCK_REPO_ROOT,
        run_embed_file=mock_embed
    )
    
    try:
        carta_embed("/tmp/test.pdf", force=True)
        call_kwargs = mock_embed.call_args
        assert call_kwargs.kwargs.get("force") is True or (
            len(call_kwargs.args) >= 3 and call_kwargs.args[2] is True
        )
    finally:
        _restore_server_functions(server, originals)


# ---------------------------------------------------------------------------
# carta_scan tests
# ---------------------------------------------------------------------------

def test_carta_scan_returns_pending_and_drift():
    """Happy path: returns dict with pending and drift path lists."""
    server = _get_server_module()
    carta_scan = server.carta_scan
    
    pending_issues = [{"type": "embed_induction_needed", "doc": "a.pdf"}]
    drift_issues = [{"type": "embed_drift", "doc": "b.pdf"}]
    
    patches, originals = _patch_server_functions(
        server,
        _load_cfg=_TEST_CFG,
        _repo_root_from_cfg=_MOCK_REPO_ROOT,
        check_embed_induction_needed=pending_issues,
        check_embed_drift=drift_issues
    )
    
    try:
        result = carta_scan()
        assert result == {"pending": ["a.pdf"], "drift": ["b.pdf"]}
    finally:
        _restore_server_functions(server, originals)


def test_carta_scan_empty():
    """No pending or drift files returns empty arrays."""
    server = _get_server_module()
    carta_scan = server.carta_scan
    
    patches, originals = _patch_server_functions(
        server,
        _load_cfg=_TEST_CFG,
        _repo_root_from_cfg=_MOCK_REPO_ROOT,
        check_embed_induction_needed=[],
        check_embed_drift=[]
    )
    
    try:
        result = carta_scan()
        assert result == {"pending": [], "drift": []}
    finally:
        _restore_server_functions(server, originals)


def test_carta_scan_config_not_found():
    """FileNotFoundError from _load_cfg returns service_unavailable error dict."""
    server = _get_server_module()
    carta_scan = server.carta_scan
    
    def raise_not_found(*args, **kwargs):
        raise FileNotFoundError("no config")
    
    patches, originals = _patch_server_functions(
        server,
        _load_cfg=raise_not_found,
    )
    
    try:
        result = carta_scan()
        assert isinstance(result, dict)
        assert result["error"] == "service_unavailable"
        assert "detail" in result
    finally:
        _restore_server_functions(server, originals)


# ---------------------------------------------------------------------------
# Visual page images
# ---------------------------------------------------------------------------

def test_load_image_as_base64_returns_empty_on_missing_file():
    """_load_image_as_base64 returns empty string when PNG doesn't exist."""
    from carta.mcp.server import _load_image_as_base64
    result = _load_image_as_base64(Path("/nonexistent/path.png"))
    assert result == ""


def test_carta_embed_returns_busy_when_lock_held(tmp_path):
    """carta_embed must refuse with a busy error (not race the cleanup-delete) when
    another live writer holds the embed lock — e.g. a CLI proj-a (audit CA-5/12)."""
    import os
    from unittest.mock import patch
    server = _get_server_module()

    # Lock held by THIS (live) process.
    lock = tmp_path / ".carta" / "embed.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text(str(os.getpid()))

    with patch.object(server, "_load_cfg", return_value=_TEST_CFG), \
         patch.object(server, "_repo_root_from_cfg", return_value=tmp_path), \
         patch.object(server, "run_embed") as mock_run_embed:
        result = server.carta_embed("all")

    assert result.get("error") == "busy"
    mock_run_embed.assert_not_called()  # must NOT write while another holds the lock


# ---------------------------------------------------------------------------
# carta_embed: stdout is the JSON-RPC transport — no scope may write to it (#177)
# ---------------------------------------------------------------------------

def _chatty(result):
    """A pipeline stand-in that prints to stdout the way the real one does (the
    ungated 'Warning:'/'Note:' lines in _embed_one_file), then returns `result`."""
    def fake(*args, **kwargs):
        print("Warning: notes.md: 0 extractable characters — skipped", flush=True)
        return dict(result)
    return fake


@pytest.mark.parametrize("scope,path,patch_name,result", [
    ("file", "docs/notes.md", "run_embed_file", {"status": "ok", "chunks": 0}),
    ("stale", None, "run_embed", {"reembedded": 0, "hashes_backfilled": 0}),
    ("all", None, "run_embed", {"embedded": 0, "skipped": 0, "errors": []}),
])
def test_carta_embed_writes_nothing_to_stdout(tmp_path, capsys, scope, path, patch_name, result):
    server = _get_server_module()
    (tmp_path / ".carta").mkdir()
    with patch.object(server, "_load_cfg", return_value=_TEST_CFG), \
         patch.object(server, "_repo_root_from_cfg", return_value=tmp_path), \
         patch.object(server, patch_name, side_effect=_chatty(result)):
        out = server.carta_embed(scope=scope, path=path)

    captured = capsys.readouterr()
    assert "error" not in out, out
    assert captured.out == "", f"scope={scope} leaked onto the MCP stream: {captured.out!r}"
    assert "0 extractable characters" in captured.err   # rerouted, not swallowed
