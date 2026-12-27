"""``run_focus``: deep retrieval scoped to one file.

An outline (the file's headings by page) when no query is given, otherwise
page-anchored passages from that file with no dedup, no visual cap and no graph
expansion; visual and doubted diagram-OCR hits carry a rendered page image.
"""

import re
from pathlib import Path

from qdrant_client import models as qmodels
from qdrant_client.models import Filter

from carta.config import collection_name, find_config
from carta.embed.containment import SourceGuard, read_page_png
from carta.embed.embed import collection_is_hybrid, DENSE_VECTOR_NAME
from carta.embed.sparse import bm25_model_for
from carta.qdrant import make_client
from carta.search.hybrid import (
    _embed_query_or_raise, _hybrid_query_collection, _text_hit, _visual_collection_ready,
)
from carta.search.search import _rrf_merge_collections


_FOCUS_DEFAULT_LIMIT = 15  # passages returned by a deep focus query
_FOCUS_OUTLINE_SCROLL_LIMIT = 10_000  # raise the limit if any single file exceeds this chunk count


def _normalize_source(source: str) -> str:
    """Strip a trailing ' (page N)' suffix (the visual-hit source form) to the bare file_path."""
    return re.sub(r"\s*\(page\s+\S+\)\s*$", "", source).strip()


def _file_filter(source: str) -> Filter:
    """Qdrant filter matching points whose file_path payload equals `source`."""
    return Filter(must=[qmodels.FieldCondition(
        key="file_path", match=qmodels.MatchValue(value=source))])


def _ensure_file_path_index(client, coll_name: str) -> None:
    """Idempotently create a keyword payload index on file_path to speed the focus filter.

    Fail-open: an existing index, a missing collection, or an older server all just mean
    the filter runs unindexed (correct, slower) — never an error to the caller.
    """
    try:
        client.create_payload_index(
            collection_name=coll_name,
            field_name="file_path",
            field_schema=qmodels.PayloadSchemaType.KEYWORD,
        )
    except Exception:
        pass


_FOCUS_RENDER_DPI = 150  # page-image resolution for focus visual hits


def render_page_png(abs_file_path: Path, page: int, repo_root: Path,
                    embed_cfg: dict | None = None) -> bytes | None:
    """Return PNG bytes for a 1-indexed PDF page, or None if it can't be produced.

    Fast path: a ColPali cache PNG under the configured colpali_sidecar_path
    (default .carta/visual_cache/), at <cache_dir>/<stem>/page_NNNN.png.
    Fallback: render on demand with PyMuPDF. Non-PDF, out-of-range page, or any
    failure returns None so the caller degrades to anchors-only for that hit.
    """
    try:
        if abs_file_path.suffix.lower() != ".pdf":
            return None
        cached = read_page_png(repo_root, embed_cfg,
                               cached=Path(abs_file_path.stem) / f"page_{page:04d}.png")
        if cached is not None:
            return cached
        import fitz  # PyMuPDF, imported lazily
        with fitz.open(str(abs_file_path)) as doc:
            if page < 1 or page > len(doc):
                return None
            pix = doc[page - 1].get_pixmap(dpi=_FOCUS_RENDER_DPI)
            return pix.tobytes("png")
    except Exception:
        return None


def _attach_page_images(hits: list[dict], abs_source_path: Path, repo_root: Path,
                        embed_cfg: dict | None = None) -> list[dict]:
    """Attach a base64 page PNG to hits worth verifying against the page: ColPali visual
    hits and doubted ocr_visual (diagram-OCR) text hits. Mutates + returns hits."""
    import base64
    for hit in hits:
        wants_image = hit.get("type") == "visual" or hit.get("text_source") == "ocr_visual"
        if wants_image and hit.get("page"):
            png = render_page_png(abs_source_path, hit["page"], repo_root, embed_cfg)
            if png is not None:
                hit["image_b64"] = base64.b64encode(png).decode("ascii")
    return hits


def _focus_outline(client, collections: list[str], ff: Filter, source: str) -> list[dict]:
    """Return the file's distinct (section_heading, page) rows in page order — a synthetic TOC.

    Scrolls text-collection payloads only (no embedding); pages with no number sort last.
    """
    seen: set = set()
    rows: list[tuple] = []
    for coll in collections:
        if coll.endswith("_visual"):
            continue
        try:
            points, _ = client.scroll(
                collection_name=coll, scroll_filter=ff,
                with_payload=True, limit=_FOCUS_OUTLINE_SCROLL_LIMIT,
            )
        except Exception as e:
            err_str = str(e).lower()
            if "404" in err_str or "not found" in err_str or "doesn't exist" in err_str:
                continue
            if any(kw in err_str for kw in ("connection refused", "connection error",
                                            "network", "timeout", "unreachable")):
                raise RuntimeError(
                    f"Cannot reach Qdrant — is it running? "
                    f"Start it with: carta doctor --fix\n(Detail: {e})") from e
            continue
        for p in points:
            payload = p.payload or {}
            page = payload.get("page")
            heading = payload.get("section_heading", "")
            key = (page, heading)
            if key in seen:
                continue
            seen.add(key)
            sort_page = page if isinstance(page, int) else 1_000_000
            rows.append((sort_page, page, heading))
    rows.sort(key=lambda r: r[0])
    return [{"score": 0.0, "source": source, "page": page,
             "section_heading": heading, "excerpt": "", "type": "outline",
             "doc_type": ""} for _sort, page, heading in rows]


