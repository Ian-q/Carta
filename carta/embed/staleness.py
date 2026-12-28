"""Which embedded sources changed since they were embedded (#152).

One classifier shared by every surface that asks the question — `carta embed`
(re-embeds), MCP ``carta_embed(scope='stale')``, `carta doctor` (corpus
integrity) and `carta status` (counts) — so they cannot disagree.

Kinds:

``changed``
    The sidecar recorded a ``file_hash`` and the file's content hash now differs.
``unhashed_changed``
    The sidecar has no ``file_hash`` (written by the batch embed path before
    #152, which stamped only ``file_mtime``) and the file was touched since it
    was embedded — or nothing records when it was embedded. Its content is
    unknown, so it is re-embedded once; that stamps the hash.
``unhashed_unchanged``
    No ``file_hash``, but the file's mtime still equals the ``file_mtime``
    recorded when it was embedded (or, with no ``file_mtime``, predates
    ``indexed_at``). The indexed content is the current content, so the hash
    can be backfilled without re-embedding.

Only sidecars whose status says the file is in the index are classified
(``INDEXED_STATUSES``). Re-pickable ones (``REPICKABLE_STATUSES``) are left to pending discovery, which already re-embeds them; any
other status (a hand-set ``dropped``, say) is not ours to resurrect.

Stdlib + PyYAML only (via induct/lifecycle): `carta status` imports this, and
must not pull in the vector stack.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from carta.embed.induct import iter_canonical_sidecars
from carta.embed.lifecycle import compute_file_hash

# Sidecar statuses that mean "not finished — retry me". Shared by batch
# discovery, the single-file fast-path guard, `carta status` and the scanner so
# they agree. Carta never writes "pending_embed", but sidecars carrying it exist
# (written by hand or by a script) and nothing else would ever clear it (#221).
REPICKABLE_STATUSES = frozenset({"pending", "pending_embed", "embed_failed", "partial"})

# Statuses meaning "this file's content is (meant to be) in the index".
# "stale" and "done" are legacy values still found in older sidecars.
INDEXED_STATUSES = frozenset({"embedded", "extraction_failed", "no_text_content",
                              "stale", "done"})

CHANGED = "changed"
UNHASHED_CHANGED = "unhashed_changed"
UNHASHED_UNCHANGED = "unhashed_unchanged"

# Kinds whose indexed content may not match the file: re-embed these.
REEMBED_KINDS = frozenset({CHANGED, UNHASHED_CHANGED})


@dataclass
class StaleEntry:
    sidecar_path: Path
    data: dict
    source: Path
    kind: str
    rel: str


def _parse_ts(value) -> Optional[float]:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value:
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _untouched_since_embed(mtime: float, data: dict) -> bool:
    """True when the file's mtime says it has not changed since it was embedded.

    ``file_mtime`` is the mtime recorded at embed time; equality means nobody
    wrote the file since. Without it, fall back to ``indexed_at``: a file last
    modified before it was indexed is what got indexed. No timestamp at all →
    unknown → False.
    """
    rec = data.get("file_mtime")
    if rec is not None:
        try:
            return float(rec) == mtime
        except (TypeError, ValueError):
            return False
    indexed = _parse_ts(data.get("indexed_at"))
    return indexed is not None and mtime <= indexed


def classify(source: Path, data: dict, *, quick: bool = False) -> Optional[str]:
    """Return the staleness kind of one embedded source, or None if current.

    quick=True trusts an unchanged mtime instead of hashing (for `carta status`,
    which walks every registered project and must stay cheap). The default
    hashes, as `carta embed` and `carta doctor` always have.
    """
    if data.get("status") not in INDEXED_STATUSES:
        return None
    mtime = os.path.getmtime(source)
    recorded = data.get("file_hash")
    if not recorded:
        return UNHASHED_UNCHANGED if _untouched_since_embed(mtime, data) else UNHASHED_CHANGED
    if quick and data.get("file_mtime") is not None and _untouched_since_embed(mtime, data):
        return None
    return CHANGED if compute_file_hash(source) != recorded else None


def scan_staleness(repo_root: Path, cfg: Optional[dict] = None, *,
                   quick: bool = False) -> list[StaleEntry]:
    """Classify every canonical sidecar whose source exists. Current ones are
    omitted. Order follows the sidecar walk; callers sort if they need to."""
    out: list[StaleEntry] = []
    for sc_path, data in iter_canonical_sidecars(repo_root, cfg):
        rel = data["current_path"]
        source = repo_root / rel
        if not source.is_file():
            continue
        try:
            kind = classify(source, data, quick=quick)
        except OSError:
            continue
        if kind is not None:
            out.append(StaleEntry(sc_path, data, source, kind, rel))
    return out
