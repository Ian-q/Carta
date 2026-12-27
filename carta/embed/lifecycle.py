"""Pure-stdlib hash and mtime primitives + Qdrant lifecycle functions for embed tracking.

This module provides the decision-making core of the embed pipeline:
- Hash computation: raw bytes for binary formats (.pdf/.xlsx), LF-normalization for text
- mtime fast-path to skip rehashing when file unchanged
- Qdrant lifecycle ops: mark stale, delete superseded points, alert on staleness

Leaf module: lifecycle.py imports from qdrant_client but is NOT imported by other
carta.embed modules (no circular dependencies).
"""

import hashlib
import os
import time
from datetime import datetime
from pathlib import Path

from carta.embed.cancel import check_cancel
from carta.embed.filetypes import BINARY_SUFFIXES
from qdrant_client.models import FieldCondition, Filter, HasIdCondition, MatchValue

# Binary formats hashed as raw bytes. CRLF→LF normalization on a binary container
# (pdf, xlsx-zip) is semantically wrong: two distinct payloads differing only in
# \r\n vs \n byte sequences would collide. Text formats keep LF-normalization so
# Windows-checkout line-ending churn does not trigger re-embeds.
_BINARY_SUFFIXES = BINARY_SUFFIXES


def compute_file_hash(path: Path) -> str:
    """Compute SHA256 hash of a file, with LF-normalization for text formats.

    Args:
        path: Path to the file to hash.

    Returns:
        Lowercase hexadecimal SHA256 hash string (64 characters).

    Behavior:
        - Binary formats (.pdf, .xlsx): read_bytes() raw, hash without normalization
        - Markdown, CSV, and other text files: read_bytes(), normalize CRLF → LF, hash
    """
    raw_bytes = path.read_bytes()

    if path.suffix.lower() in _BINARY_SUFFIXES:
        hash_obj = hashlib.sha256(raw_bytes)
    else:
        normalized = raw_bytes.replace(b"\r\n", b"\n")
        hash_obj = hashlib.sha256(normalized)

    return hash_obj.hexdigest()


def needs_rehash(file_path: Path, sidecar: dict) -> bool:
    """Check if a file needs rehashing based on mtime fast-path.

    Args:
        file_path: Path to the file to check.
        sidecar: Sidecar metadata dict (from .embed-meta.yaml).

    Returns:
        True if file needs rehashing, False if mtime unchanged.

    Behavior:
        - Returns True if sidecar has no "file_mtime" key (never hashed before)
        - Returns False if actual mtime matches sidecar["file_mtime"] (no change)
        - Returns True if mtime values differ (file has changed)
    """
    if "file_mtime" not in sidecar:
        return True

    actual_mtime = os.path.getmtime(file_path)
    return actual_mtime != sidecar["file_mtime"]


def mark_sidecar_stale(
    client,
    collection_name: str,
    rel_path: str | None,
    now: datetime,
    exclude_generation: int | None = None,
) -> None:
    """Mark all of one source file's chunks as stale in Qdrant.

    Matched by the ``file_path`` payload. It used to match ``sidecar_id``, which
    nothing writes, so the flag was never set (#219).

    Args:
        client: Qdrant client instance.
        collection_name: Qdrant collection name.
        rel_path: repo-relative source path. If empty or None, this is a no-op.
        now: Current datetime to record as stale_as_of.
        exclude_generation: when set, points whose ``doc_generation`` equals it
            are left alone — used to flag only the generations a just-completed
            re-embed superseded, never the one it wrote (#96).

    Behavior:
        - If rel_path is empty string or None, returns without calling client
        - Otherwise, calls client.set_payload with Filter on file_path
        - Sets payload={stale_as_of: now.isoformat(), status: "stale"}
    """
    if not rel_path:  # an empty match would hit every point without a path
        return

    must_not = []
    if exclude_generation is not None:
        must_not.append(
            FieldCondition(key="doc_generation", match=MatchValue(value=exclude_generation))
        )
    filter_condition = Filter(
        must=[FieldCondition(key="file_path", match=MatchValue(value=rel_path))],
        must_not=must_not or None,
    )

    client.set_payload(
        collection_name=collection_name,
        payload={"stale_as_of": now.isoformat(), "status": "stale"},
        # set_payload's selector parameter is `points` (delete's is
        # `points_selector`); the old keyword raised TypeError on a real client.
        points=filter_condition,
    )


# Retry stale-point cleanup this many times before giving up. Cleanup is the sole
# mechanism that removes superseded generations (search applies no generation
# filter), so a transient failure that goes un-retried leaves old chunks
# permanently searchable until `carta embed --repair`.
DELETE_MAX_ATTEMPTS = 3
RETRY_BACKOFF_S = 0.25


def delete_other_points(
    client, collection_name: str, rel_path: str, keep_ids: list[str],
    extra_must: list | None = None, cancel_event=None,
) -> None:
    """Delete every point for a file except the ones just written.

    Runs after a successful, complete upsert. Catches everything the
    generation arithmetic missed: legacy slug-keyed points (different IDs),
    stale generations, and tail chunks of files that shrank — regardless of
    what doc_generation they carry.  Best-effort: errors are retried then
    reported, but never fail the embed that just succeeded.

    ``extra_must`` narrows the sweep to a subset of the file's points (the
    visual drain passes ``page_num`` + ``source`` conditions so re-draining one
    page only replaces that page's OCR points, #147).

    ``cancel_event`` (a timed-out embed worker's, #181) is checked before every
    attempt: once it is set, no further delete is sent and ``EmbedCancelled``
    is raised, so at most the one request already in flight can land.
    """
    selector = Filter(
        must=[FieldCondition(key="file_path", match=MatchValue(value=rel_path)),
              *(extra_must or [])],
        must_not=[HasIdCondition(has_id=keep_ids)],
    )
    last_exc = None
    for _attempt in range(DELETE_MAX_ATTEMPTS):
        check_cancel(cancel_event)
        try:
            client.delete(collection_name=collection_name, points_selector=selector)
            return
        except Exception as e:  # transient 5xx / timeout / connection reset
            last_exc = e
            # Space out retries — three attempts fired within microseconds don't
            # outlast a server still restarting or a brief connection reset.
            if _attempt < DELETE_MAX_ATTEMPTS - 1:
                time.sleep(RETRY_BACKOFF_S * (_attempt + 1))
    print(
        f"Warning: stale-point cleanup FAILED for {rel_path} after "
        f"{DELETE_MAX_ATTEMPTS} attempts — old chunks may resurface in search "
        f"until `carta embed --repair`: {last_exc}",
        flush=True,
    )


def check_stale_alert(stale_count: int, total_count: int, threshold: float) -> str | None:
    """Generate a warning if stale chunk percentage exceeds threshold.

    Args:
        stale_count: Number of stale chunks.
        total_count: Total number of chunks.
        threshold: Fraction (0.30 = 30%) to trigger alert.

    Returns:
        Warning string if stale_count / total_count >= threshold, None otherwise.

    Behavior:
        - Returns None if total_count == 0 (division by zero guard)
        - Returns None if stale_count / total_count < threshold
        - Returns warning message with percentage and "carta embed --force-stale" hint otherwise
    """
    if total_count == 0:
        return None

    percentage = (stale_count / total_count) * 100
    if percentage < threshold * 100:
        return None

    percent_int = int(percentage)
    return (
        f"Warning: {percent_int}% of embedded docs are stale. "
        f"Run 'carta embed --force-stale' to refresh them."
    )
