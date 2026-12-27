"""Ollama embedding and Qdrant upsert for carta embed."""

import concurrent.futures
import hashlib
import sys
import time
import uuid

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    HnswConfigDiff,
    Modifier,
    MultiVectorConfig,
    MultiVectorComparator,
    PointStruct,
    SparseVector,
    SparseVectorParams,
    VectorParams,
)

from carta import backend
from carta.embed.cancel import check_cancel
from carta.config import (collection_name, collection_for_doc_type, ingest_ollama_url,
                          ollama_keep_alive)
from carta.qdrant import make_client

# nomic-embed-text produces 768-dimensional vectors
VECTOR_DIM = 768

# Named vector keys for hybrid collections
DENSE_VECTOR_NAME = "dense"
SPARSE_VECTOR_NAME = "bm25"


def _embed_input(chunk: dict) -> str:
    """Text fed to the embedders for a chunk: the contextual-header-augmented
    ``embed_text`` when present (see parse.apply_contextual_headers), else the raw
    ``text``. The Qdrant payload always stores raw ``text`` — only vectors see the header.
    """
    return chunk.get("embed_text") or chunk["text"]

# ColPali produces 128-dimensional patch vectors
COLPALI_VECTOR_DIM = 128

# Maximum number of PointStructs sent per client.upsert() call
BATCH_SIZE = 32

# Visual embeddings have multi-vector patches (1024 x 128 dims per page)
# Reduce batch size to stay under Qdrant's 32MB payload limit
VISUAL_BATCH_SIZE = 4

# Write-path Qdrant client timeout (s). The bulk re-embed upserts dense+sparse
# batches; the old 5s default could time out under load and silently drop a whole
# batch of already-embedded chunks. Reads/diagnostics already use 30s.
UPSERT_CLIENT_TIMEOUT_S = 30
# Retry a failed batch upsert this many times before giving up (transient 5xx/reset).
UPSERT_MAX_ATTEMPTS = 3
UPSERT_RETRY_BACKOFF_S = 0.25


class EmbedDimError(RuntimeError):
    """Embedding model returned a vector whose length != VECTOR_DIM.

    A model misconfiguration (e.g. pointing embed.ollama_model at a non-768 model)
    must fail loudly instead of every batch being rejected by Qdrant and swallowed
    as a silent zero-vector 'success'.
    """


_CONTEXT_OVERFLOW = "the input length exceeds the context length"

# Context-overflow recovery (#103). Overflow is counted in TOKENS, but text that
# is mostly long URLs/ids, CJK, base64 or wide tables carries many tokens per
# word, so word-count truncation can never get under the limit. Shrink by
# CHARACTERS instead (any tokenizer emits at most ~1 token per character), and
# keep going until the text fits or reaches the floor below.
_OVERFLOW_SHRINK = 0.5
_OVERFLOW_MIN_CHARS = 32
_OVERFLOW_MAX_ATTEMPTS = 12


class EmbedInputTooLong(RuntimeError):
    """The input overflowed the model's context even at the truncation floor.

    Typed so callers can tell a permanently un-embeddable chunk apart from a
    transient failure: retrying it on the next run can never succeed (#103).
    """


def _shrink_for_overflow(text: str) -> str:
    """Cut ``text`` to about half its characters, at a whitespace boundary
    when one falls in the back half of the kept span."""
    target = int(len(text) * _OVERFLOW_SHRINK)
    cut = text[:target]
    space = cut.rfind(" ")
    if space >= target // 2:
        cut = cut[:space]
    return cut.rstrip()


def _fastembed_available() -> bool:
    try:
        import fastembed  # noqa: F401
        return True
    except ImportError:
        return False


