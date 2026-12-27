"""Tests for carta embed <files> targeted path."""
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch, call
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def _make_args(files):
    args = MagicMock()
    args.files = files
    return args


@patch("carta.embed.orchestrator.run_embed_file")
@patch("carta.config.load_config")
@patch("carta.cli.find_config")
def test_targeted_calls_run_embed_file(mock_find_config, mock_load_config, mock_run_embed_file, tmp_path):
    """When files are passed, run_embed_file is called for each; targeted embed now
    also holds the single-writer lock (audit CA-2)."""
    from carta.cli import cmd_embed

    cfg_path = tmp_path / ".carta" / "config.yaml"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.touch()
    mock_find_config.return_value = cfg_path
    mock_load_config.return_value = {
        "modules": {"doc_embed": True},
        "qdrant_url": "http://localhost:6333",
        "embed": {"ollama_url": "http://localhost:11434", "ollama_model": "nomic-embed-text"},
    }
    mock_run_embed_file.return_value = {"status": "ok", "chunks": 42}

    pdf = tmp_path / "test.pdf"
    pdf.touch()

    with patch("carta.embed.lock.acquire") as mock_lock, \
         patch("carta.ui.Progress") as MockProgress:
        mock_progress = MagicMock()
        mock_progress.__enter__ = MagicMock(return_value=mock_progress)
        mock_progress.__exit__ = MagicMock(return_value=False)
        MockProgress.return_value = mock_progress

        with pytest.raises(SystemExit) as exc_info:
            cmd_embed(_make_args([str(pdf)]))

        assert exc_info.value.code == 0
        # Targeted embed now holds the single-writer lock too (audit CA-2).
        mock_lock.assert_called_once()
        # run_embed_file called with force=True
        mock_run_embed_file.assert_called_once_with(
            Path(str(pdf)), mock_load_config.return_value, force=True, progress=mock_progress,
            typed=True,
        )


@patch("carta.embed.orchestrator.run_embed_file")
@patch("carta.config.load_config")
@patch("carta.cli.find_config")
def test_targeted_missing_file_exits_1(mock_find_config, mock_load_config, mock_run_embed_file, tmp_path):
    """FileNotFoundError from run_embed_file causes exit(1)."""
    from carta.cli import cmd_embed

    cfg_path = tmp_path / ".carta" / "config.yaml"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.touch()
    mock_find_config.return_value = cfg_path
    mock_load_config.return_value = {
        "modules": {"doc_embed": True},
        "qdrant_url": "http://localhost:6333",
        "embed": {},
    }
    mock_run_embed_file.side_effect = FileNotFoundError("no such file: ghost.pdf")

    with patch("carta.ui.Progress") as MockProgress:
        mock_progress = MagicMock()
        mock_progress.__enter__ = MagicMock(return_value=mock_progress)
        mock_progress.__exit__ = MagicMock(return_value=False)
        MockProgress.return_value = mock_progress

        with pytest.raises(SystemExit) as exc_info:
            cmd_embed(_make_args(["ghost.pdf"]))

        assert exc_info.value.code == 1


@patch("carta.embed.orchestrator.run_embed_file")
@patch("carta.config.load_config")
@patch("carta.cli.find_config")
def test_targeted_multiple_files_all_processed(mock_find_config, mock_load_config, mock_run_embed_file, tmp_path):
    """All files are processed even if one errors; exit 1 if any errors."""
    from carta.cli import cmd_embed

    cfg_path = tmp_path / ".carta" / "config.yaml"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.touch()
    mock_find_config.return_value = cfg_path
    mock_load_config.return_value = {
        "modules": {"doc_embed": True},
        "qdrant_url": "http://localhost:6333",
        "embed": {},
    }
    mock_run_embed_file.side_effect = [
        {"status": "ok", "chunks": 10},
        FileNotFoundError("missing.pdf not found"),
        {"status": "ok", "chunks": 5},
    ]

    with patch("carta.ui.Progress") as MockProgress:
        mock_progress = MagicMock()
        mock_progress.__enter__ = MagicMock(return_value=mock_progress)
        mock_progress.__exit__ = MagicMock(return_value=False)
        MockProgress.return_value = mock_progress

        with pytest.raises(SystemExit) as exc_info:
            cmd_embed(_make_args(["a.pdf", "missing.pdf", "b.pdf"]))

        assert exc_info.value.code == 1
        assert mock_run_embed_file.call_count == 3


