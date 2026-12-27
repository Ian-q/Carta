"""Carta MCP server — stdio JSON-RPC transport.

Wire-protocol discipline:
- stdout is RESERVED for JSON-RPC framing. Never call print() in this module.
- All log output goes to stderr via the logging module.
- Never call sys.exit() — return structured errors instead.
- Tool handlers (Phase 2) must catch all exceptions and return error dicts.
"""
import base64
import concurrent.futures
import contextlib
import logging
import sys
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from typing import Literal, Optional, Union

from carta import trust
from carta.config import find_config, load_config, ConfigError
from carta.embed.containment import OutsideRepoError
from carta.embed.orchestrator import run_embed_file, run_embed, FILE_TIMEOUT_S
from carta.search.focus import run_focus
from carta.search.hybrid import QueryEmbeddingError
from carta.search.search import run_search
from carta.embed.lock import embed_lock, EmbedLockHeld
from carta.scanner.scanner import check_embed_induction_needed, check_embed_drift

# Direct ALL log output to stderr — stdout is reserved for JSON-RPC framing
logging.basicConfig(
    stream=sys.stderr,
    level=logging.WARNING,
    format="%(levelname)s [carta-mcp] %(message)s",
)

_logger = logging.getLogger(__name__)

mcp_server = FastMCP("carta")

# The visual cap is a fraction of the requested depth, and here that depth is chosen
# by the calling agent rather than by config. At the shipped visual_max_ratio of 0.2
# the cap rounds to 0 for top_k 1-2, suppressing the visual lane outright on exactly
# the narrow questions where one page image is the whole answer. Keep one slot.
_MCP_VISUAL_FLOOR = 1

_SEARCH_SCOPES = ("repo", "shared")


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def _load_cfg() -> dict:
    """Load carta config from nearest .carta/config.yaml ancestor.

    Raises ConfigError or FileNotFoundError if not found.
    """
    return load_config(find_config())


def _trust_error(cfg: dict) -> dict | None:
    """The error for a config whose servers this machine has not approved. Claude can
    call these tools in any cloned repo, so they never ask and never contact one."""
    if trust.problems(cfg):
        return {"error": "not_trusted", "detail": trust.REFUSED}
    return None


def _repo_root_from_cfg() -> Path:
    """Derive repo root from config file location (.carta is one level deep)."""
    return find_config().parent.parent


def _format_search_result(r: dict) -> dict:
    """Shape a raw search hit into the MCP wire dict: rounded score, page/section anchors,
    trust tier, truncated excerpt, and (for visual hits) the page image. Defensive .get()."""
    item = {
        "score": round(r.get("score", 0.0), 4),
        "source": r.get("source", ""),
        "page": r.get("page"),
        "section_heading": r.get("section_heading", ""),
        "excerpt": (r.get("excerpt") or "")[:300],
        "text_source": r.get("text_source", "text_layer"),
    }
    if r.get("text_source") == "ocr_visual":
        item["caveat"] = "OCR diagram description — unverified; call carta_focus for the page image."
    if r.get("type") == "visual":
        item["type"] = "visual"
        if r.get("image_b64"):
            item["image_b64"] = r["image_b64"]
    return item


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------