def get_embedding(
    text: str,
    ollama_url: str = "http://localhost:11434",
    model: str = "nomic-embed-text:latest",
    prefix: str = "search_document: ",
    timeout: float = 60,
) -> list[float]:
    """Get embedding vector from Ollama API.

    If Ollama reports the input exceeds the model's context length, halves the
    text by characters and retries until it fits; raises ``EmbedInputTooLong``
    only once the text would drop below ``_OVERFLOW_MIN_CHARS``.

    ``timeout`` is the per-request budget. The 60s default suits the ingest path,
    where a long document chunk against a cold model legitimately takes a while.
    Callers on a latency-critical path — notably the proactive-recall hook, which
    blocks prompt submission — pass something far smaller (issue #106).
    """
    attempt_text = text
    for attempt in range(_OVERFLOW_MAX_ATTEMPTS):
        resp = backend.ollama(
            "post", ollama_url, "/api/embeddings",
            json={"model": model, "prompt": f"{prefix}{attempt_text}", "keep_alive": ollama_keep_alive()},
            timeout=timeout,
        )
        if resp.status_code == 200:
            emb = resp.json().get("embedding")
            if not isinstance(emb, list) or not emb:
                # 200 with no usable vector (empty list / missing key) — fail loudly
                # rather than returning a zero/None vector that downstream search
                # silently swallows as "no results / nothing embedded" (#79).
                raise RuntimeError(
                    f"Ollama returned an empty/invalid embedding for model {model!r} — "
                    f"is the model pulled and the backend healthy? Run: carta doctor"
                )
            if attempt > 0:
                print(
                    f"  (truncated to {len(attempt_text)} of {len(text)} chars "
                    f"after {attempt} attempt(s))",
                    flush=True,
                )
            return emb
        body = resp.text
        if resp.status_code == 500 and _CONTEXT_OVERFLOW in body:
            shrunk = _shrink_for_overflow(attempt_text)
            if len(shrunk) < _OVERFLOW_MIN_CHARS:
                raise EmbedInputTooLong(
                    f"Ollama embedding failed — input too long even after truncation: {body[:200]}"
                )
            attempt_text = shrunk
            continue
        raise RuntimeError(f"Ollama embedding failed ({resp.status_code}): {body[:200]}")
    raise EmbedInputTooLong(
        f"Ollama embedding failed — input too long after {_OVERFLOW_MAX_ATTEMPTS - 1} "
        f"truncation attempts"
    )


class HybridUnavailableError(RuntimeError):
    """fastembed is missing, so a new collection could only be created dense-only (#180)."""


def dense_only_allowed(cfg: dict) -> bool:
    """True when the config explicitly turns hybrid search off (``search.hybrid.enabled:
    false``) — the one case where creating a dense-only collection is what was asked for.
    """
    hybrid = ((cfg or {}).get("search") or {}).get("hybrid") or {}
    return hybrid.get("enabled", True) is False


def ensure_collection(client: QdrantClient, coll_name: str, *,
                      allow_dense_only: bool = False) -> None:
    """Create Qdrant collection if it doesn't exist.

    - fastembed present: named-vector hybrid schema (dense + bm25 sparse) for
      BM25+RRF retrieval.
    - fastembed absent: refuse (``HybridUnavailableError``) unless
      ``allow_dense_only`` — a collection's schema is fixed at creation, so building
      it dense-only would turn hybrid search off for good, silently (#180). Callers
      pass ``dense_only_allowed(cfg)``. When allowed, the legacy unnamed-dense
      schema is created, consistent with the legacy upsert path.

    Existing collections (any schema) are left untouched; collection_is_hybrid()
    distinguishes them at upsert and query time.
    """
    if client.collection_exists(coll_name):
        return
    if _fastembed_available():
        client.create_collection(
            collection_name=coll_name,
            vectors_config={
                DENSE_VECTOR_NAME: VectorParams(size=VECTOR_DIM, distance=Distance.COSINE),
            },
            sparse_vectors_config={
                SPARSE_VECTOR_NAME: SparseVectorParams(modifier=Modifier.IDF),
            },
        )
        return
    if not allow_dense_only:
        raise HybridUnavailableError(
            f"fastembed is not installed (or cannot be imported), so {coll_name} could "
            f"only be created dense-only — and a collection's schema is fixed for good, "
            f"leaving BM25+RRF hybrid search off for it. Refusing. Fix the install: "
            f"`pip install 'fastembed>=0.4'` in Carta's environment (or reinstall "
            f"carta-cc), then check with `carta doctor`. To want dense-only on purpose, "
            f"set search.hybrid.enabled: false in .carta/config.yaml."
        )
    client.create_collection(
        collection_name=coll_name,
        vectors_config=VectorParams(size=VECTOR_DIM, distance=Distance.COSINE),
    )