@patch("carta.embed.file_embed.upsert_chunks", return_value=1)
@patch("carta.embed.file_embed.delete_other_points")
def test_embed_one_file_cleans_other_points(mock_del, mock_upsert, tmp_path):
    """_embed_one_file calls delete_other_points with correct file_path and keep_ids."""
    from carta.embed.file_embed import _embed_one_file
    from carta.embed.embed import _point_id_versioned

    repo = tmp_path
    doc = repo / "docs" / "a.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("# Title\n\nsome content here\n")
    cfg = {
        "project_name": "test",
        "qdrant_url": "http://localhost:6333",
        "embed": {"ollama_url": "http://x", "ollama_model": "m"},
    }
    file_info = {"slug": "a", "doc_type": "unknown", "generation": 2}
    count, updates = _embed_one_file(doc, file_info, cfg, MagicMock(), repo, 800, 0.15)

    mock_del.assert_called_once()
    kwargs = mock_del.call_args.kwargs
    assert kwargs["rel_path"] == "docs/a.md"
    # keep_ids must be path-derived (not slug-derived), at generation 2
    keep_ids = kwargs["keep_ids"]
    assert len(keep_ids) >= 1
    for kid in keep_ids:
        # Every ID must be derivable from the file_path (not slug) at gen 2
        assert kid == _point_id_versioned("docs/a.md", 0, 2) or any(
            kid == _point_id_versioned("docs/a.md", i, 2) for i in range(10)
        )

    # Verify chunks passed to upsert carry doc_generation == 2
    upsert_call_chunks = mock_upsert.call_args.args[0]
    assert all(c.get("doc_generation") == 2 for c in upsert_call_chunks)


@patch("carta.embed.file_embed.upsert_chunks", return_value=1)
@patch("carta.embed.file_embed.delete_other_points")
def test_c1_regression_same_generation_cleanup(mock_del, mock_upsert, tmp_path):
    """C1 regression: re-embed without a generation key (bulk path, generation defaults to 1)
    must still call delete_other_points with the correct path-derived keep_ids.

    Before the fix, bulk sidecars had generation=0 → first re-embed computed
    new_generation=0+1=1, reusing generation 1, so delete_other_generations skipped
    all prior gen-1 points. This test pins that cleanup no longer depends on
    generation arithmetic — it deletes by ID-set.
    """
    from carta.embed.file_embed import _embed_one_file
    from carta.embed.embed import _point_id_versioned

    repo = tmp_path
    doc = repo / "docs" / "bulk.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("# Bulk\n\nsome content for bulk embed\n")

    cfg = {
        "project_name": "test",
        "qdrant_url": "http://localhost:6333",
        "embed": {"ollama_url": "http://x", "ollama_model": "m"},
    }
    # Bulk path: file_info has NO generation key — defaults to 1 inside _embed_one_file
    file_info = {"slug": "bulk", "doc_type": "unknown"}
    count, updates = _embed_one_file(doc, file_info, cfg, MagicMock(), repo, 800, 0.15)

    # delete_other_points MUST be called even when generation stays at 1
    mock_del.assert_called_once()
    kwargs = mock_del.call_args.kwargs
    assert kwargs["rel_path"] == "docs/bulk.md"

    # keep_ids must be path-derived at generation 1
    keep_ids = kwargs["keep_ids"]
    assert len(keep_ids) >= 1
    expected_id_0 = _point_id_versioned("docs/bulk.md", 0, 1)
    assert expected_id_0 in keep_ids, (
        f"Expected path-derived ID for chunk 0 gen 1 ({expected_id_0!r}) in keep_ids, "
        f"but got: {keep_ids}"
    )


@patch("carta.embed.file_embed.upsert_chunks", return_value=1)
@patch("carta.embed.file_embed.delete_other_points")
def test_bulk_path_persists_generation_in_sidecar_updates(mock_del, mock_upsert, tmp_path):
    """Part 2 — bulk path (no generation in file_info) must include generation: 1 in sidecar_updates.

    Before the fix, bulk sidecars stayed at generation=0, so the next targeted
    re-embed computed new_generation = 0+1 = 1, reusing generation 1, and the
    old generation-arithmetic cleanup skipped all prior gen-1 points.
    """
    from carta.embed.file_embed import _embed_one_file

    repo = tmp_path
    doc = repo / "docs" / "bulk2.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("# Bulk Gen Persistence\n\nsome content to embed\n")

    cfg = {
        "project_name": "test",
        "qdrant_url": "http://localhost:6333",
        "embed": {"ollama_url": "http://x", "ollama_model": "m"},
    }
    # Bulk path: no generation key in file_info
    file_info = {"slug": "bulk2", "doc_type": "unknown"}
    count, sidecar_updates = _embed_one_file(doc, file_info, cfg, MagicMock(), repo, 800, 0.15)

    assert "generation" in sidecar_updates, (
        "sidecar_updates must include 'generation' so the bulk sidecar tracks the "
        "correct generation and future re-embeds don't reuse stale generation numbers"
    )
    assert sidecar_updates["generation"] == 1, (
        f"Expected generation=1 in sidecar_updates (bulk default), got {sidecar_updates.get('generation')!r}"
    )


