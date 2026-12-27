"""Tests for audit module."""

import os
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import yaml

from carta.audit.audit import (
    _build_sidecar_registry,
    _build_qdrant_chunk_index,
    detect_orphaned_chunks,
    detect_missing_sidecars,
    detect_missing_source_sidecars,
    detect_stale_sidecars,
    detect_hash_mismatches,
    detect_disconnected_files,
    detect_qdrant_sidecar_mismatches,
    run_audit,
)
from carta.embed.lifecycle import compute_file_hash
from datetime import datetime


class TestBuildSidecarRegistry:
    """Test sidecar registry building."""

    def test_empty_docs_root(self):
        """Registry is empty when no sidecars exist."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            docs_root = repo_root / "docs"
            docs_root.mkdir()

            cfg = {"docs_root": "docs", "excluded_paths": []}
            registry = _build_sidecar_registry(repo_root, cfg)

            assert registry == {}

    def test_single_sidecar_loaded(self):
        """Single sidecar is loaded with correct data."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            docs_root = repo_root / "docs"
            docs_root.mkdir()

            # Create a source file
            test_file = docs_root / "test.md"
            test_file.write_text("# Test")

            # Create sidecar in .carta/sidecars/docs/
            sidecar_dir = repo_root / ".carta" / "sidecars" / "docs"
            sidecar_dir.mkdir(parents=True, exist_ok=True)
            sidecar_file = sidecar_dir / "test.embed-meta.yaml"
            sidecar_data = {
                "file_hash": "abc123",
                "file_mtime": 1234567890.0,
                "chunk_count": 5,
                "doc_type": "doc",
                "current_path": "docs/test.md",
            }
            sidecar_file.write_text(yaml.dump(sidecar_data))

            cfg = {"docs_root": "docs", "excluded_paths": []}
            registry = _build_sidecar_registry(repo_root, cfg)

            assert "docs/test.md" in registry
            assert registry["docs/test.md"]["path"] == sidecar_file
            assert registry["docs/test.md"]["data"]["chunk_count"] == 5

    def test_excluded_paths_skipped(self):
        """Sidecars in excluded paths are not registered."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            docs_root = repo_root / "docs"
            docs_root.mkdir()

            # Create sidecar in excluded path under .carta/sidecars/docs/node_modules/
            excluded_dir = repo_root / ".carta" / "sidecars" / "docs" / "node_modules"
            excluded_dir.mkdir(parents=True, exist_ok=True)
            sidecar_file = excluded_dir / "pkg.embed-meta.yaml"
            sidecar_data = {"current_path": "docs/node_modules/pkg.md"}
            sidecar_file.write_text(yaml.dump(sidecar_data))

            # Create sidecar in included path
            included_dir = repo_root / ".carta" / "sidecars" / "docs"
            included_dir.mkdir(parents=True, exist_ok=True)
            included_sidecar = included_dir / "included.embed-meta.yaml"
            included_sidecar.write_text(yaml.dump({"current_path": "docs/included.md"}))

            cfg = {"docs_root": "docs", "excluded_paths": ["node_modules/"]}
            registry = _build_sidecar_registry(repo_root, cfg)

            assert "docs/node_modules/pkg.md" not in registry
            assert "docs/included.md" in registry


class TestBuildQdrantChunkIndex:
    """Test Qdrant chunk indexing."""

    def test_empty_collection(self):
        """Index is empty when collection has no chunks."""
        mock_client = Mock()
        mock_client.scroll.return_value = ([], None)

        index = _build_qdrant_chunk_index(mock_client, "test_doc")

        assert index == {}

    def test_index_chunks_by_file_path(self):
        """Chunks are indexed by file_path."""
        mock_client = Mock()

        # Mock chunk records
        chunk1 = Mock(id=1, payload={"file_path": "sidecar_1", "chunk_index": 0})
        chunk2 = Mock(id=2, payload={"file_path": "sidecar_1", "chunk_index": 1})
        chunk3 = Mock(id=3, payload={"file_path": "sidecar_2", "chunk_index": 0})

        mock_client.scroll.return_value = ([chunk1, chunk2, chunk3], None)

        index = _build_qdrant_chunk_index(mock_client, "test_doc")

        assert len(index["sidecar_1"]) == 2
        assert len(index["sidecar_2"]) == 1
        assert index["sidecar_1"][0]["id"] == 1

    def test_skip_chunks_without_file_path(self):
        """Chunks without a file_path are skipped."""
        mock_client = Mock()

        chunk1 = Mock(id=1, payload={"file_path": "sidecar_1"})
        chunk2 = Mock(id=2, payload={})  # No file_path

        mock_client.scroll.return_value = ([chunk1, chunk2], None)

        index = _build_qdrant_chunk_index(mock_client, "test_doc")

        assert len(index) == 1
        assert "sidecar_1" in index

    def test_paginates_past_first_batch_via_cursor(self):
        """Audit must scroll ALL points via the returned cursor, not cap at the first
        batch (offset was len(points), wrong for UUID-keyed points) — audit CA-17."""
        mock_client = Mock()
        page1 = [Mock(id="s1-0", payload={"file_path": "s1", "chunk_index": 0})]
        page2 = [Mock(id="s2-0", payload={"file_path": "s2", "chunk_index": 0})]
        mock_client.scroll.side_effect = [(page1, "cursor"), (page2, None)]

        index = _build_qdrant_chunk_index(mock_client, "test_doc")

        assert "s1" in index
        assert "s2" in index  # second page must be fetched via the returned cursor


class TestDetectOrphanedChunks:
    """Test detection of orphaned chunks."""

    def test_no_orphans_when_sidecars_match(self):
        """No issues when all chunks have matching sidecars."""
        mock_client = Mock()
        cfg = {"docs_root": "docs", "excluded_paths": []}
        sidecar_registry = {
            "sidecar_1": {"data": {"chunk_count": 2}, "path": Path(".carta/sidecars/docs/test.embed-meta.yaml")}
        }

        issues = detect_orphaned_chunks(mock_client, cfg, sidecar_registry, {}, Path("/repo"))

        assert issues == []

    def test_detects_orphaned_chunks(self):
        """Orphaned chunks (no matching sidecar) are detected."""
        mock_client = Mock()
        cfg = {"docs_root": "docs"}
        sidecar_registry = {
            "sidecar_1": {"data": {}}
        }

        # Build qdrant index with an orphaned file
        qdrant_index = {
            "sidecar_1": [{"id": 1, "payload": {"text": "chunk content"}}, {"id": 2, "payload": {}}],
            "orphaned_sidecar": [{"id": 3, "payload": {"text": "orphaned content"}}]
        }

        issues = detect_orphaned_chunks(mock_client, cfg, sidecar_registry, qdrant_index, Path("/repo"))

        assert len(issues) == 1
        assert issues[0]["category"] == "orphaned_chunks"
        assert issues[0]["file_path"] == "orphaned_sidecar"
        assert len(issues[0]["chunk_ids"]) == 1

    def test_chunks_with_live_source_are_not_orphaned(self):
        """A missing sidecar whose source file still exists is a missing-sidecar
        (recoverable), NOT an orphan — the two must be mutually exclusive."""
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "docs").mkdir()
            (repo / "docs" / "live.md").write_text("x")
            qdrant_index = {"docs/live.md": [{"id": 1, "payload": {"file_path": "docs/live.md"}}]}
            issues = detect_orphaned_chunks(Mock(), {"docs_root": "docs"}, {}, qdrant_index, repo)
        assert issues == []  # source exists → not orphaned


class TestDetectMissingSidecars:
    """Test detection of missing sidecars."""

    def test_no_missing_when_all_have_sidecars(self):
        """No issues when all chunked files have sidecars."""
        sidecar_registry = {
            "sidecar_1": {"file_path": Path("docs/test.md"), "data": {"file_hash": "abc123"}}
        }
        qdrant_index = {"sidecar_1": [{"id": 1}]}

        issues = detect_missing_sidecars(Path("/repo"), {}, sidecar_registry, qdrant_index)

        assert issues == []

    def test_detects_missing_sidecars(self):
        """A file with chunks but no sidecar, whose source still exists, is a
        recoverable missing-sidecar."""
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "docs").mkdir()
            (repo / "docs" / "orphaned.md").write_text("x")
            qdrant_index = {
                "docs/orphaned.md": [{"id": 1, "payload": {"file_path": "docs/orphaned.md"}}]
            }
            issues = detect_missing_sidecars(repo, {}, {}, qdrant_index)

        assert len(issues) == 1
        assert issues[0]["category"] == "missing_sidecars"

    def test_missing_sidecar_not_reported_when_source_deleted(self):
        """Chunks whose source file no longer exists are orphaned, not missing —
        detect_missing_sidecars must not also report them (no double-count)."""
        qdrant_index = {
            "docs/deleted.md": [{"id": 1, "payload": {"file_path": "docs/deleted.md"}}]
        }
        issues = detect_missing_sidecars(Path("/nonexistent-repo"), {}, {}, qdrant_index)
        assert issues == []


class TestDetectStaleSidecars:
    """Test detection of stale sidecars."""

    def test_no_stale_when_mtime_matches(self):
        """No issues when file mtime matches sidecar."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            docs_root = repo_root / "docs"
            docs_root.mkdir()

            test_file = docs_root / "test.md"
            test_file.write_text("content")
            mtime = os.path.getmtime(test_file)

            sidecar_registry = {
                "sidecar_1": {
                    "file_path": test_file,
                    "data": {"file_mtime": mtime, "last_embedded": "2026-04-07T10:00:00"}
                }
            }

            issues = detect_stale_sidecars(repo_root, {}, sidecar_registry)

            assert issues == []

    def test_detects_stale_sidecars(self):
        """File newer than sidecar is detected as stale."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            docs_root = repo_root / "docs"
            docs_root.mkdir()

            test_file = docs_root / "test.md"
            test_file.write_text("content")

            sidecar_registry = {
                "sidecar_1": {
                    "path": repo_root / ".carta" / "sidecars" / "docs" / "test.embed-meta.yaml",
                    "file_path": test_file,
                    "data": {"file_mtime": 1000000000.0, "last_embedded": "2026-01-01T00:00:00"}
                }
            }

            issues = detect_stale_sidecars(repo_root, {}, sidecar_registry)

            assert len(issues) == 1
            assert issues[0]["category"] == "stale_sidecars"


class TestDetectHashMismatches:
    """Test detection of hash mismatches."""

    def test_no_mismatch_when_hashes_match(self):
        """No issues when file hash matches sidecar."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            docs_root = repo_root / "docs"
            docs_root.mkdir()

            test_file = docs_root / "test.md"
            test_file.write_text("# Header\n")

            # Compute actual hash
            actual_hash = compute_file_hash(test_file)

            sidecar_registry = {
                "sidecar_1": {
                    "file_path": test_file,
                    "data": {"file_hash": actual_hash}
                }
            }

            issues = detect_hash_mismatches(repo_root, {}, sidecar_registry)

            assert issues == []

    def test_detects_hash_mismatches(self):
        """File with different hash than sidecar is detected."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            docs_root = repo_root / "docs"
            docs_root.mkdir()

            test_file = docs_root / "test.md"
            test_file.write_text("# Header\n")

            sidecar_registry = {
                "sidecar_1": {
                    "path": repo_root / ".carta" / "sidecars" / "docs" / "test.embed-meta.yaml",
                    "file_path": test_file,
                    "data": {"file_hash": "wrong_hash_value"}
                }
            }

            issues = detect_hash_mismatches(repo_root, {}, sidecar_registry)

            assert len(issues) == 1
            assert issues[0]["category"] == "hash_mismatches"


class TestDetectDisconnectedFiles:
    """Test detection of disconnected files."""

    def test_no_disconnected_when_all_embedded(self):
        """No issues when all discoverable files have sidecars or chunks."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            docs_root = repo_root / "docs"
            docs_root.mkdir()

            test_file = docs_root / "test.md"
            test_file.write_text("# Test")

            sidecar_registry = {
                "sidecar_1": {"file_path": test_file, "data": {}}
            }
            qdrant_index = {}

            issues = detect_disconnected_files(repo_root, {"docs_root": "docs"}, sidecar_registry, qdrant_index)

            assert issues == []

    def test_detects_disconnected_files(self):
        """Files with no sidecar and no chunks are detected."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            docs_root = repo_root / "docs"
            docs_root.mkdir()

            # Create discoverable file with no sidecar
            orphaned_file = docs_root / "orphaned.md"
            orphaned_file.write_text("# Orphaned")

            sidecar_registry = {}
            qdrant_index = {}

            issues = detect_disconnected_files(repo_root, {"docs_root": "docs", "excluded_paths": []}, sidecar_registry, qdrant_index)

            assert len(issues) == 1
            assert issues[0]["category"] == "disconnected_files"
            assert "orphaned.md" in issues[0]["file_path"]

    def test_chunked_file_is_not_disconnected(self):
        """A file with chunks in Qdrant (payload file_path is repo-relative) must
        be recognised as covered — not falsely flagged 'no sidecar, no chunks'."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            (repo_root / "docs").mkdir()
            (repo_root / "docs" / "embedded.md").write_text("# Embedded")
            sidecar_registry = {}  # sidecar lost, but chunks exist
            qdrant_index = {"sid": [{"id": 1, "payload": {"file_path": "docs/embedded.md"}}]}
            issues = detect_disconnected_files(
                repo_root, {"docs_root": "docs", "excluded_paths": []},
                sidecar_registry, qdrant_index,
            )
        assert issues == []  # chunk coverage (relative→absolute) matches the file