def collection_is_hybrid(client: QdrantClient, coll_name: str) -> bool:
    """Return True if the collection has the named dense+sparse hybrid schema.

    Used to gate hybrid query logic: legacy unnamed-dense collections return
    False and fall through to the classic single-vector query path.

    Only a 404 / collection-not-found response is silently treated as False.
    Any other error (connectivity, SDK, etc.) is re-raised so callers see real
    failures instead of silently getting the wrong schema.
    """
    from qdrant_client.http.exceptions import UnexpectedResponse

    try:
        info = client.get_collection(coll_name)
    except UnexpectedResponse as e:
        if getattr(e, "status_code", None) == 404:
            return False
        raise

    vectors = info.config.params.vectors
    has_named_dense = isinstance(vectors, dict) and DENSE_VECTOR_NAME in vectors
    sparse = getattr(info.config.params, "sparse_vectors", None)
    has_sparse = bool(sparse) and SPARSE_VECTOR_NAME in sparse
    return has_named_dense and has_sparse


def query_dense(client: QdrantClient, coll_name: str, vector: list[float], **kwargs):
    """Run a plain dense-vector ``query_points`` against either collection schema.

    Named-vector (hybrid) collections REQUIRE ``using=DENSE_VECTOR_NAME`` — Qdrant
    400s without it — and legacy unnamed-dense collections reject ``using=``, so it
    is passed only when :func:`collection_is_hybrid` says so (#123, #178).
    ``kwargs`` go to ``query_points`` unchanged (``limit``, ``with_payload``,
    ``query_filter``, ...). Errors propagate; callers decide what is benign.
    """
    query_kwargs = {"collection_name": coll_name, "query": vector, **kwargs}
    if collection_is_hybrid(client, coll_name):
        query_kwargs["using"] = DENSE_VECTOR_NAME
    return client.query_points(**query_kwargs)


def _point_id_versioned(key: str, chunk_index: int, generation: int) -> str:
    """Deterministic UUID from key + chunk_index + generation.

    `key` is the repo-relative file_path (collision-free); legacy points used
    the filename-stem slug, which collided across same-stem files. Different
    generations produce different UUIDs, enabling retries without collisions.
    """
    raw = f"{key}:{chunk_index}:g{generation}"
    return str(uuid.UUID(hashlib.md5(raw.encode()).hexdigest()))


def _visual_point_id(key: str, page_num: int) -> str:
    """Deterministic UUID for visual page embeddings, keyed by file path."""
    raw = f"{key}:visual:{page_num}"
    return str(uuid.UUID(hashlib.md5(raw.encode()).hexdigest()))


# Set (in place) on a chunk dict that upsert_chunks could not embed because it
# overflows the model even at the truncation floor (#103). Callers read it to
# tell a permanent one-chunk gap from a transient failure; it never reaches a
# Qdrant payload because the chunk is never built into a point.
UNEMBEDDABLE_KEY = "_unembeddable"


def _note_unembeddable(chunk: dict, chunk_id: str, exc: Exception) -> None:
    chunk[UNEMBEDDABLE_KEY] = True
    print(
        f"Warning: unembeddable chunk {chunk_id} dropped — {exc}. "
        f"The rest of the document is kept; this chunk is a recorded gap.",
        flush=True,
    )


