"""``run_search``: hybrid retrieval across the text and visual collections.

Per-collection queries, cross-collection RRF, the visual-lane cap, graph
expansion, de-duplication by source, optional reranking and stage tracing.

The proactive-recall hook imports ``run_search`` on every prompt, so nothing
heavy may be imported at module scope here: ColPali (torch + transformers) is
imported inside the functions that need it. Guarded by
carta/embed/tests/test_import_cost.py.
"""

import time
from pathlib import Path

from carta.config import collection_name, find_config, query_ollama_url, rerank_ollama_url
from carta.embed.embed import collection_is_hybrid, DENSE_VECTOR_NAME
from carta.embed.sparse import bm25_model_for
from carta.hook import down_cache
from carta.qdrant import make_client
from carta.search.hybrid import (
    QueryEmbeddingError, _embed_query_or_raise, _hybrid_query_collection, _text_hit,
    _visual_collection_ready,
)


# Minimum candidate pool fetched before de-duplication, so the top_n SHOWN results
# can be top_n DISTINCT docs even when several high-ranked chunks share a doc.
_RESULT_POOL_FLOOR = 30


def _apply_visual_cap(
    ordered: list[dict],
    limit: int,
    visual_max_ratio: float = 1.0,
    visual_floor: int = 0,
    diverted: list | None = None,
) -> list[dict]:
    """Admit up to ``limit`` hits from an already-ordered list, capping the visual share.

    Caps ``type == "visual"`` hits at ``round(visual_max_ratio * limit)``; overflow
    visual is diverted and the freed slots are backfilled with deeper non-visual hits,
    input order preserved among everything admitted. ``visual_max_ratio >= 1.0`` disables
    the cap. Returns a list of length <= limit.

    ``visual_floor`` raises the cap when the ratio rounds it below that many slots —
    the cap is a *fraction of the requested depth*, so at a small ``limit`` it rounds
    to 0 and suppresses the visual lane outright (``round(0.2 * 2) == 0``). Callers
    whose depth is chosen by someone else — the MCP tool's agent-supplied ``top_k`` —
    pass 1 so a relevant page image survives a shallow request. It never lowers a cap
    and is bounded by ``limit``; the default 0 leaves the CLI's swept behaviour exact.
    """
    visual_cap = round(visual_max_ratio * limit)
    if visual_floor:
        visual_cap = max(visual_cap, min(visual_floor, limit))
    result: list[dict] = []
    overflow: list[dict] = []
    visual_admitted = 0
    for hit in ordered:
        if len(result) >= limit:
            break
        if hit.get("type") == "visual":
            if visual_admitted < visual_cap:
                result.append(hit)
                visual_admitted += 1
            else:
                overflow.append(hit)
        else:
            result.append(hit)
    # Text too shallow to fill the pool: restore diverted visual, still in order.
    if len(result) < limit and overflow:
        restored = overflow[: limit - len(result)]
        result.extend(restored)
        overflow = overflow[len(restored):]
    if diverted is not None:
        # Only the hits the VISUAL QUOTA actually rejected. Hits the loop never
        # reached — because the pool was already full — are truncation casualties,
        # not quota casualties, and must not be reported as the latter: this
        # function is a hard truncator as well as a filter, and conflating the two
        # tells an operator to tune `visual_max_ratio` for a plain rank loss.
        diverted.extend(overflow)
    return result


def _pool_size_covering_sources(hits: list[dict], min_size: int, n_sources: int) -> int:
    """Smallest prefix length >= ``min_size`` of ``hits`` holding ``n_sources`` distinct
    sources, capped at ``len(hits)``. Hits without a ``source`` count as distinct, as in
    ``_dedupe_by_source``."""
    seen: set = set()
    distinct = 0
    for i, hit in enumerate(hits):
        if i >= min_size and distinct >= n_sources:
            return i
        src = hit.get("source")
        if src is None or src not in seen:
            distinct += 1
            if src is not None:
                seen.add(src)
    return len(hits)