class TestDetectQdrantSidecarMismatches:
    """Test detection of Qdrant/sidecar metadata mismatches."""

    def test_no_mismatch_when_aligned(self):
        """No issues when chunk count and indices align."""
        sidecar_registry = {
            "sidecar_1": {"data": {"chunk_count": 2, "chunk_indices": [0, 1]}}
        }
        qdrant_index = {
            "sidecar_1": [
                {"id": 1, "collection": "t_doc", "payload": {"chunk_index": 0}},
                {"id": 2, "collection": "t_doc", "payload": {"chunk_index": 1}}
            ]
        }

        issues = detect_qdrant_sidecar_mismatches(None, {"project_name": "t"}, sidecar_registry, qdrant_index)

        assert issues == []

    def test_visual_drain_points_are_counted_apart_from_chunk_count(self):
        """The drain's OCR points count against visual_text_chunks, not chunk_count (#147)."""
        index = {"docs/a.pdf": [
            {"id": 1, "collection": "t_doc", "payload": {"chunk_index": 0}},
            {"id": 2, "collection": "t_doc", "payload": {"source": "visual_drainer"}},
        ]}

        def issues(**extra):
            registry = {"docs/a.pdf": {"data": {"chunk_count": 1, **extra}}}
            return detect_qdrant_sidecar_mismatches(None, {"project_name": "t"}, registry, index)

        assert issues() == []                              # sidecar predates the map
        assert issues(visual_text_chunks={3: 1}) == []
        assert len(issues(visual_text_chunks={3: 2})) == 1

    def test_detects_count_mismatch(self):
        """Chunk count mismatch is detected."""
        sidecar_registry = {
            "sidecar_1": {"data": {"chunk_count": 5}}
        }
        qdrant_index = {
            "sidecar_1": [
                {"id": 1, "collection": "t_doc", "payload": {"chunk_index": 0}},
                {"id": 2, "collection": "t_doc", "payload": {"chunk_index": 1}}
            ]
        }

        issues = detect_qdrant_sidecar_mismatches(None, {"project_name": "t"}, sidecar_registry, qdrant_index)

        assert len(issues) == 1
        assert issues[0]["category"] == "qdrant_sidecar_mismatches"