def _focus_deep(client, collections: list[str], ff: Filter, query: str,
                cfg: dict, repo_root: Path, source: str, limit: int) -> list[dict]:
    """File-scoped deep retrieval: filtered per-collection queries, RRF fused, NO dedup,
    NO visual cap, NO graph expansion; visual hits get a rendered page image.

    Raises RuntimeError if the text query cannot be embedded (Ollama down/misconfigured)
    so the failure is visible rather than silently degrading to an empty result set (#79).
    """
    per_collection: list[list[dict]] = []
    text_query_vec = _embed_query_or_raise(query, cfg, collections)
    for coll_name in collections:
        coll_results: list[dict] = []
        try:
            if coll_name.endswith("_visual"):
                embed_cfg = cfg.get("embed", {})
                if embed_cfg.get("colpali_enabled", None) is False:
                    continue
                from carta.embed.colpali import is_colpali_available, ColPaliEmbedder
                if not is_colpali_available():
                    continue
                if not _visual_collection_ready(client, coll_name):
                    continue
                try:
                    embedder = ColPaliEmbedder(
                        model_name=embed_cfg.get("colpali_model", "vidore/colqwen2-v1.0-hf"),
                        device=embed_cfg.get("colpali_device", "cpu"), batch_size=1)
                    qv = embedder.embed_query(query)
                    qv = qv.tolist() if hasattr(qv, "tolist") else list(qv)
                    response = client.query_points(
                        collection_name=coll_name, query=qv, using="colpali",
                        limit=limit, with_payload=True, query_filter=ff)
                    for r in response.points:
                        payload = r.payload or {}
                        coll_results.append({
                            "score": r.score,
                            "source": f"{payload.get('file_path', payload.get('slug', ''))} (page {payload.get('page_num', '?')})",
                            "excerpt": f"[Visual result] Page {payload.get('page_num', '?')} - {payload.get('file_path', '')}",
                            "type": "visual", "doc_type": payload.get("doc_type", ""),
                            "page": payload.get("page_num"), "section_heading": "",
                            "text_source": "visual"})
                except Exception:
                    pass  # visual lane is auxiliary — skip on any ColPali/query error, keep text results
            else:
                query_vec = text_query_vec  # embedded once up-front (#79)
                hybrid_cfg = cfg.get("search", {}).get("hybrid", {})
                is_hybrid = collection_is_hybrid(client, coll_name)
                if hybrid_cfg.get("enabled", False) and is_hybrid:
                    fused = _hybrid_query_collection(
                        client, coll_name, query, query_vec, limit,
                        prefetch_limit=hybrid_cfg.get("prefetch_limit", 40),
                        bm25_model=bm25_model_for(cfg),
                        query_filter=ff,
                        rrf_k=hybrid_cfg.get("rrf_k", 2))
                    for entry in fused:
                        payload = entry["point"].payload or {}
                        coll_results.append(_text_hit(payload, entry["score"], entry["ranks"],
                                                     entry["dense_score"]))
                else:
                    if is_hybrid:
                        response = client.query_points(
                            collection_name=coll_name, query=query_vec, using=DENSE_VECTOR_NAME,
                            limit=limit, with_payload=True, query_filter=ff)
                    else:
                        response = client.query_points(
                            collection_name=coll_name, query=query_vec,
                            limit=limit, with_payload=True, query_filter=ff)
                    for r in response.points:
                        payload = r.payload or {}
                        coll_results.append(_text_hit(payload, r.score, None))
            per_collection.append(coll_results)
        except Exception as e:
            err_str = str(e).lower()
            if "404" in err_str or "not found" in err_str or "doesn't exist" in err_str:
                continue
            if any(kw in err_str for kw in ("connection refused", "connection error",
                                            "network", "timeout", "unreachable")):
                raise RuntimeError(
                    f"Cannot reach Qdrant — is it running? "
                    f"Start it with: carta doctor --fix\n(Detail: {e})") from e
            continue

    # RRF fuse across lanes; visual_max_ratio=1.0 disables the cap (we WANT the file's pages).
    fused = _rrf_merge_collections(per_collection, limit, visual_max_ratio=1.0)
    # embed_cfg threaded so render_page_png honors a custom colpali_sidecar_path.
    # The page is rendered from the file itself, so the source must be one of this repo's.
    path = SourceGuard(repo_root, cfg).source(source)
    if path is not None:
        fused = _attach_page_images(fused, path, repo_root, cfg.get("embed", {}))
    return fused[:limit]


def run_focus(source: str, cfg: dict, *, query: str = "",
              limit: int = _FOCUS_DEFAULT_LIMIT) -> list[dict]:
    """Deep, file-scoped retrieval over a single source file.

    Modes:
      - query == "" : outline — the file's distinct (section_heading, page) rows in page order.
      - query set   : deep — up to `limit` page-anchored passages from the file (dedup off,
                      no graph expansion, visual cap off); visual hits carry image_b64.

    Returns list of dicts: {score, source, page, section_heading, excerpt, type, doc_type, image_b64?}.
    Fail-open: an unknown/never-embedded file yields []. Raises RuntimeError only on Qdrant transport failure.
    """
    from carta.search.scoped import get_search_collections

    source = _normalize_source(source)
    repo_root = Path(find_config()).parent.parent
    try:
        client = make_client(url=cfg["qdrant_url"], timeout=10)
    except Exception as e:
        raise RuntimeError(f"Cannot connect to Qdrant: {e}") from e

    try:
        collections = get_search_collections(cfg, "repo")
    except ValueError:
        collections = [collection_name(cfg, "doc")]
        if cfg.get("embed", {}).get("colpali_enabled", None) is not False:
            collections.append(f"{cfg['project_name']}_visual")

    ff = _file_filter(source)
    for coll in collections:
        _ensure_file_path_index(client, coll)

    if not query:
        return _focus_outline(client, collections, ff, source)
    return _focus_deep(client, collections, ff, query, cfg, repo_root, source, limit)
