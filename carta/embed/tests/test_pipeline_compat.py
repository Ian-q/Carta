"""carta.embed.pipeline is a compatibility module since the split (#191).

Every name it re-exports must be the very object its defining module holds, so an
existing `from carta.embed.pipeline import run_embed` keeps behaving exactly as
before. (Patching a name *on* the compat module does nothing; patch the module
that looks it up.)
"""

import importlib

import pytest

import carta.embed.pipeline as compat

_HOMES = {
    "FILE_TIMEOUT_S": "carta.embed.orchestrator",
    "run_embed": "carta.embed.orchestrator",
    "run_embed_file": "carta.embed.orchestrator",
    "_embed_one_file": "carta.embed.file_embed",
    "run_visual_embed": "carta.embed.visual_drain",
    "visual_text_counts_from_qdrant": "carta.embed.visual_drain",
    "VISUAL_DRAIN_SOURCE": "carta.embed.visual_drain",
    "discover_pending_files": "carta.embed.discovery",
    "detect_orphaned_sidecars": "carta.embed.discovery",
    "is_lfs_pointer": "carta.embed.discovery",
    "migrate_sidecars": "carta.embed.sidecar_updates",
    "_update_sidecar": "carta.embed.sidecar_updates",
    "_colpali_path_in_scope": "carta.embed.colpali_scope",
    "REPICKABLE_STATUSES": "carta.embed.staleness",
    "get_embedding": "carta.embed.embed",
    "collection_name": "carta.config",
    "run_search": "carta.search.search",
    "run_focus": "carta.search.focus",
    "render_page_png": "carta.search.focus",
    "QueryEmbeddingError": "carta.search.hybrid",
    "_hybrid_query_collection": "carta.search.hybrid",
}


def test_every_export_has_a_home():
    assert sorted(compat.__all__) == sorted(_HOMES)


@pytest.mark.parametrize("name", sorted(_HOMES))
def test_reexport_is_the_defining_object(name):
    home = importlib.import_module(_HOMES[name])
    assert getattr(compat, name) is getattr(home, name)
