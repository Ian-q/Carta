"""Tests for carta.embed.lifecycle — hash, mtime, and Qdrant lifecycle primitives."""

import os
import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from carta.embed.lifecycle import (
    compute_file_hash,
    needs_rehash,
    mark_sidecar_stale,
    check_stale_alert,
    delete_other_points,
)


class TestComputeFileHash:
    """Test compute_file_hash with different file types."""

    def test_markdown_crlf_lf_same_hash(self):
        """Markdown files with CRLF and LF should produce the same hash (LF-normalized)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            # Create two identical markdown files: one with CRLF, one with LF
            crlf_file = Path(tmpdir) / "crlf.md"
            lf_file = Path(tmpdir) / "lf.md"

            content = "# Title\r\nParagraph\r\nMore text"
            crlf_file.write_bytes(content.encode("utf-8"))

            # Same content but with LF only
            lf_content = "# Title\nParagraph\nMore text"
            lf_file.write_bytes(lf_content.encode("utf-8"))

            # Both should produce the same hash
            hash_crlf = compute_file_hash(crlf_file)
            hash_lf = compute_file_hash(lf_file)

            assert hash_crlf == hash_lf
            assert isinstance(hash_crlf, str)
            assert len(hash_crlf) == 64  # SHA256 hex is 64 chars

    def test_pdf_raw_bytes_not_normalized(self):
        """PDF files should be hashed raw without line-ending normalization."""
        with tempfile.TemporaryDirectory() as tmpdir:
            # Create two "PDF" files (actually binary-like content)
            pdf1 = Path(tmpdir) / "file1.pdf"
            pdf2 = Path(tmpdir) / "file2.pdf"

            # First PDF: raw bytes with CRLF
            pdf1.write_bytes(b"%PDF-1.4\r\nContent")

            # Second PDF: same content but with LF only
            pdf2.write_bytes(b"%PDF-1.4\nContent")

            # Hashes should be DIFFERENT because PDF is not normalized
            hash1 = compute_file_hash(pdf1)
            hash2 = compute_file_hash(pdf2)

            assert hash1 != hash2, "PDF files should NOT have line-endings normalized"
            assert isinstance(hash1, str)
            assert len(hash1) == 64

    def test_unknown_extension_treated_as_markdown(self):
        """Files with unknown extensions should be treated as markdown (LF-normalized)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            txt_file = Path(tmpdir) / "notes.txt"
            md_file = Path(tmpdir) / "notes.md"

            # Same content with CRLF in both
            content = "# Title\r\nContent\r\nMore"
            txt_file.write_bytes(content.encode("utf-8"))
            md_file.write_bytes(content.encode("utf-8"))

            # Both should hash the same (both normalized)
            hash_txt = compute_file_hash(txt_file)
            hash_md = compute_file_hash(md_file)

            assert hash_txt == hash_md, "Unknown extensions should be treated like .md"

    def test_hash_is_lowercase_hex(self):
        """Hash should be returned as lowercase hexadecimal string."""
        with tempfile.TemporaryDirectory() as tmpdir:
            file = Path(tmpdir) / "test.md"
            file.write_text("test content")

            hash_val = compute_file_hash(file)

            assert isinstance(hash_val, str)
            assert len(hash_val) == 64
            assert all(c in "0123456789abcdef" for c in hash_val)

    def test_xlsx_raw_bytes_not_normalized(self):
        """.xlsx is a binary zip — two payloads differing only in CRLF vs LF bytes
        must hash differently (no normalization)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            a = Path(tmpdir) / "a.xlsx"
            b = Path(tmpdir) / "b.xlsx"
            a.write_bytes(b"PK\x03\x04payload\r\nmore")
            b.write_bytes(b"PK\x03\x04payload\nmore")
            assert compute_file_hash(a) != compute_file_hash(b)

    def test_xlsx_uppercase_suffix_also_raw(self):
        """Suffix dispatch is case-insensitive: .XLSX hashes raw too."""
        with tempfile.TemporaryDirectory() as tmpdir:
            a = Path(tmpdir) / "a.XLSX"
            b = Path(tmpdir) / "b.XLSX"
            a.write_bytes(b"PK\x03\x04x\r\n")
            b.write_bytes(b"PK\x03\x04x\n")
            assert compute_file_hash(a) != compute_file_hash(b)

    def test_csv_lf_normalized_like_text(self):
        """.csv is text — CRLF and LF variants of the same content hash identically
        (Windows-checkout line-ending churn must not trigger re-embeds)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            crlf = Path(tmpdir) / "crlf.csv"
            lf = Path(tmpdir) / "lf.csv"
            crlf.write_bytes(b"h1,h2\r\n1,2\r\n")
            lf.write_bytes(b"h1,h2\n1,2\n")
            assert compute_file_hash(crlf) == compute_file_hash(lf)

    def test_md_digest_pinned_across_refactor(self):
        """The binary-suffix refactor must not change any existing markdown digest
        (sidecar hash compatibility — zero-regression constraint)."""
        import hashlib
        with tempfile.TemporaryDirectory() as tmpdir:
            f = Path(tmpdir) / "doc.md"
            f.write_bytes(b"# T\r\nbody")
            expected = hashlib.sha256(b"# T\nbody").hexdigest()
            assert compute_file_hash(f) == expected


