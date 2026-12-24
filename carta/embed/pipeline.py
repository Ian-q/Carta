"""Compatibility module: the embed pipeline now lives in several modules (#191).

Re-exports the names callers have imported from ``carta.embed.pipeline`` so
existing imports keep working. New code should import from where each name is
defined:

* ``carta.embed.orchestrator``: ``run_embed``, ``run_embed_file``, ``FILE_TIMEOUT_S``
* ``carta.embed.file_embed``: the per-file embed (``_embed_one_file``)
* ``carta.embed.visual_drain``: ``run_visual_embed`` (``carta embed --visual``)
* ``carta.embed.discovery``: ``discover_pending_files``, ``detect_orphaned_sidecars``,
  ``is_lfs_pointer``
* ``carta.embed.sidecar_updates``: ``migrate_sidecars`` and sidecar lifecycle updates
* ``carta.search.search`` / ``carta.search.focus`` / ``carta.search.hybrid``:
  ``run_search``, ``run_focus``, ``QueryEmbeddingError``

Patching a name here (``mock.patch("carta.embed.pipeline.X")``) changes nothing:
patch the module that looks the name up.
"""

from carta.config import collection_name
from carta.embed.colpali_scope import _colpali_path_in_scope
from carta.embed.discovery import detect_orphaned_sidecars, discover_pending_files, is_lfs_pointer
from carta.embed.embed import get_embedding
from carta.embed.file_embed import _embed_one_file
from carta.embed.orchestrator import FILE_TIMEOUT_S, run_embed, run_embed_file
from carta.embed.sidecar_updates import _update_sidecar, migrate_sidecars
from carta.embed.staleness import REPICKABLE_STATUSES
from carta.embed.visual_drain import (
    VISUAL_DRAIN_SOURCE, run_visual_embed, visual_text_counts_from_qdrant,
)
from carta.search.focus import render_page_png, run_focus
from carta.search.hybrid import QueryEmbeddingError, _hybrid_query_collection
from carta.search.search import run_search

__all__ = [
    "FILE_TIMEOUT_S",
    "QueryEmbeddingError",
    "REPICKABLE_STATUSES",
    "VISUAL_DRAIN_SOURCE",
    "collection_name",
    "detect_orphaned_sidecars",
    "discover_pending_files",
    "get_embedding",
    "is_lfs_pointer",
    "migrate_sidecars",
    "render_page_png",
    "run_embed",
    "run_embed_file",
    "run_focus",
    "run_search",
    "run_visual_embed",
    "visual_text_counts_from_qdrant",
    # Private names in-repo callers imported from here before the split.
    "_colpali_path_in_scope",
    "_embed_one_file",
    "_hybrid_query_collection",
    "_update_sidecar",
]