# ---------------------------------------------------------------------------
# Test 2: run_embed_file resets visual_done on hash-changed re-embed
# ---------------------------------------------------------------------------

@patch("carta.embed.file_embed.delete_other_points")
@patch("carta.embed.file_embed.upsert_chunks", return_value=3)
@patch("carta.embed.sidecar_updates.mark_sidecar_stale")
@patch("carta.embed.orchestrator.ensure_collection")
@patch("carta.embed.orchestrator.make_client")
@patch("carta.embed.orchestrator._update_sidecar")
@patch("carta.embed.orchestrator.read_sidecar")
@patch("carta.embed.orchestrator.write_sidecar")
@patch("carta.embed.orchestrator.sidecar_path")
@patch("carta.embed.orchestrator.compute_file_hash", return_value="newhash")
@patch("carta.embed.orchestrator.needs_rehash", return_value=True)
@patch("carta.embed.orchestrator.find_config")
def test_run_embed_file_resets_visual_done_on_hash_change(
    mock_find_config,
    mock_needs_rehash,
    mock_compute_hash,
    mock_sidecar_path,
    mock_write_sidecar,
    mock_read_sidecar,
    mock_update_sidecar,
    MockQdrantClient,
    mock_ensure_collection,
    mock_mark_stale,
    mock_upsert,
    mock_del_other_points,
    tmp_path,
):
    """run_embed_file on a hash-changed file must write visual_done: [] into the sidecar.

    Regression: before fix, visual_done was never cleared on re-embed, so
    add_pending_pages excluded already-done pages and OCR chunks were permanently lost.
    """
    from carta.embed.orchestrator import run_embed_file
    from carta.embed.visual_queue import VISUAL_DONE_KEY

    # Set up a real markdown file so _embed_one_file can read it
    doc = tmp_path / "docs" / "a.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("# Title\n\nsome content here to chunk\n")

    cfg_path = tmp_path / ".carta" / "config.yaml"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.touch()
    mock_find_config.return_value = cfg_path

    sc_path = tmp_path / ".carta" / "sidecars" / "a.embed-meta.yaml"
    mock_sidecar_path.return_value = sc_path
    sc_path.parent.mkdir(parents=True)
    sc_path.touch()

    # Sidecar already has some visual_done pages from a previous visual pass
    mock_read_sidecar.return_value = {
        "slug": "a",
        "doc_type": "unknown",
        "generation": 1,
        "file_hash": "oldhash",
        "sidecar_id": None,
        VISUAL_DONE_KEY: [1, 2, 3],
    }

    cfg = {
        "project_name": "test",
        "qdrant_url": "http://localhost:6333",
        "embed": {"ollama_url": "http://x", "ollama_model": "m"},
    }

    run_embed_file(doc, cfg)

    # Collect all _update_sidecar calls and merge their updates (last write wins per key)
    assert mock_update_sidecar.called, "_update_sidecar was never called"
    merged = {}
    for c in mock_update_sidecar.call_args_list:
        merged.update(c.args[1])

    assert VISUAL_DONE_KEY in merged, (
        f"visual_done key not written to sidecar on hash-change re-embed; "
        f"sidecar updates keys: {list(merged.keys())}"
    )
    assert merged[VISUAL_DONE_KEY] == [], (
        f"Expected visual_done=[] after hash-change re-embed, got: {merged[VISUAL_DONE_KEY]}"
    )


# ---------------------------------------------------------------------------
# Test 3: partial upsert skips delete_other_points and prints warning
# ---------------------------------------------------------------------------

@patch("carta.embed.file_embed.delete_other_points")
@patch("carta.embed.file_embed.upsert_chunks", return_value=1)   # partial: returns 1, expected >= 2
def test_partial_upsert_skips_cleanup_and_warns(mock_upsert, mock_del, tmp_path, capsys):
    """When upsert_chunks returns fewer chunks than attempted, cleanup must be skipped
    and a warning mentioning 'partial upsert' must be printed.

    Regression: before fix, cleanup after partial upsert deleted gen-1 points while
    the failed gen-2 batch left those chunk indexes in neither generation.
    """
    from carta.embed.file_embed import _embed_one_file

    repo = tmp_path
    doc = repo / "docs" / "b.md"
    doc.parent.mkdir(parents=True)
    # Write enough content to produce at least 2 chunks
    doc.write_text("# Title\n\n" + ("word " * 200) + "\n\n" + ("more content " * 200) + "\n")

    cfg = {
        "project_name": "test",
        "qdrant_url": "http://localhost:6333",
        "embed": {"ollama_url": "http://x", "ollama_model": "m"},
    }
    file_info = {"slug": "b", "doc_type": "unknown", "generation": 2}

    _embed_one_file(doc, file_info, cfg, MagicMock(), repo, 800, 0.15)

    # Cleanup must NOT have been called
    mock_del.assert_not_called()

    # Warning must be printed mentioning "partial upsert"
    captured = capsys.readouterr()
    assert "partial upsert" in captured.out or "partial upsert" in captured.err, (
        f"Expected 'partial upsert' warning in stdout/stderr; got:\n"
        f"  stdout: {captured.out!r}\n"
        f"  stderr: {captured.err!r}"
    )