class TestNeedsRehash:
    """Test needs_rehash mtime fast-path logic."""

    def test_needs_rehash_missing_file_mtime_key(self):
        """If sidecar has no 'file_mtime' key, should return True."""
        sidecar = {"doc_slug": "test"}  # Missing file_mtime
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "test.md"
            file_path.write_text("content")

            result = needs_rehash(file_path, sidecar)

            assert result is True

    def test_needs_rehash_mtime_matches(self):
        """If sidecar file_mtime matches actual mtime, should return False."""
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "test.md"
            file_path.write_text("content")

            # Get the actual mtime
            actual_mtime = os.path.getmtime(file_path)

            sidecar = {"file_mtime": actual_mtime}

            result = needs_rehash(file_path, sidecar)

            assert result is False

    def test_needs_rehash_mtime_differs(self):
        """If sidecar file_mtime differs from actual mtime, should return True."""
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "test.md"
            file_path.write_text("content")

            # Use a fake/old mtime
            old_mtime = 1000000.0

            sidecar = {"file_mtime": old_mtime}

            result = needs_rehash(file_path, sidecar)

            assert result is True


class TestMarkSidecarStale:
    """Test mark_sidecar_stale Qdrant lifecycle function."""

    def test_mark_sidecar_stale_matches_file_path(self):
        """A source path calls client.set_payload with a file_path filter."""
        mock_client = MagicMock()
        collection_name = "test_doc"
        rel_path = "docs/a.md"
        now = datetime.utcnow()

        mark_sidecar_stale(mock_client, collection_name, rel_path, now)

        mock_client.set_payload.assert_called_once()
        call_args = mock_client.set_payload.call_args
        assert call_args[1]["collection_name"] == collection_name
        assert call_args[1]["payload"]["status"] == "stale"
        assert call_args[1]["payload"]["stale_as_of"] == now.isoformat()
        [cond] = call_args[1]["points"].must
        assert (cond.key, cond.match.value) == ("file_path", rel_path)

    def test_mark_sidecar_stale_empty_id(self):
        """An empty path should NOT call set_payload."""
        mock_client = MagicMock()
        collection_name = "test_doc"
        rel_path = ""
        now = datetime.utcnow()

        mark_sidecar_stale(mock_client, collection_name, rel_path, now)

        mock_client.set_payload.assert_not_called()

    def test_mark_sidecar_stale_none_id(self):
        """A None path should NOT call set_payload."""
        mock_client = MagicMock()
        collection_name = "test_doc"
        rel_path = None
        now = datetime.utcnow()

        mark_sidecar_stale(mock_client, collection_name, rel_path, now)

        mock_client.set_payload.assert_not_called()