def upsert_chunks(chunks: list[dict], cfg: dict, client: QdrantClient = None,
                  collection: str | None = None, cancel_event=None) -> int:
    """Embed and upsert chunks to Qdrant using settings from cfg.

    Args:
        chunks: list of chunk dicts with at minimum keys:
            "slug", "text", "chunk_index"; "file_path" (repo-relative) should
            also be set — it is the primary point-ID key (slug is a fallback).
            Any additional keys are stored as Qdrant payload.
        cfg: carta config dict (must contain qdrant_url, embed.ollama_model and
             project_name; Ollama is ingest_ollama_url(cfg), #116).
        client: optional QdrantClient instance. If None, a new client is created.
        collection: target collection; None (the default) routes by the batch's
            doc_type. Session memory passes its own ``{project}_sessions`` here.
        cancel_event: optional threading.Event; once set, raises
            ``EmbedCancelled`` before the next embedding call or Qdrant write
            (a timed-out file must stop writing, #181).

    Returns:
        Number of points upserted.
    """
    # Drop empty/whitespace-only chunks before doing any work. Empty chunks produce
    # identical embedding-of-empty-string vectors — unfindable noise in the index.
    n_total = len(chunks)
    original_chunks = chunks  # keep reference for warning message when all are empty
    chunks = [c for c in chunks if (c.get("text") or "").strip()]
    n_dropped = n_total - len(chunks)
    if n_dropped:
        src = (chunks[0] if chunks else original_chunks[0]).get("file_path", "(unknown)")
        print(
            f"Warning: dropped {n_dropped} empty chunk(s) for {src} — "
            f"extraction produced no text for them",
            flush=True,
        )
    if not chunks:
        return 0

    # Route by the batch's doc_type (batches come from a single file, so they are
    # doc_type-homogeneous). Note types (quirk/bug-note/helpful-note) land in
    # {project}_notes; everything else (incl. image/visual chunk types) stays in _doc.
    batch_doc_type = chunks[0].get("doc_type", "unknown") if chunks else "unknown"
    coll_name = collection or collection_for_doc_type(cfg, batch_doc_type)
    embed_cfg = cfg["embed"]
    ollama_url = ingest_ollama_url(cfg)  # document embeds are ingest (#116)
    model = embed_cfg["ollama_model"]
    workers = max(1, int(embed_cfg.get("embedding_workers", 8)))

    if client is None:
        qdrant_url = cfg["qdrant_url"]
        client = make_client(url=qdrant_url, timeout=UPSERT_CLIENT_TIMEOUT_S)
    check_cancel(cancel_event)  # not even a create_collection once cancelled
    ensure_collection(client, coll_name, allow_dense_only=dense_only_allowed(cfg))

    # Determine schema ONCE before the chunk loop so every point in this batch
    # is written in the format that matches the collection.  No per-point guessing.
    is_hybrid = collection_is_hybrid(client, coll_name)
    # The query side encodes with the configured model; indexing must match (#159).
    from carta.embed.sparse import bm25_model_for
    bm25_model = bm25_model_for(cfg)

    def build_point(chunk: dict, vec: list[float]) -> PointStruct:
        if len(vec) != VECTOR_DIM:
            raise EmbedDimError(
                f"Embedding model '{model}' returned dim {len(vec)}, expected "
                f"{VECTOR_DIM}. The collection schema is fixed at {VECTOR_DIM}-d — "
                f"reconfigure embed.ollama_model or recreate the collection."
            )
        # The payload's doc_generation and the generation baked into the point
        # ID must agree — generation cleanup deletes by payload value.
        generation = chunk.get("doc_generation", 1)
        payload = {k: v for k, v in chunk.items() if k not in ("text", "embed_text")}
        payload["text"] = chunk["text"]
        payload["doc_generation"] = generation
        payload["stale_as_of"] = None
        payload["superseded_at"] = None
        payload["orphaned_at"] = None
        payload["sidecar_id"] = chunk.get("sidecar_id", "")
        payload["chunk_source_hash"] = chunk.get("chunk_source_hash", "")

        id_key = chunk.get("file_path")
        if not id_key:
            # Slug-keyed IDs collide across same-stem files; make a regression loud.
            print(
                f"Warning: chunk {chunk.get('slug', '?')}[{chunk.get('chunk_index', '?')}] "
                f"has no file_path — falling back to slug-keyed point ID",
                file=sys.stderr, flush=True,
            )
            id_key = chunk["slug"]
        point_id = _point_id_versioned(id_key, chunk["chunk_index"], generation)

        if is_hybrid:
            from carta.embed.sparse import embed_sparse_document
            sv = embed_sparse_document(_embed_input(chunk), model_name=bm25_model)
            vector: dict | list = {
                DENSE_VECTOR_NAME: vec,
                SPARSE_VECTOR_NAME: SparseVector(indices=sv.indices, values=sv.values),
            }
        else:
            # Legacy unnamed-dense collection — write matching format
            vector = vec

        return PointStruct(id=point_id, vector=vector, payload=payload)

    def flush(batch: list[PointStruct]) -> int:
        if not batch:
            return 0
        last_exc = None
        for _attempt in range(UPSERT_MAX_ATTEMPTS):
            check_cancel(cancel_event)
            try:
                client.upsert(collection_name=coll_name, points=batch)
                return len(batch)
            except Exception as e:  # transient 5xx / timeout / connection reset
                last_exc = e
                # Back off between attempts — retries fired within microseconds
                # rarely outlast a brief reset or a server mid-restart.
                if _attempt < UPSERT_MAX_ATTEMPTS - 1:
                    time.sleep(UPSERT_RETRY_BACKOFF_S * (_attempt + 1))
        # All retries exhausted: the batch is lost. The caller's returned count
        # therefore falls short of the expected chunk count, which _embed_one_file
        # surfaces as a partial/failed (re-pickable) status — never silent success.
        print(
            f"Warning: batch upsert failed after {UPSERT_MAX_ATTEMPTS} attempts — {last_exc}",
            flush=True,
        )
        return 0

    upserted = 0
    batch: list[PointStruct] = []

    check_cancel(cancel_event)
    if workers == 1:
        for chunk in chunks:
            check_cancel(cancel_event)
            chunk_id = f"{chunk.get('slug', '?')}[{chunk.get('chunk_index', '?')}]"
            try:
                vec = get_embedding(_embed_input(chunk), ollama_url=ollama_url, model=model)
                batch.append(build_point(chunk, vec))
            except EmbedDimError:
                raise  # model/collection dim mismatch — abort loudly, never swallow
            except EmbedInputTooLong as e:
                _note_unembeddable(chunk, chunk_id, e)
                continue
            except Exception as e:
                print(f"Warning: skipping chunk {chunk_id} — {e}", flush=True)
                continue
            if len(batch) >= BATCH_SIZE:
                upserted += flush(batch)
                batch = []
    else:
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="carta-embed"
        ) as ex:
            future_to_chunk = {
                ex.submit(get_embedding, _embed_input(c), ollama_url=ollama_url, model=model): c
                for c in chunks
            }
            for fut in concurrent.futures.as_completed(future_to_chunk):
                if cancel_event is not None and cancel_event.is_set():
                    # Drop the queued embedding calls instead of waiting them out.
                    ex.shutdown(wait=False, cancel_futures=True)
                    check_cancel(cancel_event)
                chunk = future_to_chunk[fut]
                chunk_id = f"{chunk.get('slug', '?')}[{chunk.get('chunk_index', '?')}]"
                try:
                    vec = fut.result()
                    batch.append(build_point(chunk, vec))
                except EmbedDimError:
                    raise  # model/collection dim mismatch — abort loudly, never swallow
                except EmbedInputTooLong as e:
                    _note_unembeddable(chunk, chunk_id, e)
                    continue
                except Exception as e:
                    print(f"Warning: skipping chunk {chunk_id} — {e}", flush=True)
                    continue
                if len(batch) >= BATCH_SIZE:
                    upserted += flush(batch)
                    batch = []

    upserted += flush(batch)
    return upserted