# ---------------------------------------------------------------------------
# Test 4: zero-usable-chunks files are flagged extraction_failed
# ---------------------------------------------------------------------------

@patch("carta.embed.file_embed.upsert_chunks", return_value=0)
def test_zero_usable_chunks_marks_extraction_failed(mock_upsert, tmp_path, capsys):
    """A file that yields zero usable text chunks gets status=extraction_failed.

    An empty markdown file produces zero chunks (not empty-text chunks), so the
    check must handle the case where len(enriched) == 0 directly.
    """
    from carta.embed.file_embed import _embed_one_file

    repo = tmp_path
    doc = repo / "docs" / "scan.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("")  # extraction yields nothing

    cfg = {
        "project_name": "test", "qdrant_url": "http://localhost:6333",
        "embed": {"ollama_url": "http://x", "ollama_model": "m"},
    }
    count, updates = _embed_one_file(
        doc, {"slug": "scan", "doc_type": "unknown"},
        cfg, MagicMock(), repo, 800, 0.15,
    )
    assert count == 0
    assert updates["status"] == "extraction_failed"
    captured = capsys.readouterr()
    assert "0 extractable characters" in captured.out or "0 extractable characters" in captured.err


# ---------------------------------------------------------------------------
# Test 5: partial-empty enriched list — cleanup gate uses non-empty count
# ---------------------------------------------------------------------------

@patch("carta.embed.file_embed.delete_other_points")
@patch("carta.embed.file_embed.upsert_chunks", return_value=2)
def test_partial_empty_chunks_cleanup_gate_uses_nonempty_count(mock_upsert, mock_del, tmp_path):
    """When some chunks are empty and upsert_chunks returns 2 (non-empty count),
    cleanup SHOULD be called — expected_text must count only non-empty chunks.

    This verifies that the expected_text fix doesn't accidentally break the gate
    for files where some (but not all) chunks are empty.
    """
    from carta.embed.file_embed import _embed_one_file

    repo = tmp_path
    doc = repo / "docs" / "c.md"
    doc.parent.mkdir(parents=True)
    # Write content that produces chunks; upsert_chunks is patched to return 2
    # (simulating 3 raw chunks of which 1 was empty and dropped by the guard).
    doc.write_text("# Title\n\nsome content\n\nmore content\n\neven more content\n")

    cfg = {
        "project_name": "test", "qdrant_url": "http://localhost:6333",
        "embed": {"ollama_url": "http://x", "ollama_model": "m"},
    }
    file_info = {"slug": "c", "doc_type": "unknown", "generation": 1}

    # Patch chunk_text to return 3 chunks where 1 is empty-text, 2 are real.
    # This simulates the scenario where upsert_chunks drops 1 empty, returns 2.
    with patch("carta.embed.file_embed.chunk_text") as mock_chunk:
        mock_chunk.return_value = [
            {"chunk_index": 0, "text": "real content one"},
            {"chunk_index": 1, "text": ""},  # empty — will be dropped by guard
            {"chunk_index": 2, "text": "real content two"},
        ]
        _embed_one_file(doc, file_info, cfg, MagicMock(), repo, 800, 0.15)

    # With expected_text = 2 (non-empty) and upsert returning 2, gate must pass
    mock_del.assert_called_once()


@patch("carta.embed.file_embed._mark_or_collect_visual_pages", return_value={})
@patch("carta.embed.file_embed.upsert_chunks", return_value=0)
@patch("carta.embed.file_embed.extract_pdf_text_and_classify")
@patch("carta.embed.file_embed.PageAnalyzer")
def test_pdf_zero_usable_queues_all_pages_for_ocr(
        mock_analyzer, mock_extract, mock_upsert, mock_mark, tmp_path):
    """A textless PDF with nothing auto-queued is routed to OCR — every page is
    queued for the --visual drain — instead of dead-ending at extraction_failed
    (#38 part 1)."""
    from carta.embed.file_embed import _embed_one_file
    from carta.embed.visual_queue import VISUAL_PENDING_KEY
    repo = tmp_path
    doc = repo / "docs" / "scan.pdf"
    doc.parent.mkdir(parents=True)
    doc.write_bytes(b"%PDF-1.4 fake")
    mock_extract.return_value = (
        [{"page": 1, "text": ""}, {"page": 2, "text": ""}], [])
    cfg = {
        "project_name": "test", "qdrant_url": "http://localhost:6333",
        "embed": {"ollama_url": "http://x", "ollama_model": "m"},
    }
    count, updates = _embed_one_file(doc, {"slug": "scan", "doc_type": "unknown"},
                                     cfg, MagicMock(), repo, 800, 0.15)
    assert count == 0
    assert updates["status"] != "extraction_failed"
    assert updates[VISUAL_PENDING_KEY] == [1, 2]