def carta_search(
    query: str,
    top_k: int = 5,
    scope: Literal["repo", "shared", "global"] = "repo",
    hypothetical: str | None = None,
) -> list[dict] | dict:
    """Search embedded project documentation for chunks relevant to query.

    Runs the same hybrid retrieval as `carta search` (BM25 + dense, fused by rank,
    one result per file, optional rerank) over text collections, and ColPali
    late-interaction retrieval over the visual collection when enabled. Visual
    results include image data that can be displayed by vision-capable clients.

    Args:
        query: Natural language search query.
        top_k: Maximum number of results to return (default 5).
        scope: Search scope - "repo" (current project only) or "shared" (project +
               permitted cross-project). "global" was removed and returns an error.
        hypothetical: Optional but recommended for any non-trivial question. Write 2-5
               sentences phrased the way THIS project's own docs/datasheets/plans would
               state the answer — your best guess, with plausible specifics. It does NOT
               need to be correct: it is blended into the semantic match so documents
               worded differently from the question are found (measured on the dense
               lane alone: MRR +0.24, recall@5 0.54 -> 0.77 on a hard eval set). It moves the semantic (dense)
               lane; the keyword lane searches with `query` alone unless the project
               sets `search.hyde.sparse`, and the visual (page-image) lane always does.

    Returns:
        List of result dicts: {score, source, page, section_heading, excerpt,
        text_source}, best first. `score` is the fused rank score, comparable only
        within one response. Visual results also include {type: "visual", image_b64}.
        On failure, returns {"error": "<type>", "detail": "<message>"}.
    """
    try:
        cfg = _load_cfg()
        repo_root = _repo_root_from_cfg()
    except (ConfigError, FileNotFoundError) as e:
        return {"error": "service_unavailable", "detail": str(e)}

    if scope == "global":
        # Still in the Literal so old callers get this message, not a schema error.
        from carta.search.scoped import GLOBAL_SCOPE_REMOVED
        return {"error": "invalid_request", "detail": GLOBAL_SCOPE_REMOVED}
    if scope not in _SEARCH_SCOPES:
        return {"error": "invalid_request",
                "detail": f"Invalid scope: {scope}. Must be one of {', '.join(_SEARCH_SCOPES)}."}

    refused = _trust_error(cfg)
    if refused:
        return refused
    try:
        # The CLI's run_search, so agents get the ranking `carta search` and
        # `carta eval` measure (#179). Only the depth differs: the agent picks it.
        search_cfg = {**cfg, "search": {**cfg.get("search", {}), "top_n": top_k}}
        # stdout is the JSON-RPC transport; nothing the pipeline prints may reach it.
        with contextlib.redirect_stdout(sys.stderr):
            results = run_search(query, search_cfg, hypothetical=hypothetical, scope=scope,
                                 visual_floor=_MCP_VISUAL_FLOOR)
    except QueryEmbeddingError as e:
        # A dead embedding backend is an error, never "no results" (#79).
        return {"error": "embedding_unavailable", "detail": str(e)}
    except ValueError as e:
        return {"error": "invalid_request", "detail": str(e)}
    except Exception as e:
        _logger.warning("carta_search failed: %s", e)
        return {"error": "service_unavailable", "detail": str(e)}

    formatted = []
    for r in results:
        if r.get("type") == "visual" and not r.get("image_b64") and r.get("png_path"):
            png = repo_root / r["png_path"]
            if png.exists():
                r = {**r, "image_b64": _load_image_as_base64(png)}
        formatted.append(_format_search_result(r))
    return formatted


# Registered via add_tool() rather than the @mcp_server.tool() decorator so carta_search
# stays a plain, callable function (the test suite mocks fastmcp, so the decorator would
# replace it with a MagicMock). Same rationale as carta_focus below.
mcp_server.add_tool(carta_search)


def carta_focus(source: str, query: str = "", top_k: int = 15) -> list[dict] | dict:
    """Go deep in ONE already-located file: page-anchored passages, an outline, and
    table/figure pages returned as images.

    Use AFTER carta_search has identified the relevant file — pass that result's `source`
    string here. With an EMPTY query, returns the file's section/page outline (a synthetic
    table of contents) so you can choose where to read.

    Args:
        source: Repo-relative file path (the `source` from a carta_search result; a
                trailing " (page N)" from a visual result is fine — it is stripped).
        query: Natural-language query. Empty string => outline mode.
        top_k: Maximum passages to return (default 15).

    Returns:
        List of dicts: {score, source, page, section_heading, excerpt, type, image_b64?}.
        `image_b64` is present on visual (table/figure) hits. On failure:
        {"error": "<type>", "detail": "<message>"}.
    """
    try:
        cfg = _load_cfg()
    except (ConfigError, FileNotFoundError) as e:
        return {"error": "service_unavailable", "detail": str(e)}

    refused = _trust_error(cfg)
    if refused:
        return refused
    try:
        results = run_focus(source, cfg, query=query, limit=top_k)
    except RuntimeError as e:
        return {"error": "service_unavailable", "detail": str(e)}
    except Exception as e:
        _logger.warning("carta_focus unexpected error: %s", e)
        return {"error": "service_unavailable", "detail": str(e)}

    formatted = []
    for r in results:
        item = {
            "score": round(r.get("score", 0.0), 4),
            "source": r.get("source", ""),
            "page": r.get("page"),
            "section_heading": r.get("section_heading", ""),
            "excerpt": (r.get("excerpt") or "")[:300],
            "type": r.get("type", "text"),
            "text_source": r.get("text_source", "text_layer"),
        }
        if r.get("image_b64"):
            item["image_b64"] = r["image_b64"]
        formatted.append(item)
    return formatted