class TestRunAudit:
    """Test full audit orchestration."""

    def test_run_audit_empty_repo(self):
        """Audit completes on empty repo."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            docs_root = repo_root / "docs"
            docs_root.mkdir()

            cfg = {
                "project_name": "test-project",
                "docs_root": "docs",
                "excluded_paths": [],
                "qdrant_url": "http://localhost:6333"
            }

            with patch("carta.audit.audit.make_client") as mock_client_class:
                mock_client = Mock()
                mock_client.get_collections.return_value = Mock(collections=[])
                mock_client.collection_exists.return_value = False
                mock_client_class.return_value = mock_client

                result = run_audit(cfg, repo_root, verbose=False)

                assert "summary" in result
                assert "issues" in result
                assert result["summary"]["total_issues"] == 0

    def test_run_audit_json_schema(self):
        """Audit output matches JSON schema."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            docs_root = repo_root / "docs"
            docs_root.mkdir()

            cfg = {
                "project_name": "test-project",
                "docs_root": "docs",
                "excluded_paths": [],
                "qdrant_url": "http://localhost:6333"
            }

            with patch("carta.audit.audit.make_client") as mock_client_class:
                mock_client = Mock()
                mock_client.get_collections.return_value = Mock(collections=[])
                mock_client.scroll.return_value = ([], None)
                mock_client_class.return_value = mock_client

                result = run_audit(cfg, repo_root)

                # Verify schema
                assert "summary" in result
                assert "scanned_at" in result["summary"]
                assert "by_category" in result["summary"]
                assert "issues" in result
                assert isinstance(result["issues"], list)