class TestCheckStaleAlert:
    """Test check_stale_alert function."""

    def test_zero_total_returns_none(self):
        """total_count == 0 should return None."""
        result = check_stale_alert(0, 0, 0.30)
        assert result is None

    def test_below_threshold_returns_none(self):
        """stale_count / total_count below threshold should return None."""
        result = check_stale_alert(0, 10, 0.30)
        assert result is None

        result = check_stale_alert(2, 10, 0.30)  # 20% < 30%
        assert result is None

    def test_at_or_above_threshold_returns_warning(self):
        """stale_count / total_count at or above threshold should return warning string."""
        result = check_stale_alert(3, 10, 0.30)  # 30% >= 30%
        assert result is not None
        assert isinstance(result, str)
        assert "30%" in result or "3 out of 10" in result.lower()
        assert "carta embed --force-stale" in result

    def test_above_threshold_returns_warning(self):
        """Higher stale percentage should return warning."""
        result = check_stale_alert(5, 10, 0.30)  # 50% >= 30%
        assert result is not None
        assert isinstance(result, str)
        assert "carta embed --force-stale" in result


class TestDeleteOtherPoints:
    def test_deletes_by_file_path_excluding_keep_ids(self):
        """Filter: must file_path match; must_not HasIdCondition with keep list."""
        from qdrant_client.models import HasIdCondition
        client = MagicMock()
        keep_ids = ["id-a", "id-b"]
        delete_other_points(client, "proj_doc", "docs/ci/README.md", keep_ids=keep_ids)

        client.delete.assert_called_once()
        kwargs = client.delete.call_args.kwargs
        assert kwargs["collection_name"] == "proj_doc"
        sel = kwargs["points_selector"]
        # must: file_path == docs/ci/README.md
        assert sel.must[0].key == "file_path"
        assert sel.must[0].match.value == "docs/ci/README.md"
        # must_not: HasIdCondition with our keep_ids
        assert len(sel.must_not) == 1
        assert isinstance(sel.must_not[0], HasIdCondition)
        assert sel.must_not[0].has_id == keep_ids

    def test_swallows_qdrant_errors(self):
        """Cleanup is best-effort: a delete failure must not fail the embed."""
        client = MagicMock()
        client.delete.side_effect = RuntimeError("boom")
        delete_other_points(client, "proj_doc", "x.md", keep_ids=["id-x"])  # no raise

    def test_empty_keep_ids_still_calls_delete(self):
        """Edge case: if keep_ids is empty, delete is still called (purges all points)."""
        client = MagicMock()
        delete_other_points(client, "proj_doc", "x.md", keep_ids=[])
        client.delete.assert_called_once()

    def test_retries_transient_delete_error(self):
        """A transient delete failure must be retried — else old-generation points
        survive and resurface in search until `carta embed --repair` (audit CA-14)."""
        client = MagicMock()
        calls = {"n": 0}

        def flaky(**kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("transient 503")
            return None

        client.delete.side_effect = flaky
        delete_other_points(client, "proj_doc", "x.md", keep_ids=["id-x"])  # no raise
        assert calls["n"] >= 2

    def test_retry_backs_off_between_attempts(self):
        """Retries must space out — three attempts fired within microseconds don't
        survive a real transient blip (a server still restarting, a 200ms reset)."""
        from unittest.mock import patch
        client = MagicMock()
        client.delete.side_effect = [RuntimeError("transient"), None]
        with patch("carta.embed.lifecycle.time.sleep") as sleep:
            delete_other_points(client, "proj_doc", "x.md", keep_ids=["id-x"])
        assert sleep.called, "expected a backoff sleep between delete retries"