# Registered via add_tool() rather than the @mcp_server.tool() decorator the sibling
# tools use. This is registration-equivalent (FastMCP's tool() decorator just calls
# add_tool(fn) then returns fn), but it keeps carta_focus a plain, callable function in
# this module's namespace. The test suite mocks out mcp.server.fastmcp, so the decorator
# would replace carta_focus with a MagicMock and make it un-unit-testable. Do not "fix"
# this back to the decorator without first making the carta_focus tests patch the mock.
mcp_server.add_tool(carta_focus)


def _load_image_as_base64(png_path: Path) -> str:
    """Load a PNG file and return as base64-encoded string.

    Args:
        png_path: Path to the PNG file.

    Returns:
        Base64-encoded image data.
    """
    try:
        with open(png_path, "rb") as f:
            return base64.b64encode(f.read()).decode("utf-8")
    except Exception as e:
        _logger.warning("Failed to load image %s: %s", png_path, e)
        return ""


@mcp_server.tool()
def carta_embed(
    scope: Literal["stale", "file", "all"] = "all",
    path: Optional[str] = None,
    force: bool = False,
) -> dict:
    """Embed files into the project's vector store with targeted scope control.

    Args:
        scope: Embedding scope — "all" (pending + files changed since embed), "file" (single file), or "stale" (only files changed since embed).
        path: Path to the file to embed (required when scope='file'). Relative or absolute.
        force: If True, re-embed even if file has not changed since last embed.

    Returns:
        {"status": "ok", ...} on success with scope-specific fields.
        {"error": "<type>", "detail": "..."} on failure.
    """
    try:
        cfg = _load_cfg()
    except (ConfigError, FileNotFoundError) as e:
        return {"error": "service_unavailable", "detail": str(e)}

    refused = _trust_error(cfg)
    if refused:
        return refused
    # Backward compat: if scope is not in valid enum and path is None, treat scope as path
    if scope not in ("stale", "file", "all") and path is None:
        path = scope
        scope = "file"

    # Single-writer lock (audit CA-5/12): carta_embed mutates the same Qdrant
    # collections as the CLI. Without the lock, an agent embedding here while the
    # maintainer runs `carta embed` (the proj-a scenario) — or two MCP calls —
    # would race their cleanup-deletes and drop freshly-written points. Hold the
    # shared .carta/embed.lock and refuse with a busy error rather than corrupt data.
    try:
        repo_root = _repo_root_from_cfg()
    except (FileNotFoundError, ConfigError) as e:
        return {"error": "service_unavailable", "detail": str(e)}
    lock_path = repo_root / ".carta" / "embed.lock"
    try:
        with embed_lock(lock_path):
            return _carta_embed_run(scope, path, force, cfg)
    except EmbedLockHeld as e:
        return {"error": "busy", "detail": f"another embed is already running (PID {e.pid}); retry shortly"}


def _carta_embed_run(scope, path, force, cfg) -> dict:
    """Run the scope-specific embed. The caller holds the single-writer embed lock.

    stdout is the MCP JSON-RPC transport, and the embed pipeline prints progress and
    warnings to it (e.g. the ungated "0 extractable characters" warning). One stray
    line corrupts the client's stream, so every scope runs with stdout sent to
    stderr — not per scope, which is how `file` was once left unguarded (#177).
    """
    with contextlib.redirect_stdout(sys.stderr):
        return _carta_embed_scoped(scope, path, force, cfg)