def _dedupe_by_source(results: list[dict], passages_per_result: int = 1) -> list[dict]:
    """Keep the first (best-ranked) occurrence of each distinct ``source``, drop the rest.

    Order preserved. Hits without a ``source`` are passed through (treated as distinct),
    so a missing key never collapses unrelated results.

    ``passages_per_result`` > 1 keeps up to that many chunks of one file in all: the
    best stays the result's ``excerpt`` and the next best text chunks, in rank order,
    ride along on it as ``passages`` ({excerpt, page, section_heading}). The file still
    takes one slot, so the set and order of results is identical to the default; only
    the text shown for each grows. This is #153: the chunk that answers a question is
    often not the one that ranked best in its file. Visual hits and empty chunks never
    become passages.
    """
    extra = max(0, int(passages_per_result or 1) - 1)
    kept: dict = {}
    out: list[dict] = []
    for hit in results:
        src = hit.get("source")
        if src is None:
            out.append(hit)
            continue
        first = kept.get(src)
        if first is None:
            kept[src] = hit
            out.append(hit)
            continue
        if (extra and first.get("type", "text") == "text"
                and hit.get("type", "text") == "text" and hit.get("excerpt")):
            passages = first.setdefault("passages", [])
            if len(passages) < extra:
                passages.append({"excerpt": hit["excerpt"], "page": hit.get("page"),
                                 "section_heading": hit.get("section_heading", "")})
    return out


def _rrf_merge_collections(
    per_collection: list[list[dict]],
    top_n: int,
    k: int = 60,
    visual_max_ratio: float = 1.0,
    visual_floor: int = 0,
) -> list[dict]:
    """Fuse ranked hit lists from multiple collections with Reciprocal Rank Fusion.

    Each collection's native scores live on incomparable scales — text uses cosine
    or RRF (~0-1) while the visual collection uses ColPali MaxSim (a sum over query
    tokens, ~10-40).  Merging by raw score lets visual hits crowd out every text
    hit.  RRF discards score magnitude and fuses by rank instead, so a rank-0 text
    hit and a rank-0 visual hit compete fairly regardless of scale.

    RRF alone, however, interleaves text and visual ~1:1 by rank, so once a `_visual`
    collection has hits ~half of every fused pool is visual — even for pure-text
    questions — halving effective text depth.  `visual_max_ratio` caps the visual
    lane's share of the returned pool: visual hits beyond the cap are dropped and the
    freed slots are backfilled with deeper text (or, if text is exhausted, restored
    from the diverted visual).  RRF order is preserved among everything admitted.

    Args:
        per_collection: one list per collection, each already ordered best-first.
        top_n: number of fused results to return.
        k: RRF damping constant (Qdrant's fusion default is 60).
        visual_max_ratio: ceiling on the visual lane's share of the pool, as a
            fraction of `top_n` (cap = round(visual_max_ratio * top_n)). 1.0 (default)
            disables the cap; a corpus with no visual hits is unaffected either way.
        visual_floor: minimum visual slots when the ratio rounds the cap below it.
            0 (default) leaves the cap exactly as the ratio computes it. See
            `_apply_visual_cap` for why a caller with agent-chosen depth passes 1.

    Returns:
        Flat list of the original hit dicts (mutated in place), best-first by RRF,
        length <= top_n. Ties (same rank across collections) break toward earlier
        collections, so callers should pass the text collection before the visual
        one. Each hit gains `fused_score` (the RRF value that decided its order)
        and `fused_rank` (its 0-based position in the fused order, assigned before
        the visual cap runs — so a hit dropped by the cap never appears, but a hit
        admitted via cap backfill keeps its pre-cap rank rather than its final
        list position). The pre-existing `score` (intra-collection) is untouched.
    """
    scored = []
    for coll_index, hits in enumerate(per_collection):
        for rank, hit in enumerate(hits):
            rrf = 1.0 / (k + rank + 1)
            scored.append((rrf, coll_index, rank, hit))
    # -rrf: higher fused score first. coll_index/rank: deterministic, text-first ties.
    scored.sort(key=lambda t: (-t[0], t[1], t[2]))

    ordered = []
    for fused_rank, (rrf, _coll_index, _rank, hit) in enumerate(scored):
        # Record the score that actually determined ordering. `score` keeps the
        # intra-collection value; consumers that need ranking magnitude read
        # fused_score. Gate and trace must agree on which number is which.
        hit["fused_score"] = rrf
        hit["fused_rank"] = fused_rank
        ordered.append(hit)
    return _apply_visual_cap(ordered, top_n, visual_max_ratio, visual_floor)