def ensure_visual_collection(client: QdrantClient, coll_name: str) -> None:
    """Create Qdrant multi-vector collection for ColPali visual embeddings.

    Creates a collection configured for late-interaction MaxSim retrieval
    using 128-dimensional patch vectors.

    Args:
        client: QdrantClient instance.
        coll_name: Collection name (typically "{project}_visual").

    Raises:
        RuntimeError: If collection creation fails.
    """
    if not client.collection_exists(coll_name):
        client.create_collection(
            collection_name=coll_name,
            vectors_config={
                "colpali": VectorParams(
                    size=COLPALI_VECTOR_DIM,
                    distance=Distance.COSINE,
                    multivector_config=MultiVectorConfig(
                        comparator=MultiVectorComparator.MAX_SIM
                    ),
                    hnsw_config=HnswConfigDiff(m=0),  # brute-force for MaxSim
                )
            },
        )


def upsert_visual_pages(
    pages: list[dict],
    cfg: dict,
    client: QdrantClient = None,
    cancel_event=None,
) -> int:
    """Upsert ColPali visual embeddings to Qdrant.

    Args:
        pages: List of page dicts with keys:
            - "slug": Document identifier
            - "page_num": 1-indexed page number
            - "vectors": numpy array of shape (num_patches, 128)
            - "file_path": Relative path to source PDF
            - "png_path": Relative path to cached PNG
            - Optional: "doc_type", "extraction_model", etc.
        cfg: carta config dict (must contain qdrant_url, project_name).
        client: Optional QdrantClient instance.

    Returns:
        Number of points upserted.

    Raises:
        RuntimeError: If upsert fails.
    """
    from carta.config import collection_name

    coll_name = f"{cfg['project_name']}_visual"

    if client is None:
        qdrant_url = cfg["qdrant_url"]
        client = make_client(url=qdrant_url, timeout=UPSERT_CLIENT_TIMEOUT_S)
    check_cancel(cancel_event)  # not even a create_collection once cancelled
    ensure_visual_collection(client, coll_name)

    upserted = 0
    batch: list[PointStruct] = []

    for page in pages:
        page_id = f"{page.get('slug', '?')}:p{page.get('page_num', '?')}"
        try:
            vectors = page["vectors"]
            # Convert numpy array to list of lists for Qdrant multi-vector
            if hasattr(vectors, "tolist"):
                vector_list = vectors.tolist()
            else:
                vector_list = list(vectors)

            # Build payload with page metadata
            payload = {
                k: v for k, v in page.items()
                if k not in ("vectors", "png_bytes")
            }
            payload["doc_type"] = page.get("doc_type", "visual_page")
            # Mirror upsert_chunks's build_point: stamp generation + lifecycle
            # fields so visual points share the text lane's staleness/cleanup model.
            payload["doc_generation"] = page.get("doc_generation", 1)
            payload["stale_as_of"] = None
            payload["superseded_at"] = None
            payload["orphaned_at"] = None

            id_key = page.get("file_path")
            if not id_key:
                # Slug-keyed IDs collide across same-stem files; make a regression loud.
                print(
                    f"Warning: visual page {page.get('slug', '?')}[p{page.get('page_num', '?')}] "
                    f"has no file_path — falling back to slug-keyed point ID",
                    file=sys.stderr, flush=True,
                )
                id_key = page["slug"]
            point_id = _visual_point_id(id_key, page["page_num"])

            point = PointStruct(
                id=point_id,
                vector={"colpali": vector_list},
                payload=payload,
            )
            batch.append(point)

        except Exception as e:
            print(f"Warning: skipping visual page {page_id} — {e}", flush=True)
            continue

        if len(batch) >= VISUAL_BATCH_SIZE:
            check_cancel(cancel_event)
            try:
                client.upsert(collection_name=coll_name, points=batch)
                upserted += len(batch)
            except Exception as e:
                print(f"Warning: visual batch upsert failed — {e}", flush=True)
            batch = []

    # Flush remaining points
    if batch:
        check_cancel(cancel_event)
        try:
            client.upsert(collection_name=coll_name, points=batch)
            upserted += len(batch)
        except Exception as e:
            print(f"Warning: visual batch upsert failed — {e}", flush=True)

    return upserted