def _carta_embed_scoped(scope, path, force, cfg) -> dict:
    # scope='file' path
    if scope == "file":
        if path is None:
            return {"error": "invalid_request", "detail": "path is required when scope='file'"}
        file_path = Path(path)
        if not file_path.is_absolute():
            try:
                file_path = _repo_root_from_cfg() / file_path
            except (FileNotFoundError, ConfigError) as e:
                return {"error": "service_unavailable", "detail": str(e)}
        try:
            result = run_embed_file(file_path, cfg, force=force, verbose=False)
            result["scope"] = "file"
            return result
        except FileNotFoundError as e:
            return {"error": "file_not_found", "detail": str(e)}
        except OutsideRepoError as e:
            return {"error": "invalid_request", "detail": str(e)}
        except concurrent.futures.TimeoutError:
            return {"error": "timeout", "detail": f"Embed exceeded {FILE_TIMEOUT_S}s timeout for {path}"}
        except RuntimeError as e:
            detail = str(e)
            if "collection" in detail.lower() and "not found" in detail.lower():
                return {"error": "collection_not_found", "detail": detail}
            return {"error": "service_unavailable", "detail": detail}
        except Exception as e:
            _logger.warning("carta_embed scope=file unexpected error: %s", e)
            return {"error": "service_unavailable", "detail": str(e)}

    # scope='stale' path
    if scope == "stale":
        try:
            repo_root = _repo_root_from_cfg()
            # Same code path as plain `carta embed` (#152), restricted to files
            # changed since embed.
            summary = run_embed(repo_root, cfg, verbose=False, stale_only=True)
            out = {"status": "ok", "scope": "stale",
                   "reembedded": summary.get("reembedded", 0),
                   "hashes_backfilled": summary.get("hashes_backfilled", 0)}
            for key in ("failed", "partial", "errors", "timed_out", "still_running"):
                if summary.get(key):
                    out[key] = summary[key]
            return out
        except (ConfigError, FileNotFoundError) as e:
            return {"error": "service_unavailable", "detail": str(e)}
        except Exception as e:
            _logger.warning("carta_embed scope=stale unexpected error: %s", e)
            return {"error": "service_unavailable", "detail": str(e)}

    # scope='all' path (default)
    if scope == "all":
        try:
            repo_root = _repo_root_from_cfg()
            result = run_embed(repo_root, cfg, verbose=False)
            return result
        except (ConfigError, FileNotFoundError) as e:
            return {"error": "service_unavailable", "detail": str(e)}
        except RuntimeError as e:
            detail = str(e)
            if "collection" in detail.lower() and "not found" in detail.lower():
                return {"error": "collection_not_found", "detail": detail}
            return {"error": "service_unavailable", "detail": detail}
        except Exception as e:
            _logger.warning("carta_embed scope=all unexpected error: %s", e)
            return {"error": "service_unavailable", "detail": str(e)}


@mcp_server.tool()
def carta_scan() -> dict:
    """Scan project for files pending embed or drifted since last embed.

    Returns:
        {"pending": ["path/a.pdf", ...], "drift": ["path/b.pdf", ...]}
        On failure: {"error": "<type>", "detail": "..."}.
    """
    try:
        cfg = _load_cfg()
        repo_root = _repo_root_from_cfg()
    except (ConfigError, FileNotFoundError) as e:
        return {"error": "service_unavailable", "detail": str(e)}
    try:
        pending_issues = check_embed_induction_needed(repo_root, cfg)
        pending = [issue["doc"] for issue in pending_issues]
        drift_issues = check_embed_drift(repo_root, cfg)
        drift = [issue["doc"] for issue in drift_issues]
        return {"pending": pending, "drift": drift}
    except Exception as e:
        _logger.warning("carta_scan unexpected error: %s", e)
        return {"error": "service_unavailable", "detail": str(e)}


def _remember(text: str, *, note_type: str = "helpful-note", title: str = "",
              tags: list[str] | None = None, about: str | None = None) -> dict:
    """Plain-function core for carta_remember (kept undecorated for testability)."""
    try:
        cfg = _load_cfg()
        repo_root = _repo_root_from_cfg()
    except (ConfigError, FileNotFoundError) as e:
        return {"error": "service_unavailable", "detail": str(e)}
    refused = _trust_error(cfg)
    if refused:
        return refused
    try:
        from carta.memory.capture import capture_note
        result = capture_note(cfg, repo_root, text, note_type=note_type,
                              title=title, tags=tags, about=about)
        return {"status": "ok", **result}
    except ValueError as e:
        return {"error": "invalid_request", "detail": str(e)}
    except Exception as e:
        _logger.warning("carta_remember error: %s", e)
        return {"error": "service_unavailable", "detail": str(e)}