@patch("carta.embed.file_embed._mark_or_collect_visual_pages", return_value={})
@patch("carta.embed.file_embed.upsert_chunks", return_value=0)
@patch("carta.embed.file_embed.extract_pdf_text_and_classify")
@patch("carta.embed.file_embed.PageAnalyzer")
def test_pdf_zero_usable_flags_when_vision_disabled(
        mock_analyzer, mock_extract, mock_upsert, mock_mark, tmp_path, capsys):
    """With OCR/vision disabled there is no recovery path, so a textless PDF is
    still flagged extraction_failed."""
    from carta.embed.file_embed import _embed_one_file
    repo = tmp_path
    doc = repo / "docs" / "scan.pdf"
    doc.parent.mkdir(parents=True)
    doc.write_bytes(b"%PDF-1.4 fake")
    mock_extract.return_value = ([{"page": 1, "text": ""}], [])
    cfg = {
        "project_name": "test", "qdrant_url": "http://localhost:6333",
        "embed": {"ollama_url": "http://x", "ollama_model": "m",
                  "vision_routing": "off"},
    }
    count, updates = _embed_one_file(doc, {"slug": "scan", "doc_type": "unknown"},
                                     cfg, MagicMock(), repo, 800, 0.15)
    assert count == 0
    assert updates["status"] == "extraction_failed"
    assert "0 extractable characters" in capsys.readouterr().out


@patch("carta.embed.file_embed._mark_or_collect_visual_pages")
@patch("carta.embed.file_embed.upsert_chunks", return_value=0)
@patch("carta.embed.file_embed.extract_pdf_text_and_classify")
@patch("carta.embed.file_embed.PageAnalyzer")
def test_pdf_zero_text_with_queued_visual_pages_not_flagged(
        mock_analyzer, mock_extract, mock_upsert, mock_mark, tmp_path):
    """A PDF awaiting pass-2 visual embedding is NOT extraction_failed."""
    from carta.embed.file_embed import _embed_one_file
    from carta.embed.visual_queue import VISUAL_PENDING_KEY
    repo = tmp_path
    doc = repo / "docs" / "scan.pdf"
    doc.parent.mkdir(parents=True)
    doc.write_bytes(b"%PDF-1.4 fake")
    mock_extract.return_value = ([{"page": 1, "text": ""}], [object()])
    mock_mark.return_value = {VISUAL_PENDING_KEY: [1]}
    cfg = {
        "project_name": "test", "qdrant_url": "http://localhost:6333",
        "embed": {"ollama_url": "http://x", "ollama_model": "m"},
    }
    count, updates = _embed_one_file(doc, {"slug": "scan", "doc_type": "unknown"},
                                     cfg, MagicMock(), repo, 800, 0.15)
    assert count == 0
    assert updates["status"] != "extraction_failed"


@patch("carta.embed.file_embed.delete_other_points")
@patch("carta.embed.file_embed._build_vision_metadata", return_value=None)
@patch("carta.embed.file_embed.extract_pdf_text_and_classify")
@patch("carta.embed.file_embed.PageAnalyzer")
def test_empty_image_chunks_do_not_trip_partial_upsert_gate(
        mock_analyzer, mock_extract, mock_vmeta, mock_del, tmp_path, capsys):
    """A dropped (empty-text) image chunk is a clean drop, not a partial failure:
    the stale-generation cleanup must still run and no partial-upsert warning prints."""
    import carta.embed.file_embed
    repo = tmp_path
    doc = repo / "docs" / "mixed.pdf"
    doc.parent.mkdir(parents=True)
    doc.write_bytes(b"%PDF-1.4 fake")
    # Text extraction yields one real chunk; classification fails (None) so the
    # legacy inline-vision path is skipped — we instead exercise the gate math
    # directly through upsert_chunks' real drop behaviour via the text path.
    mock_extract.side_effect = Exception("classify boom")

    real_counts = {}
    def fake_upsert(chunks, cfg, client=None, **kw):
        # emulate upsert_chunks' drop filter faithfully
        kept = [c for c in chunks if (c.get("text") or "").strip()]
        real_counts["attempted"] = len(chunks)
        real_counts["kept"] = len(kept)
        return len(kept)

    with patch("carta.embed.file_embed.upsert_chunks", side_effect=fake_upsert), \
         patch("carta.embed.file_embed.extract_pdf_text",
               return_value=[{"page": 1, "text": "real text"}, {"page": 2, "text": ""}]):
        cfg = {"project_name": "test", "qdrant_url": "http://localhost:6333",
               "embed": {"ollama_url": "http://x", "ollama_model": "m",
                         "two_pass_visual": True}}
        count, updates = carta.embed.file_embed._embed_one_file(doc, {"slug": "mixed", "doc_type": "unknown"},
                                            cfg, MagicMock(), repo, 800, 0.15)

    out = capsys.readouterr()
    assert "partial upsert" not in out.out + out.err
    mock_del.assert_called_once()