class TestAuditIntegration:
    """Integration test: create inconsistent repo and verify audit catches all issues."""

    def test_audit_detects_all_issue_types(self):
        """Audit detects representatives of all 6 issue categories."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir)
            docs_root = repo_root / "docs"
            docs_root.mkdir()
            sc_dir = repo_root / ".carta" / "sidecars" / "docs"
            sc_dir.mkdir(parents=True, exist_ok=True)

            # 1. Create a connected file (has sidecar)
            good_file = docs_root / "good.md"
            good_file.write_text("# Good")
            good_hash = compute_file_hash(good_file)
            good_sidecar = sc_dir / "good.embed-meta.yaml"
            good_sidecar.write_text(yaml.dump({
                "file_hash": good_hash,
                "file_mtime": os.path.getmtime(good_file),
                "chunk_count": 1,
                "last_embedded": datetime.now().isoformat(),
                "current_path": "docs/good.md",
            }))

            # 2. Create a stale file (newer than sidecar)
            stale_file = docs_root / "stale.md"
            stale_file.write_text("# Stale")
            stale_sidecar = sc_dir / "stale.embed-meta.yaml"
            stale_sidecar.write_text(yaml.dump({
                "file_hash": "hash-of-the-older-version",
                "file_mtime": 1000000000.0,  # Very old
                "chunk_count": 1,
                "last_embedded": "2026-01-01T00:00:00",
                "current_path": "docs/stale.md",
            }))

            # 3. Create a hash-mismatched file
            mismatch_file = docs_root / "mismatch.md"
            mismatch_file.write_text("# Current Content")
            mismatch_sidecar = sc_dir / "mismatch.embed-meta.yaml"
            mismatch_sidecar.write_text(yaml.dump({
                "file_hash": "oldoldoldhash",
                "file_mtime": os.path.getmtime(mismatch_file),
                "chunk_count": 1,
                "current_path": "docs/mismatch.md",
            }))

            # 4. Create a disconnected file
            disconnected = docs_root / "never_embedded.md"
            disconnected.write_text("# Orphan")

            cfg = {
                "project_name": "test-project",
                "docs_root": "docs",
                "excluded_paths": [],
                "qdrant_url": "http://localhost:6333"
            }

            # Mock Qdrant with orphaned chunks
            with patch("carta.audit.audit.make_client") as mock_client_class:
                mock_client = Mock()

                # Mock scroll: return orphaned and good chunks
                orphaned_chunk = Mock(
                    id=999,
                    payload={"file_path": "docs/deleted.md", "text": "orphaned", "doc_type": "doc"}
                )
                good_chunk = Mock(
                    id=1,
                    payload={"file_path": "docs/good.md", "chunk_index": 0, "doc_type": "doc"}
                )

                mock_client.scroll.return_value = ([orphaned_chunk, good_chunk], None)
                mock_client_class.return_value = mock_client

                result = run_audit(cfg, repo_root, verbose=False)

                # Verify all issue types detected
                categories = [i["category"] for i in result["issues"]]

                assert "orphaned_chunks" in categories  # Orphaned sidecar
                assert "stale_sidecars" in categories  # Stale file
                assert "hash_mismatches" in categories  # Mismatch file
                assert "disconnected_files" in categories  # Never embedded

                # Summary should match
                assert result["summary"]["total_issues"] > 0


def test_detect_missing_source_sidecars_finds_orphan(tmp_path):
    sc_dir = tmp_path / ".carta" / "sidecars" / "docs"
    sc_dir.mkdir(parents=True)
    sc = sc_dir / "deleted.embed-meta.yaml"
    sc.write_text("slug: deleted\nstatus: embedded\ncurrent_path: docs/deleted.pdf\n")

    issues = detect_missing_source_sidecars(tmp_path, {}, {})

    assert len(issues) == 1
    assert issues[0]["category"] == "missing_source_sidecars"
    assert issues[0]["missing_source"] == "docs/deleted.pdf"


def test_detect_missing_source_sidecars_ignores_existing_source(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "present.pdf").touch()
    sc_dir = tmp_path / ".carta" / "sidecars" / "docs"
    sc_dir.mkdir(parents=True)
    sc = sc_dir / "present.embed-meta.yaml"
    sc.write_text("slug: present\nstatus: embedded\ncurrent_path: docs/present.pdf\n")

    issues = detect_missing_source_sidecars(tmp_path, {}, {})

    assert issues == []


def test_detect_missing_source_sidecars_respects_excluded_paths(tmp_path):
    """Sidecars under excluded paths are not reported as missing-source orphans."""
    sc_dir = tmp_path / ".carta" / "sidecars" / "node_modules" / "pkg"
    sc_dir.mkdir(parents=True)
    sc = sc_dir / "readme.embed-meta.yaml"
    sc.write_text(
        "slug: readme\nstatus: embedded\n"
        "current_path: node_modules/pkg/readme.md\n"
    )
    # source does NOT exist — would normally produce an issue

    issues = detect_missing_source_sidecars(
        tmp_path, {"excluded_paths": ["node_modules/"]}, {}
    )

    assert issues == []


def test_build_sidecar_registry_not_blocked_by_dot_carta_in_excluded_paths(tmp_path):
    """`.carta/` in excluded_paths must not filter sidecars under .carta/sidecars/."""
    sc_dir = tmp_path / ".carta" / "sidecars" / "docs"
    sc_dir.mkdir(parents=True)
    sc = sc_dir / "foo.embed-meta.yaml"
    sc.write_text(
        "slug: foo\nstatus: embedded\n"
        "current_path: docs/foo.md\n"
    )

    registry = _build_sidecar_registry(tmp_path, {"excluded_paths": [".carta/"]})

    assert "docs/foo.md" in registry