@mcp_server.tool()
def carta_remember(
    text: str,
    note_type: str = "helpful-note",
    title: str = "",
    tags: list[str] | None = None,
    about: str | None = None,
) -> dict:
    """Save a curated project note as a repo markdown file and embed it for search.

    Use when you learn something durable about THIS project worth remembering across
    sessions: note_type="quirk" for surprising system/hardware behavior,
    "bug-note" for bug-investigation findings, "helpful-note" for other durable
    knowledge. The note lands in docs/quirks/ or docs/notes/ (git-shareable) and is
    immediately retrievable via carta_search and proactive recall.

    Pass about=<repo-relative path> to associate the note with a specific file
    (e.g. the spreadsheet a gotcha applies to); it is recorded in frontmatter.

    Returns:
        {"status": "ok", "path", "collection", "chunks"} or {"error", "detail"}.
    """
    return _remember(text, note_type=note_type, title=title, tags=tags, about=about)


def _impact(paths: list[str] | None = None, diff: str | None = None, top_k: int = 10,
            kinds: list[str] | None = None, include_docs: bool = False) -> dict:
    """Plain-function core for carta_impact (kept undecorated for testability)."""
    try:
        cfg = _load_cfg()
        repo_root = _repo_root_from_cfg()
    except (ConfigError, FileNotFoundError) as e:
        return {"error": "service_unavailable", "detail": str(e)}
    try:
        # Imported here: the graph arm is stdlib-only and must not add to the
        # server's import cost, nor depend on Qdrant or Ollama being up.
        from carta.graph import query as graph_query
        return graph_query.run_impact(
            repo_root, cfg, paths=list(paths or []), diff=diff, top=top_k,
            kinds=list(kinds) if kinds else None, include_docs=include_docs, cwd=repo_root)
    except (ValueError, ConfigError) as e:      # ImpactError is a ValueError
        return {"error": "invalid_request", "detail": str(e)}
    except Exception as e:
        _logger.warning("carta_impact error: %s", e)
        return {"error": "service_unavailable", "detail": str(e)}


@mcp_server.tool()
def carta_impact(
    paths: list[str] | None = None,
    diff: str | None = None,
    top_k: int = 10,
    kinds: list[str] | None = None,
    include_docs: bool = False,
) -> dict:
    """Find the docs that describe the given source files, with the lines that name them.

    Use before or after changing source files, to find the docs that mention them
    and may now be out of date. This is a deterministic reverse lookup over the
    paths docs name in backticks, links and code blocks: no embeddings, no model,
    and it works when Qdrant and Ollama are down. Rarely named paths count for more.
    When the project has a symbol index configured, a doc that names a function or
    class defined in the file is found too (match "kind": "symbol").

    Give exactly one of:
        paths: repo-relative paths that changed; a trailing "/" asks about
               everything under a directory.
        diff:  a git range such as "main...HEAD"; "" means
               "<default-branch>...HEAD". Docs changed in the range are left out
               of the query (set include_docs to add them) and results the range
               already edits are marked in_diff.

    Returns:
        {"schema", "query", "store", "matched_docs", "results", "unmatched_paths",
        "skipped_paths"}. "matched_docs" counts the docs that matched before top_k cut them.
        Each result has "rank", "doc", "score", "in_diff" and "matches"; each match
        gives the queried "path", the "target" the doc names, how it matched
        (exact | dir | glob | under), "df" (how many docs name that target) and
        "evidence" [{"line", "text"}], the doc lines to re-read. "unmatched_paths"
        are the changed paths no doc names. When symbol edges were read there is
        also "symbols" {"provider", "state", "stale", "detail"}: "stale" true means
        the symbol index could not be loaded and the symbol matches come from the
        last good build, so they may be out of date. Or {"error", "detail"}.

        A match's "kind" says what it means. "mention": the doc names the path
        (re-read the evidence lines). "symbol": the doc names an identifier the
        path defines (same). "cochange" (match "cochange"): the doc and the path
        changed in the same commits, and the evidence text is the count
        ("changed together in 9 of 14 commits"); that is git history, a
        correlation, and the doc may not name the path at all. Pass
        kinds=["mention"], ["symbol"] or ["cochange"] to read one of them alone.
    """
    return _impact(paths=paths, diff=diff, top_k=top_k, kinds=kinds, include_docs=include_docs)