@patch("carta.embed.file_embed.delete_other_points")
@patch("carta.embed.file_embed._build_vision_metadata", return_value=None)
def test_empty_image_description_does_not_trip_partial_upsert_gate(
        mock_vmeta, mock_del, tmp_path, capsys):
    """An empty VLM/OCR description yields an empty image chunk that upsert_chunks
    drops — a clean drop, not a partial failure. Cleanup must still run."""
    import carta.embed.file_embed

    repo = tmp_path
    doc = repo / "docs" / "imgs.pdf"
    doc.parent.mkdir(parents=True)
    doc.write_bytes(b"%PDF-1.4 fake")

    def fake_upsert(chunks, cfg, client=None, **kw):
        return len([c for c in chunks if (c.get("text") or "").strip()])

    descs = [
        {"text": "a real diagram description", "page_num": 1, "image_index": 0},
        {"text": "", "page_num": 2, "image_index": 0},  # blank page → empty desc
    ]
    with patch("carta.embed.file_embed.upsert_chunks", side_effect=fake_upsert), \
         patch("carta.embed.file_embed.extract_pdf_text",
               return_value=[{"page": 1, "text": "real body text"}]), \
         patch("carta.vision.router.extract_image_descriptions_intelligent",
               return_value=descs):
        cfg = {"project_name": "test", "qdrant_url": "http://localhost:6333",
               "embed": {"ollama_url": "http://x", "ollama_model": "m",
                         "two_pass_visual": False}}
        count, updates = carta.embed.file_embed._embed_one_file(doc, {"slug": "imgs", "doc_type": "unknown"},
                                            cfg, MagicMock(), repo, 800, 0.15)

    out = capsys.readouterr()
    assert "partial upsert" not in out.out + out.err
    mock_del.assert_called_once()


# ---------------------------------------------------------------------------
# Task 4: Sidecar status bookkeeping fix + true force re-embed
# ---------------------------------------------------------------------------

