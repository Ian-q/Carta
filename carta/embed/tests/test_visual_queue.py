from carta.embed.visual_queue import (
    add_pending_pages, move_to_done, queue_summary, format_summary_line,
    VISUAL_PENDING_KEY, VISUAL_DONE_KEY,
)


def test_pipeline_imports_queue_summary_and_format_summary_line():
    """Confirm run_embed imports and uses queue_summary + format_summary_line from carta.embed.visual_queue."""
    import inspect
    import carta.embed.orchestrator

    # Both names must be importable from the module (live references, not just names in source)
    assert callable(carta.embed.orchestrator.queue_summary), "queue_summary not imported into the orchestrator"
    assert callable(carta.embed.orchestrator.format_summary_line), "format_summary_line not imported into the orchestrator"

    # run_embed must reference queue_summary somewhere in its source
    source = inspect.getsource(carta.embed.orchestrator.run_embed)
    assert "queue_summary" in source
    assert "format_summary_line" in source
    assert "visual_queue" in source


def test_add_pending_pages_dedupes_and_sorts():
    sc = {}
    add_pending_pages(sc, [3, 1, 1])
    assert sc[VISUAL_PENDING_KEY] == [1, 3]
    add_pending_pages(sc, [2, 3])
    assert sc[VISUAL_PENDING_KEY] == [1, 2, 3]


def test_add_pending_pages_excludes_already_done():
    sc = {VISUAL_DONE_KEY: [2]}
    add_pending_pages(sc, [1, 2, 3])
    assert sc[VISUAL_PENDING_KEY] == [1, 3]  # 2 already done, not re-queued


def test_move_to_done_transfers_page():
    sc = {VISUAL_PENDING_KEY: [1, 2, 3], VISUAL_DONE_KEY: []}
    move_to_done(sc, 2)
    assert sc[VISUAL_PENDING_KEY] == [1, 3]
    assert sc[VISUAL_DONE_KEY] == [2]
    move_to_done(sc, 2)  # idempotent
    assert sc[VISUAL_PENDING_KEY] == [1, 3]
    assert sc[VISUAL_DONE_KEY] == [2]


def test_queue_summary_counts_files_and_pages():
    sidecars = [
        {VISUAL_PENDING_KEY: [1, 2]},
        {VISUAL_PENDING_KEY: [5]},
        {VISUAL_PENDING_KEY: []},
        {},
    ]
    assert queue_summary(sidecars) == {"files": 2, "pages": 3}


def test_format_summary_line():
    assert format_summary_line({"files": 18, "pages": 42}) == (
        "Visual queue: 42 page(s) across 18 file(s) await visual embedding. "
        "Run `carta embed --visual` to process them."
    )
    assert format_summary_line({"files": 0, "pages": 0}) == ""


def test_requeue_failed_pages_moves_them_from_done_to_pending():
    from carta.embed.visual_queue import requeue_failed_pages, VISUAL_FAILED_KEY
    sc = {"visual_pending": [5], "visual_done": [1, 2, 3],
          VISUAL_FAILED_KEY: {2: [{"model": "m", "image_index": 0, "error": "x"}]}}
    assert requeue_failed_pages(sc) == [2]
    assert sc["visual_pending"] == [2, 5]
    assert sc["visual_done"] == [1, 3]
    assert requeue_failed_pages({"visual_done": [1]}) == []