def _recall(query: str, since: str = "", worktree: str = "", branch: str = "",
            limit: int = 5) -> dict:
    """Plain-function core for carta_recall (kept undecorated for testability)."""
    try:
        cfg_path = find_config()
        cfg = load_config(cfg_path)
    except (ConfigError, FileNotFoundError) as e:
        return {"error": "service_unavailable", "detail": str(e)}
    if not (cfg.get("modules") or {}).get("session_memory", True):
        return {"error": "disabled", "detail": "modules.session_memory is false"}
    refused = _trust_error(cfg)
    if refused:
        return refused
    try:
        from carta.sessions.recall import RecallUnavailable, parse_since, recall
        since_ts = parse_since(since or None)
        if worktree == ".":
            from carta.sessions.cli import current_worktree
            worktree = current_worktree(cfg_path) or ""
        results = recall(query, cfg, since_ts=since_ts, worktree=worktree or None,
                         branch=branch or None, limit=max(1, min(int(limit), 20)))
        for r in results:
            r.pop("file_path", None)   # the eval's match key, noise to an agent
        return {"results": results}
    except ValueError as e:
        return {"error": "invalid_request", "detail": str(e)}
    except RecallUnavailable as e:
        return {"error": "not_indexed", "detail": str(e)}
    except Exception as e:
        _logger.warning("carta_recall error: %s", e)
        return {"error": "service_unavailable", "detail": str(e)}


@mcp_server.tool()
def carta_recall(
    query: str,
    since: str = "",
    worktree: str = "",
    branch: str = "",
    limit: int = 5,
) -> dict:
    """Search past Claude Code sessions of this project: "what did we do about X?".

    Use when the user refers to earlier work ("we fixed this last week", "the
    session where we changed the exporter") or before redoing something that may
    already have been tried. Searches the session records `carta sessions index`
    builds from transcripts: the user's prompts, files edited, commits, issue/PR
    numbers and the final message. For project documentation use carta_search.

    Args:
        query: what is remembered about the session, in plain words. A time phrase in it
            ("in early March", "two weeks ago", "the week before Christmas") ranks the
            sessions active then first, without dropping the others.
        since: only sessions started within a span ("14d", "36h", "2w") or since a
            date ("YYYY-MM-DD"); "" = all time.
        worktree: only sessions run in this worktree ("." = the current one).
        branch: only sessions on this git branch.
        limit: sessions to return (1-20).

    Returns:
        {"results": [{"rank", "score", "session_id", "date", "started_at", "ended_at",
        "repo", "worktree", "branch", "title", "first_prompt", "summary", "issues",
        "prs", "commits", "transcript_path", "transcript_exists", "source",
        "verified", "date_match", "source_citation", "passages": [{"chunk_index", "text",
        "turn_start", "turn_end"}], "citation": {"transcript_path", "session_id",
        "turn_start", "turn_end", "transcript_exists", "resolves_to"},
        "summary_status", "outcomes"}]}, best first. Cite a session by its citation;
        "resolves_to": "record" means the transcript was pruned and the text is the
        copy kept in the index. A "summary_status" of "unverified" means the
        summary's quote was not found in the transcript: do not repeat it as fact.
        "date_match" is the time phrase from the query a session satisfies, or "".
        verified=false marks derived text with no transcript behind it (a claude-mem
        import, source="claude-mem"): treat it as a lead, not a quote, and cite it by
        "source_citation" (the store row, session ids, time span), not "citation".
        Or {"error", "detail"}; error
        "not_indexed" means no session has been indexed yet.
    """
    return _recall(query, since=since, worktree=worktree, branch=branch, limit=limit)


def main() -> None:
    """Entry point for carta-mcp command."""
    mcp_server.run()


if __name__ == "__main__":
    main()