class TestRunEmbedFileLifecycle:
    def _cfg(self):
        return {
            "project_name": "test",
            "qdrant_url": "http://localhost:6333",
            "embed": {"ollama_url": "http://x", "ollama_model": "m"},
        }

    def _setup_repo(self, tmp_path):
        """Create a minimal repo with .carta dir and a doc file."""
        repo = tmp_path
        (repo / ".carta").mkdir()
        doc = repo / "docs" / "a.md"
        doc.parent.mkdir(parents=True)
        doc.write_text("# hi\n\ncontent\n")
        return repo, doc

    @patch("carta.embed.orchestrator.make_client")
    @patch("carta.embed.orchestrator.ensure_collection")
    @patch("carta.embed.sidecar_updates.mark_sidecar_stale")
    @patch("carta.embed.orchestrator._embed_one_file",
           return_value=(3, {"status": "embedded", "chunk_count": 3}))
    @patch("carta.embed.orchestrator.find_config")
    def test_successful_embed_ends_embedded_not_stale(
            self, mock_fc, mock_embed, mock_mark, mock_ensure, mock_qc, tmp_path):
        """After successful re-embed: sidecar status == 'embedded' and stale_as_of is None."""
        from carta.embed.orchestrator import run_embed_file
        from carta.embed.induct import sidecar_path, read_sidecar
        repo, doc = self._setup_repo(tmp_path)
        mock_fc.return_value = repo / ".carta" / "config.yaml"

        result = run_embed_file(doc, self._cfg(), force=True)

        assert result["status"] == "ok"
        sc = read_sidecar(sidecar_path(doc, repo))
        assert sc["status"] == "embedded", (
            f"Expected status='embedded' after successful re-embed, got {sc['status']!r}. "
            f"Bug: lifecycle_updates clobbered _embed_one_file's status."
        )
        assert sc["stale_as_of"] is None, (
            f"Expected stale_as_of=None after successful re-embed, got {sc['stale_as_of']!r}."
        )

    @patch("carta.embed.orchestrator.make_client")
    @patch("carta.embed.orchestrator.ensure_collection")
    @patch("carta.embed.sidecar_updates.mark_sidecar_stale")
    @patch("carta.embed.orchestrator._embed_one_file",
           return_value=(0, {"status": "extraction_failed", "chunk_count": 0}))
    @patch("carta.embed.orchestrator.find_config")
    def test_extraction_failed_status_survives_lifecycle_merge(
            self, mock_fc, mock_embed, mock_mark, mock_ensure, mock_qc, tmp_path):
        """extraction_failed from _embed_one_file must not be overwritten by lifecycle_updates."""
        from carta.embed.orchestrator import run_embed_file
        from carta.embed.induct import sidecar_path, read_sidecar
        repo, doc = self._setup_repo(tmp_path)
        mock_fc.return_value = repo / ".carta" / "config.yaml"

        result = run_embed_file(doc, self._cfg(), force=True)

        assert result["status"] == "ok"
        sc = read_sidecar(sidecar_path(doc, repo))
        assert sc["status"] == "extraction_failed", (
            f"Expected status='extraction_failed' to survive lifecycle merge, got {sc['status']!r}. "
            f"Bug: lifecycle_updates clobbered the extraction_failed status."
        )
        assert sc["stale_as_of"] is None, (
            f"Expected stale_as_of=None even on extraction_failed, got {sc['stale_as_of']!r}."
        )

    @patch("carta.embed.orchestrator.make_client")
    @patch("carta.embed.orchestrator.ensure_collection")
    @patch("carta.embed.sidecar_updates.mark_sidecar_stale")
    @patch("carta.embed.orchestrator.find_config")
    def test_force_reembeds_even_when_hash_unchanged(
            self, mock_fc, mock_mark, mock_ensure, mock_qc, tmp_path):
        """force=True must bypass the hash short-circuit — _embed_one_file called on both runs."""
        from carta.embed.orchestrator import run_embed_file
        repo, doc = self._setup_repo(tmp_path)
        mock_fc.return_value = repo / ".carta" / "config.yaml"
        cfg = self._cfg()

        embed_returns = [
            (3, {"status": "embedded", "chunk_count": 3}),
            (3, {"status": "embedded", "chunk_count": 3}),
        ]
        with patch("carta.embed.orchestrator._embed_one_file",
                   side_effect=embed_returns) as mock_embed:
            # First run: inducts the file (no existing sidecar)
            result1 = run_embed_file(doc, cfg, force=True)
            assert result1["status"] == "ok"
            assert mock_embed.call_count == 1

            # Second run with force=True: same file, same content — must still re-embed
            result2 = run_embed_file(doc, cfg, force=True)
            assert result2["status"] == "ok", (
                f"Expected force=True to re-embed unchanged file, got status={result2['status']!r}. "
                f"Bug: hash short-circuit still fires when force=True."
            )
            assert mock_embed.call_count == 2, (
                f"Expected _embed_one_file called twice (force bypasses hash), "
                f"got {mock_embed.call_count} calls."
            )

    @patch("carta.embed.orchestrator.make_client")
    @patch("carta.embed.orchestrator.ensure_collection")
    @patch("carta.embed.sidecar_updates.mark_sidecar_stale")
    @patch("carta.embed.orchestrator.find_config")
    def test_no_force_hash_unchanged_still_skips(
            self, mock_fc, mock_mark, mock_ensure, mock_qc, tmp_path):
        """Without force, a file whose hash matches the sidecar must be skipped on the second run."""
        from carta.embed.orchestrator import run_embed_file
        repo, doc = self._setup_repo(tmp_path)
        mock_fc.return_value = repo / ".carta" / "config.yaml"
        cfg = self._cfg()

        with patch("carta.embed.orchestrator._embed_one_file",
                   return_value=(3, {"status": "embedded", "chunk_count": 3})) as mock_embed:
            # First run with force=True to seed the sidecar with the current hash
            result1 = run_embed_file(doc, cfg, force=True)
            assert result1["status"] == "ok"
            assert mock_embed.call_count == 1

            # Second run WITHOUT force: hash is unchanged — must skip
            result2 = run_embed_file(doc, cfg, force=False)
            assert result2["status"] == "skipped", (
                f"Expected 'skipped' when force=False and hash unchanged, got {result2['status']!r}."
            )
            # _embed_one_file must NOT have been called again
            assert mock_embed.call_count == 1, (
                f"Expected _embed_one_file NOT called on skip, but call count is {mock_embed.call_count}."
            )