def _apply_graph_expansion(results: list[dict], cfg: dict, repo_root) -> list[dict]:
    """Promote related:-graph neighbours of the top seeds into the candidate pool.

    Undirected 1-hop expansion from the top `seed_count` fused hits; neighbour hits are
    moved to just-after the seeds so a downstream reranker can float them up. Fail-open:
    any error (or graph disabled / no neighbours) returns `results` unchanged.
    """
    graph_cfg = cfg.get("search", {}).get("graph", {})
    if not graph_cfg.get("enabled", False) or not results:
        return results
    try:
        from carta.search.graph import build_related_graph, expand_seeds, promote_graph_neighbors, hit_path
        from pathlib import Path

        seed_count = graph_cfg.get("seed_count", 10)
        graph = build_related_graph(Path(repo_root))
        seeds = [hit_path(h) for h in results[:seed_count]]
        neighbours = expand_seeds(seeds, graph, graph_cfg.get("hops", 1))
        if not neighbours:
            return results
        return promote_graph_neighbors(results, neighbours, seed_count)
    except Exception as exc:
        import sys
        print(f"Warning: graph expansion failed, skipping: {exc}", file=sys.stderr, flush=True)
        return results


def run_search(query: str, cfg: dict, verbose: bool = False, stats: dict | None = None,
               timeout_s: float | None = None, *,
               trace_stages: dict | None = None,
               hypothetical: str | None = None,
               scope: str = "repo",
               visual_floor: int = 0,
               hyde_sparse: bool | None = None) -> list[dict]:
    """Search both text and visual collections for results matching query.

    Args:
        query: natural-language search query.
        cfg: carta config dict.
        verbose: unused, kept for interface consistency.
        stats: optional dict; when provided, run_search records "rerank_requested" and
            "rerank_applied" (rerank_score observed on hits before stripping).
        timeout_s: optional WALL-CLOCK budget for the whole search (issue #106).
        trace_stages: optional dict; when provided, run_search records a shallow
            snapshot of the candidate pool at each narrowing it actually performs
            ("retrieved", "fused", "post_dedupe", "rerank_pool", "post_rerank",
            "final", plus "collections_queried" and "cap_diverted" — the latter
            being the hits the visual QUOTA rejected, which is not a stage because
            `_apply_visual_cap` truncates as well as filters). Every narrowing is
            destructive — the intermediate lists are locals that die with the call
            — so without this a caller cannot tell a document that was never
            retrieved from one that was retrieved and then out-ranked (#122).
            Stages that did not run are OMITTED rather than recorded empty, since
            the tracer attributes a loss to the next *recorded* stage. Snapshots
            are lists of references, not copies of the hits.
            None — the default and what every caller but the hook passes — leaves
            behaviour exactly as it was: a 60s query embed and a 10s Qdrant client,
            with no deadline checks.
        hypothetical: optional caller-written passage phrased the way the docs would
            state the answer (HyDE; it need not be correct). Blended into the DENSE
            query vector only — BM25 and ColPali keep the raw query, unless
            `search.hyde.sparse` also adds it to the BM25 query. None or blank
            leaves behaviour unchanged. See carta/search/hyde.py.
        scope: which collections to search — "repo" (default) or "shared";
            see carta/search/scoped.py. The MCP tool passes its caller's choice.
        visual_floor: minimum visual slots in the shown results when the
            visual_max_ratio cap would round to fewer (see ``_apply_visual_cap``).
            0, the default, keeps the CLI's swept behaviour; the MCP tool, whose
            depth an agent chooses, passes 1.
        hyde_sparse: overrides `search.hyde.sparse` when not None (#162).

    Returns:
        List of dicts: {"score": float, "source": str, "excerpt": str}
        Ordered by descending similarity score.
    """
    from carta.search.scoped import get_search_collections

    # Wall-clock budget (issue #106). A per-call timeout is NOT a bound: the same
    # 3s applied to one embed and N collections is 3s x (1+N). The proactive-recall
    # hook blocks prompt submission, so it needs a limit it can actually reason
    # about — hence one deadline for the whole call rather than per-request values.
    deadline = (time.monotonic() + timeout_s) if timeout_s else None

    def _remaining() -> float | None:
        """Seconds left in the budget, or None when unbudgeted.

        Floored at 0.1 so an already-spent budget never passes 0 or a negative to
        requests/QdrantClient (where those mean 'no timeout' or raise).
        """
        if deadline is None:
            return None
        return max(0.1, deadline - time.monotonic())

    top_n = cfg.get("search", {}).get("top_n", 5)
    # find_config() returns <repo>/.carta/config.yaml; the repo root is its
    # GRANDPARENT. (.parent alone is the .carta dir, which holds no project docs —
    # that made graph expansion a silent no-op, audit CA-23.)
    repo_root = Path(find_config()).parent.parent

    # Compute effective retrieval depth.
    # When reranking is enabled, fetch candidate_pool docs per collection so
    # the cross-encoder has a wide enough pool to promote lower-ranked relevant
    # documents.  When reranking is off, fetch exactly top_n (unchanged).
    rr_cfg = cfg.get("search", {}).get("rerank", {})
    rerank_enabled = rr_cfg.get("enabled", False)
    candidate_pool = rr_cfg.get("candidate_pool", 30)
    graph_cfg = cfg.get("search", {}).get("graph", {})
    graph_enabled = graph_cfg.get("enabled", False)
    candidate_depth = graph_cfg.get("candidate_depth", 50)
    # Fetch deep enough for the rerank pool AND graph promotion (whichever is wider).
    dedupe_results = cfg.get("search", {}).get("dedupe_results", True)
    fetch_limit = top_n
    if rerank_enabled:
        fetch_limit = max(fetch_limit, candidate_pool)
    if graph_enabled:
        fetch_limit = max(fetch_limit, candidate_depth)
    if dedupe_results:
        # Dedup collapses duplicate chunks/visual pages; fetch a real pool so the
        # top_n SHOWN results are distinct docs, not 2-3 docs' worth of dup chunks.
        fetch_limit = max(fetch_limit, _RESULT_POOL_FLOOR)

    # Get all collections to search
    try:
        collections = get_search_collections(cfg, scope)
    except ValueError:
        # Fall back to default collections
        collections = [collection_name(cfg, "doc")]
        # List visual unless explicitly opted out; run_search gates the actual query
        # on collection readiness, so an absent/empty collection costs nothing.
        if cfg.get("embed", {}).get("colpali_enabled", None) is not False:
            collections.append(f"{cfg['project_name']}_visual")
    
    # Embed the text query ONCE, before the per-collection loop. A failure here is a
    # real embedding-backend outage (Ollama down, wrong/missing model, empty vector),
    # not a per-collection miss — surface it instead of letting the loop's handler
    # mis-classify it and return [] ("nothing embedded", #79).
    text_query_vec = _embed_query_or_raise(query, cfg, collections, timeout=_remaining())
    from carta.search import hyde
    if text_query_vec is not None and hyde.usable(hypothetical):
        # Dense lane. ColPali below keeps the raw `query`; so does BM25 unless
        # search.hyde.sparse is on (sparse_kw below).
        try:
            hyp_vec = hyde.embed_hypothetical(
                hypothetical, query_ollama_url(cfg), cfg["embed"]["ollama_model"],
                timeout=_remaining())
        except Exception as e:
            raise QueryEmbeddingError(
                f"Could not embed the hypothetical — is Ollama running? Run: carta doctor\n"
                f"(Detail: {e})"
            ) from e
        text_query_vec = hyde.blend(text_query_vec, hyp_vec)
    sparse_repeat = hyde.sparse_settings(cfg, hyde_sparse) if hyde.usable(hypothetical) else None
    sparse_kw = {} if sparse_repeat is None else {"sparse_hyde": (hypothetical, sparse_repeat)}

    # Constructed AFTER the embed so a budgeted caller's client reflects the time
    # already spent rather than getting a fresh full budget. Safe to reorder:
    # QdrantClient does not connect on construction, so this try/except never
    # actually fired on a dead backend — the failure surfaces at query time.
    try:
        client = make_client(url=cfg["qdrant_url"], timeout=_remaining() or 10)
    except Exception as e:
        raise RuntimeError(f"Cannot connect to Qdrant: {e}") from e

    # Search each collection independently, then fuse across them by rank (RRF)
    # so incomparable score scales (text cosine/RRF vs visual ColPali MaxSim)
    # can't crowd each other out.
    per_collection: list[list[dict]] = []
    # Collections that actually returned a lane, which is not the same as the
    # collections we set out to query: one may 404 or be skipped as not-ready.
    queried_collections: list[str] = []

    for coll_name in collections:
        if deadline is not None and time.monotonic() >= deadline:
            # Budget spent. Return what we have rather than raising — the hook's
            # noise gate exits silently on an empty result set, so an outage
            # degrades to silence instead of a stderr line on every prompt.
            break
        coll_results: list[dict] = []
        try:
            if coll_name.endswith("_visual"):
                # Visual collection search using ColPali
                from carta.embed.colpali import is_colpali_available, ColPaliEmbedder

                embed_cfg = cfg.get("embed", {})
                # Tri-state colpali_enabled: False = hard opt-out; True/None(auto) = on,
                # but only when ColPali is importable AND the collection has content.
                # The readiness check runs before the (expensive) model load so projects
                # with no visual content pay nothing.
                if embed_cfg.get("colpali_enabled", None) is False:
                    continue
                if not is_colpali_available():
                    continue
                if not _visual_collection_ready(client, coll_name):
                    continue

                model_name = embed_cfg.get("colpali_model", "vidore/colqwen2-v1.0-hf")
                device = embed_cfg.get("colpali_device", "cpu")
                
                try:
                    embedder = ColPaliEmbedder(
                        model_name=model_name,
                        device=device,
                        batch_size=1,
                    )
                    query_vectors = embedder.embed_query(query)
                    query_vector_list = query_vectors.tolist() if hasattr(query_vectors, "tolist") else list(query_vectors)
                    
                    response = client.query_points(
                        collection_name=coll_name,
                        query=query_vector_list,
                        using="colpali",
                        limit=fetch_limit,
                        with_payload=True,
                    )
                    
                    for r in response.points:
                        payload = r.payload or {}
                        coll_results.append({
                            "score": r.score,
                            "source": f"{payload.get('file_path', payload.get('slug', ''))} (page {payload.get('page_num', '?')})",
                            "excerpt": f"[Visual result] Page {payload.get('page_num', '?')} - {payload.get('file_path', '')}",
                            "type": "visual",
                            "doc_type": payload.get("doc_type", ""),
                            "page": payload.get("page_num"),
                            "section_heading": "",
                            "text_source": "visual",
                            # Repo-relative page render; the MCP tool attaches the image.
                            "png_path": payload.get("png_path", ""),
                        })
                        
                except Exception:
                    # Skip visual search on error
                    pass
            else:
                # Text collection search using the query vector embedded once up-front (#79).
                query_vec = text_query_vec

                hybrid_cfg = cfg.get("search", {}).get("hybrid", {})
                is_hybrid = collection_is_hybrid(client, coll_name)

                if hybrid_cfg.get("enabled", False) and is_hybrid:
                    # Hybrid BM25+dense, fused client-side (k=2) so per-lane ranks
                    # are available. Pass fetch_limit as the fusion top_n so the
                    # reranker receives a full candidate_pool rather than just top_n.
                    fused = _hybrid_query_collection(
                        client, coll_name, query, query_vec, fetch_limit,
                        prefetch_limit=hybrid_cfg.get("prefetch_limit", 40),
                        bm25_model=bm25_model_for(cfg),
                        rrf_k=hybrid_cfg.get("rrf_k", 2),
                        **sparse_kw,
                    )
                    for entry in fused:
                        payload = entry["point"].payload or {}
                        coll_results.append(_text_hit(payload, entry["score"], entry["ranks"],
                                                     entry["dense_score"]))
                else:
                    if is_hybrid:
                        # Hybrid collection schema but hybrid search disabled — use named dense vector
                        response = client.query_points(
                            collection_name=coll_name,
                            query=query_vec,
                            using=DENSE_VECTOR_NAME,
                            limit=fetch_limit,
                            with_payload=True,
                        )
                    else:
                        # Legacy unnamed-dense collection
                        response = client.query_points(
                            collection_name=coll_name,
                            query=query_vec,
                            limit=fetch_limit,
                            with_payload=True,
                        )

                    for r in response.points:
                        payload = r.payload or {}
                        coll_results.append(_text_hit(payload, r.score, None))

            per_collection.append(coll_results)
            if not queried_collections:
                down_cache.clear(down_cache.QDRANT, cfg["qdrant_url"])  # it answered
            queried_collections.append(coll_name)
        except Exception as e:
            err_str = str(e).lower()
            # 404 / collection not found — skip silently (collection may not exist yet)
            if "404" in err_str or "not found" in err_str or "doesn't exist" in err_str:
                continue
            # Connection/transport errors — surface as actionable error
            if any(kw in err_str for kw in ("connection refused", "connection error", "network", "timeout", "unreachable")):
                raise RuntimeError(
                    f"Cannot reach Qdrant — is it running? "
                    f"Start it with: carta doctor --fix\n(Detail: {e})"
                ) from e
            # Other unexpected errors — skip collection, don't break entire search
            continue
    
    # Fuse across collections by rank (RRF) — scale-free, so visual MaxSim scores
    # can't swamp text cosine/RRF scores. fetch_limit keeps the rerank pool wide.
    # visual_max_ratio caps the visual lane's share so text questions keep their depth.
    fusion_cfg = cfg.get("search", {}).get("fusion", {})
    visual_max_ratio = fusion_cfg.get("visual_max_ratio", 1.0)
    # When deduping, defer the visual cap to the final stage (applied against top_n
    # after dedup) so the deepened pool can't let visual over-inject. 1.0 = no cap.
    merge_ratio = 1.0 if dedupe_results else visual_max_ratio
    if trace_stages is not None:
        trace_stages["retrieved"] = [h for coll in per_collection for h in coll]
        trace_stages["collections_queried"] = list(queried_collections)

    all_results = _rrf_merge_collections(
        per_collection, fetch_limit, visual_max_ratio=merge_ratio,
        visual_floor=0 if dedupe_results else visual_floor,
    )

    # Graph-aware expansion: promote related:-adjacent docs into the pool the reranker
    # sees. Fail-open. Off by default (opt in via search.graph.enabled); when enabled,
    # candidate_depth (default 50) widens the Qdrant fetch to seed the walk.
    if graph_enabled:
        all_results = _apply_graph_expansion(all_results, cfg, repo_root)

    # Recorded after any graph expansion, so "fused" is the pool the next
    # narrowing actually sees rather than the pool before a widening.
    if trace_stages is not None:
        trace_stages["fused"] = list(all_results)

    # De-duplicate by source so the shown top_n covers distinct docs (not duplicate
    # chunks of the same one). With a reranker on, dedup runs AFTER it by default
    # (`search.rerank.before_dedupe`, #153): the reranker scores chunks, so a file is
    # represented by the chunk the reranker likes best, not the one fusion ranked
    # first — which is often a loose match while the answer sits in another chunk.
    rerank_first = bool(rerank_enabled and rr_cfg.get("before_dedupe", True))
    passages_per_result = cfg.get("search", {}).get("passages_per_result", 1)

    def _dedupe_stage(hits: list) -> list:
        hits = _dedupe_by_source(hits, passages_per_result=passages_per_result)
        if trace_stages is not None:
            trace_stages["post_dedupe"] = list(hits)
        return hits

    if trace_stages is not None and dedupe_results and rerank_first:
        # Tell the tracer the narrowings ran in a different order than its default.
        trace_stages["stage_order"] = ("retrieved", "fused", "rerank_pool", "post_rerank",
                                       "post_dedupe", "final")

    if dedupe_results and not rerank_first:
        all_results = _dedupe_stage(all_results)

    # Optional second-stage cross-encoder reranking (opt-in via search.rerank.enabled)
    rerank_applied = False
    if rerank_enabled and all_results:
        from carta.search.rerank import rerank_dispatch
        pool_size = candidate_pool
        if rerank_first and dedupe_results:
            # candidate_pool counts chunks here, and dedup runs after the reranker. If
            # one long file floods the pool, it would collapse to fewer than top_n
            # files although more were fused, so grow it until it holds top_n distinct
            # files (or the list runs out). Never shrinks below candidate_pool.
            pool_size = _pool_size_covering_sources(all_results, candidate_pool, top_n)
        pool = all_results[:pool_size]
        # Recorded separately from post_rerank: hits beyond candidate_pool are never
        # scored by the cross-encoder at all. Blaming their loss on the reranker
        # points at reranker quality when the remedy is raising candidate_pool.
        if trace_stages is not None:
            trace_stages["rerank_pool"] = list(pool)
        # rerank_hits reads chunk text from key "text"; run_search stores it as "excerpt"
        for h in pool:
            h["text"] = h.get("excerpt", "")
        all_results = rerank_dispatch(
            query,
            pool,
            rr_cfg=rr_cfg,
            ollama_url=rerank_ollama_url(cfg),
            # Rerank-first keeps the whole scored pool: dedup still has to collapse
            # it, and cutting to top_n chunks first would leave fewer than top_n files.
            top_n=len(pool) if (rerank_first and dedupe_results) else top_n,
        )
        # Both backends stamp rerank_score only when they actually ran; every
        # fail-open path returns unstamped hits. Capture the signal before
        # stripping so callers (eval) can detect a silent fail-open.
        rerank_applied = any("rerank_score" in h for h in all_results)
        # Strip transient keys so returned dicts have a stable shape
        # regardless of whether reranking ran.
        for _h in all_results:
            _h.pop("text", None)
            _h.pop("rerank_score", None)
        if trace_stages is not None:
            trace_stages["post_rerank"] = list(all_results)

    if dedupe_results and rerank_first:
        all_results = _dedupe_stage(all_results)

    if stats is not None:
        stats["rerank_requested"] = rerank_enabled
        stats["rerank_applied"] = rerank_applied

    # Cap the visual lane's share of the SHOWN results (relative to top_n, not the
    # deepened fetch pool), preserving the #36 balance after dedup.
    if dedupe_results:
        # `diverted` collects only the hits the visual QUOTA rejected. The cap also
        # truncates to top_n, so snapshotting its *output* as a stage would make it
        # swallow every plain rank loss and report it as a visual-cap drop.
        cap_diverted: list = [] if trace_stages is not None else None
        all_results = _apply_visual_cap(all_results, top_n, visual_max_ratio,
                                        visual_floor=visual_floor,
                                        diverted=cap_diverted)
        if trace_stages is not None:
            trace_stages["cap_diverted"] = cap_diverted

    final = all_results[:top_n]
    if trace_stages is not None:
        trace_stages["final"] = list(final)
    return final
