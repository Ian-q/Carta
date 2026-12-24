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
from qdrant_client import QdrantClient
from typing import Literal, Optional, Union

from carta.config import find_config, load_config, ConfigError, query_ollama_url
from carta.embed.embed import get_embedding
from carta.embed.pipeline import run_search, run_focus, run_embed_file, discover_stale_files, run_embed, FILE_TIMEOUT_S, _text_source, _rrf_merge_collections
from carta.embed.lock import embed_lock, EmbedLockHeld
from carta.scanner.scanner import check_embed_induction_needed, check_embed_drift
from carta.search.scoped import get_search_collections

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


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def _load_cfg() -> dict:
    """Load carta config from nearest .carta/config.yaml ancestor.

    Raises ConfigError or FileNotFoundError if not found.
    """
    return load_config(find_config())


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

    Searches both text collections (standard embedding) and visual collections
    (ColPali late-interaction retrieval when enabled). Visual results include
    image data that can be displayed by vision-capable clients.

    Args:
        query: Natural language search query.
        top_k: Maximum number of results to return (default 5).
        scope: Search scope - "repo" (current project only), "shared" (project + 
               permitted cross-project), or "global" (global collections only).
        hypothetical: Optional but recommended for any non-trivial question. Write 2-5
               sentences phrased the way THIS project's own docs/datasheets/plans would
               state the answer — your best guess, with plausible specifics. It does NOT
               need to be correct: it is blended into the semantic match so documents
               worded differently from the question are found (measured: MRR +0.24,
               recall@5 0.54 -> 0.77 on a hard eval set). This tool's text search is
               semantic only, so the blend moves the whole text ranking; the visual
               (page-image) lane still searches with `query`.

    Returns:
        List of result dicts: {score, source, page, section_heading, excerpt}.
        Visual results also include {type: "visual", image_b64}.
        On failure, returns {"error": "<type>", "detail": "<message>"}.
    """
    try:
        cfg = _load_cfg()
        repo_root = _repo_root_from_cfg()
    except (ConfigError, FileNotFoundError) as e:
        return {"error": "service_unavailable", "detail": str(e)}
    
    try:
        # Get collections to search based on scope
        collections = get_search_collections(cfg, scope)

        # Search across all collections, keeping each collection's hits as its own
        # ranked list: the merge below fuses by RANK, and rank is only meaningful
        # within a collection. Flattening first would destroy it.
        text_lanes: list[list[dict]] = []
        visual_lanes: list[list[dict]] = []
        # Every lane is fetched exactly `top_k` deep, and no deeper. The fused order
        # is rank-major and `_apply_visual_cap` admits non-visual hits unconditionally
        # until the pool is full, so `top_k` per lane already supplies every hit that
        # can possibly be admitted — a deeper fetch is provably output-identical here.
        # It would only start to matter if this path later grew `_dedupe_by_source`,
        # which collapses hits and so needs candidates in reserve. Depth is not free:
        # each text hit carries its chunk text, and each visual hit costs a page
        # render plus a base64 encode, paid whether or not the merge keeps it.
        for coll_name in collections:
            try:
                # Check if this is a visual collection
                if coll_name.endswith("_visual"):
                    # Search visual collection using ColPali late-interaction
                    results = _run_search_visual_collection(
                        query, cfg, coll_name, top_k, repo_root
                    )
                    visual_lanes.append(results)
                else:
                    # Search text collection using standard embedding
                    results = _run_search_collection(
                        query, cfg, coll_name, top_k, hypothetical=hypothetical
                    )
                    # Mark results with type for downstream processing
                    for r in results:
                        r["type"] = "text"
                    text_lanes.append(results)
            except QueryEmbeddingError:
                # The query itself could not be embedded (Ollama outage). This is not a
                # per-collection miss — it's identical for every text collection — so
                # surface it instead of swallowing it into empty results, which would be
                # reported to the agent as "no results / nothing embedded" (#79).
                raise
            except CollectionMissing:
                # This collection does not exist yet — other collections may still answer.
                continue

        # Fuse by rank, never by raw score. Text hits carry dense cosine (~0.4-0.8)
        # and visual hits carry ColPali MaxSim (a sum over query tokens, ~10-40);
        # one comparator over both puts every page image above every text chunk
        # (#120). RRF discards magnitude, so a rank-0 text hit and a rank-0 visual
        # hit compete fairly. Text lanes go first: ties break toward earlier lanes.
        visual_max_ratio = cfg.get("search", {}).get("fusion", {}).get(
            "visual_max_ratio", 1.0
        )
        results = _rrf_merge_collections(
            text_lanes + visual_lanes,
            top_k,
            visual_max_ratio=visual_max_ratio,
            visual_floor=_MCP_VISUAL_FLOOR,
        )

    except QueryEmbeddingError as e:
        return {"error": "embedding_unavailable", "detail": str(e)}
    except ValueError as e:
        # Invalid scope parameter
        return {"error": "invalid_request", "detail": str(e)}
    except Exception as e:
        _logger.warning("carta_search unexpected error: %s", e)
        return {"error": "service_unavailable", "detail": str(e)}
    
    # Format results for return (page/section anchors + visual image passthrough)
    return [_format_search_result(r) for r in results]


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


class QueryEmbeddingError(RuntimeError):
    """The search query itself could not be embedded (Ollama down/misconfigured/empty
    vector). Distinct from a per-collection Qdrant miss so carta_search can surface it
    as an error instead of swallowing it into empty results (#79)."""


class CollectionMissing(Exception):
    """The collection does not exist. Safe to skip — other collections may still answer."""


class QdrantQueryError(Exception):
    """The query itself failed. NOT safe to skip — it is identical for every collection."""


def _run_search_collection(query: str, cfg: dict, collection_name: str, top_n: int,
                           hypothetical: str | None = None) -> list[dict]:
    """Search a single collection for chunks semantically similar to query.

    Args:
        query: Natural language search query.
        cfg: Carta config dict.
        collection_name: Name of the Qdrant collection to search.
        top_n: Maximum number of results.

    Returns:
        List of dicts: {"score": float, "source": str, "excerpt": str,
        "page": int|None, "section_heading": str}

    Raises:
        QueryEmbeddingError: the query could not be embedded (embedding-backend outage).
        CollectionMissing: the collection does not exist — safe for the caller to skip.
        QdrantQueryError: the Qdrant query itself failed — NOT safe to skip, since it is
            identical for every collection.
    """
    from qdrant_client.http.exceptions import UnexpectedResponse

    from carta.embed.embed import DENSE_VECTOR_NAME, collection_is_hybrid
    from carta.search import hyde

    ollama_url = query_ollama_url(cfg)
    model = cfg["embed"]["ollama_model"]

    # Embed first: a failure here is a backend outage, not a collection miss. Raise a
    # typed error so carta_search reports it rather than skipping the collection (#79).
    try:
        query_vec = get_embedding(query, ollama_url=ollama_url, model=model, prefix="search_query: ")
    except Exception as e:
        raise QueryEmbeddingError(
            f"Could not embed the query — is Ollama running at {ollama_url} and the "
            f"'{model}' model pulled? Run: carta doctor\n(Detail: {e})"
        ) from e
    if hyde.usable(hypothetical):
        # HyDE: blend the caller's hypothetical answer into the dense query vector.
        try:
            hyp_vec = hyde.embed_hypothetical(hypothetical, ollama_url, model)
        except Exception as e:
            raise QueryEmbeddingError(
                f"Could not embed the hypothetical — is Ollama running at {ollama_url} and the "
                f"'{model}' model pulled? Run: carta doctor\n(Detail: {e})"
            ) from e
        query_vec = hyde.blend(query_vec, hyp_vec)

    client = QdrantClient(url=cfg["qdrant_url"], timeout=10)
    try:

        query_kwargs = {
            "collection_name": collection_name,
            "query": query_vec,
            "limit": top_n,
            "with_payload": True,
        }
        # Named-vector (hybrid-schema) collections REQUIRE `using=`; Qdrant 400s without
        # it. Legacy unnamed-dense collections reject `using=`, so it must be omitted.
        if collection_is_hybrid(client, collection_name):
            query_kwargs["using"] = DENSE_VECTOR_NAME

        try:
            response = client.query_points(**query_kwargs)
        except UnexpectedResponse as e:
            # Qdrant's real 404 signal is the status code, not the error text — the
            # response body (embedded verbatim in str(e)) can coincidentally contain
            # "not found" on an unrelated failure (a 500, a proxy error page, ...), which
            # would silently misclassify a real query failure as a benign missing
            # collection. Same pattern as collection_is_hybrid() in carta/embed/embed.py.
            if e.status_code == 404:
                raise CollectionMissing(collection_name) from e
            raise QdrantQueryError(
                f"Qdrant search failed for {collection_name}: {e}"
            ) from e
        except Exception as e:
            # Some transports raise a plain exception (no status_code) for a 404-ish
            # failure. Fall back to a text match only here, never for UnexpectedResponse.
            err = str(e).lower()
            if "404" in err or "not found" in err or "doesn't exist" in err:
                raise CollectionMissing(collection_name) from e
            raise QdrantQueryError(
                f"Qdrant search failed for {collection_name}: {e}"
            ) from e

        hits = []
        for r in response.points:
            payload = r.payload or {}
            hits.append({
                "score": r.score,
                "source": payload.get("file_path", payload.get("slug", "")),
                "excerpt": payload.get("text", ""),
                "page": payload.get("page") or payload.get("page_num"),
                "section_heading": payload.get("section_heading", ""),
                "text_source": _text_source(payload),
            })
        return hits
    finally:
        client.close()


def _run_search_visual_collection(
    query: str,
    cfg: dict,
    collection_name: str,
    top_n: int,
    repo_root: Path,
) -> list[dict]:
    """Search a visual collection using ColPali late-interaction retrieval.

    Args:
        query: Natural language search query.
        cfg: Carta config dict.
        collection_name: Name of the visual Qdrant collection (e.g., "project_visual").
        top_n: Maximum number of results.
        repo_root: Repository root path for resolving image paths.

    Returns:
        List of dicts with score, source, and image data for visual results.
    """
    from qdrant_client import QdrantClient
    from qdrant_client.models import Filter
    from carta.embed.colpali import is_colpali_available, ColPaliEmbedder, ColPaliError

    if not is_colpali_available():
        _logger.warning("ColPali not available, skipping visual collection search")
        return []

    embed_cfg = cfg.get("embed", {})
    model_name = embed_cfg.get("colpali_model", "vidore/colqwen2-v1.0")
    device = embed_cfg.get("colpali_device", "cpu")

    try:
        # Initialize ColPali embedder for query encoding
        embedder = ColPaliEmbedder(
            model_name=model_name,
            device=device,
            batch_size=1,
        )

        # Encode the query text as multi-vector patches
        query_vectors = embedder.embed_query(query)
        
        # Convert to list format for Qdrant multi-vector query
        if hasattr(query_vectors, "tolist"):
            query_vector_list = query_vectors.tolist()
        else:
            query_vector_list = list(query_vectors)

        # Search the visual collection using late-interaction MaxSim
        client = QdrantClient(url=cfg["qdrant_url"], timeout=10)
        try:
        
            try:
                response = client.query_points(
                    collection_name=collection_name,
                    query=query_vector_list,  # Multi-vector query for MaxSim
                    using="colpali",  # Specify the multi-vector field
                    limit=top_n,
                    with_payload=True,
                )
            except Exception as e:
                _logger.warning("Qdrant visual search failed for %s: %s", collection_name, e)
                return []

            # Format results with image data
            hits = []
            for r in response.points:
                payload = r.payload or {}
                png_path_str = payload.get("png_path", "")
            
                # Load the image if path is available
                image_b64 = ""
                if png_path_str:
                    png_path = repo_root / png_path_str
                    if png_path.exists():
                        image_b64 = _load_image_as_base64(png_path)
            
                hits.append({
                    "score": r.score,
                    "source": f"{payload.get('file_path', payload.get('slug', ''))} (page {payload.get('page_num', '?')})",
                    "excerpt": f"Visual match from page {payload.get('page_num', '?')}",
                    "type": "visual",
                    "image_b64": image_b64,
                    "page": payload.get("page_num"),
                    "section_heading": "",
                    "png_path": png_path_str,
                    "text_source": "visual",
                })
        
            return hits
        finally:
            client.close()

    except ColPaliError as e:
        _logger.warning("ColPali query encoding failed: %s", e)
        return []
    except Exception as e:
        _logger.warning("Visual search failed for %s: %s", collection_name, e)
        return []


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
            for key in ("failed", "partial", "errors", "timed_out"):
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
        query: what is remembered about the session, in plain words.
        since: only sessions started within a span ("14d", "36h", "2w") or since a
            date ("YYYY-MM-DD"); "" = all time.
        worktree: only sessions run in this worktree ("." = the current one).
        branch: only sessions on this git branch.
        limit: sessions to return (1-20).

    Returns:
        {"results": [{"rank", "score", "session_id", "date", "started_at", "ended_at",
        "repo", "worktree", "branch", "title", "first_prompt", "summary", "issues",
        "prs", "commits", "transcript_path", "transcript_exists", "source",
        "verified", "source_citation", "passages": [{"chunk_index", "text",
        "turn_start", "turn_end"}], "citation": {"transcript_path", "session_id",
        "turn_start", "turn_end", "transcript_exists", "resolves_to"},
        "summary_status", "outcomes"}]}, best first. Cite a session by its citation;
        "resolves_to": "record" means the transcript was pruned and the text is the
        copy kept in the index. A "summary_status" of "unverified" means the
        summary's quote was not found in the transcript: do not repeat it as fact.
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