@patch("carta.embed.file_embed.delete_other_points")
@patch("carta.embed.file_embed.upsert_chunks", return_value=1)
@patch("carta.embed.file_embed.chunk_text")
@patch("carta.embed.file_embed.extract_pdf_text_and_classify")
def test_reembed_unions_fresh_classification_with_prior_visual_pending(
        mock_extract, mock_chunk, mock_upsert, mock_delete, tmp_path):
    """A `carta flag`-created force-queue (deep_scan: requested + visual_pending)
    must survive a text re-embed in between flag and drain: _mark_or_collect_
    visual_pages only returns THIS pass's freshly-classified image-heavy pages,
    so merging it in via plain dict overwrite would silently erode pages the
    flag forced that this pass's classifier calls something else (e.g. plain
    text this time around) — instead the fresh queue must be UNIONED with
    whatever was already pending while deep_scan is still "requested"."""
    from carta.embed.file_embed import _embed_one_file
    from carta.embed.induct import write_sidecar
    from carta.embed.visual_queue import VISUAL_PENDING_KEY
    from carta.vision.classifier import PageClass

    repo = tmp_path
    doc = repo / "docs" / "flagged.pdf"
    doc.parent.mkdir(parents=True)
    doc.write_bytes(b"%PDF-1.4 fake")

    src_rel = doc.relative_to(repo)
    write_sidecar(doc, {
        "current_path": str(src_rel),
        "status": "embedded",
        "file_hash": "old-hash",
        "deep_scan": "requested",
        "visual_pending": [1, 2, 3],
        "visual_done": [],
    }, repo)

    # This re-embed classifies only page 2 as image-heavy — pages 1 and 3 were
    # force-queued by the flag but look ordinary (pure-text/structured-text)
    # to this pass's classifier.
    mock_extract.return_value = (
        [{"page": 1, "text": "text one"}, {"page": 2, "text": "text two"},
         {"page": 3, "text": "text three"}],
        [PageClass.PURE_TEXT, PageClass.TEXT_WITH_IMAGES, PageClass.STRUCTURED_TEXT],
    )
    mock_chunk.return_value = [{"chunk_index": 0, "text": "chunk", "page": 1}]

    cfg = {
        "project_name": "test", "qdrant_url": "http://localhost:6333",
        "embed": {"ollama_url": "http://x", "ollama_model": "m",
                  "two_pass_visual": True},
    }
    file_info = {"slug": "flagged", "doc_type": "reference", "generation": 1}
    count, sidecar_updates = _embed_one_file(
        doc, file_info, cfg, MagicMock(), repo, 800, 0.15,
    )

    assert sidecar_updates[VISUAL_PENDING_KEY] == [1, 2, 3]


@patch("carta.embed.file_embed.delete_other_points")
@patch("carta.embed.file_embed.upsert_chunks", return_value=1)
@patch("carta.embed.file_embed.chunk_text")
@patch("carta.embed.file_embed.extract_pdf_text_and_classify")
def test_reembed_without_deep_scan_flag_does_not_union(
        mock_extract, mock_chunk, mock_upsert, mock_delete, tmp_path):
    """Sanity companion: without an active deep_scan flag, a plain re-embed's
    fresh classification is NOT unioned with stale prior visual_pending — the
    union guard must not leak into ordinary (non-flagged) re-embeds."""
    from carta.embed.file_embed import _embed_one_file
    from carta.embed.induct import write_sidecar
    from carta.embed.visual_queue import VISUAL_PENDING_KEY
    from carta.vision.classifier import PageClass

    repo = tmp_path
    doc = repo / "docs" / "plain.pdf"
    doc.parent.mkdir(parents=True)
    doc.write_bytes(b"%PDF-1.4 fake")

    src_rel = doc.relative_to(repo)
    write_sidecar(doc, {
        "current_path": str(src_rel),
        "status": "embedded",
        "file_hash": "old-hash",
        "visual_pending": [1, 2, 3],
        "visual_done": [],
    }, repo)

    mock_extract.return_value = (
        [{"page": 1, "text": "text one"}, {"page": 2, "text": "text two"},
         {"page": 3, "text": "text three"}],
        [PageClass.PURE_TEXT, PageClass.TEXT_WITH_IMAGES, PageClass.STRUCTURED_TEXT],
    )
    mock_chunk.return_value = [{"chunk_index": 0, "text": "chunk", "page": 1}]

    cfg = {
        "project_name": "test", "qdrant_url": "http://localhost:6333",
        "embed": {"ollama_url": "http://x", "ollama_model": "m",
                  "two_pass_visual": True},
    }
    file_info = {"slug": "plain", "doc_type": "reference", "generation": 1}
    count, sidecar_updates = _embed_one_file(
        doc, file_info, cfg, MagicMock(), repo, 800, 0.15,
    )

    assert sidecar_updates[VISUAL_PENDING_KEY] == [2]
