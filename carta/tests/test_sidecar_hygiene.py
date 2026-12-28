"""Sidecar hygiene: the legacy migration must not raid git worktrees, induction
honours exclusions, and every sidecar reader ignores nested junk copies.

Fictional fixture throughout: a repo ``acme`` with a git worktree at
``.worktrees/feature-x`` that carries its own tracked ``.carta/sidecars/``.
"""
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

import carta.embed.discovery
import carta.embed.orchestrator
import carta.embed.sidecar_updates
import carta.embed.visual_drain
from carta.embed.sidecar_updates import migrate_sidecars


SC = ".embed-meta.yaml"


def _write(path: Path, text: str = "x\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _sidecar(path: Path, **data) -> Path:
    return _write(path, yaml.safe_dump(data))


@pytest.fixture
def repo(tmp_path):
    """A main checkout with one canonical sidecar and a worktree beside it."""
    root = tmp_path / "acme"
    (root / ".git").mkdir(parents=True)
    _write(root / "docs" / "a.md", "# A\n")
    _sidecar(root / ".carta" / "sidecars" / "docs" / f"a{SC}",
             slug="a", sidecar_id="sid-a", status="embedded", current_path="docs/a.md",
             visual_pending=[])
    wt = root / ".worktrees" / "feature-x"
    _write(wt / ".git", "gitdir: ../../.git/worktrees/feature-x\n")
    _write(wt / "docs" / "a.md", "# A\n")
    _sidecar(wt / ".carta" / "sidecars" / "docs" / f"a{SC}",
             slug="a", sidecar_id="sid-a", status="embedded", current_path="docs/a.md")
    return root


def _plant_nested_junk(root: Path, **overrides) -> Path:
    data = dict(slug="a", sidecar_id="sid-a", status="pending", current_path="docs/a.md",
                visual_pending=[1, 2], indexed_at="2099-01-01T00:00:00Z")
    data.update(overrides)
    return _sidecar(root / ".carta" / "sidecars" / ".worktrees" / "feature-x" / ".carta"
                    / "sidecars" / "docs" / f"a{SC}", **data)


def _plant_lock_junk(root: Path) -> Path:
    return _sidecar(root / ".carta" / "sidecars" / "docs" / f"~$book.xlsx{SC}",
                    slug="book", sidecar_id="sid-lock", status="pending",
                    current_path="docs/~$book.xlsx", visual_pending=[3])


# ---------------------------------------------------------------------------
# migrate_sidecars: only genuine legacy colocated sidecars
# ---------------------------------------------------------------------------

class TestMigrateIsFenced:
    def test_skips_git_worktree(self, repo):
        wt_sc = repo / ".worktrees" / "feature-x" / ".carta" / "sidecars" / "docs" / f"a{SC}"
        assert migrate_sidecars(repo) == 0
        assert wt_sc.exists()
        assert not (repo / ".carta" / "sidecars" / ".worktrees").exists()

    def test_skips_worktree_even_without_excluded_paths(self, repo):
        """`.worktrees/` is pruned by name, whatever the config says."""
        assert migrate_sidecars(repo, cfg={"excluded_paths": []}) == 0
        assert not (repo / ".carta" / "sidecars" / ".worktrees").exists()

    def test_skips_claude_worktrees(self, repo):
        wt = repo / ".claude" / "worktrees" / "agent-1"
        _write(wt / "docs" / "b.md")
        sc = _sidecar(wt / "docs" / f"b{SC}", slug="b")
        assert migrate_sidecars(repo) == 0
        assert sc.exists()
        assert not (repo / ".carta" / "sidecars" / ".claude").exists()

    def test_skips_nested_carta_dir_without_git(self, repo):
        sub = repo / "sub"
        _write(sub / "docs" / "c.md")
        sc = _sidecar(sub / ".carta" / "sidecars" / "docs" / f"c{SC}", slug="c")
        assert migrate_sidecars(repo) == 0
        assert sc.exists()

    def test_skips_nested_repo_root(self, repo):
        """A directory holding a `.git` dir (submodule / vendored repo) is its own world."""
        vendor = repo / "vendor-a"
        (vendor / ".git").mkdir(parents=True)
        _write(vendor / "docs" / "d.md")
        sc = _sidecar(vendor / "docs" / f"d{SC}", slug="d")
        assert migrate_sidecars(repo) == 0
        assert sc.exists()

    def test_skips_node_modules(self, repo):
        _write(repo / "node_modules" / "pkg" / "e.md")
        sc = _sidecar(repo / "node_modules" / "pkg" / f"e{SC}", slug="e")
        assert migrate_sidecars(repo) == 0
        assert sc.exists()

    def test_honours_excluded_paths(self, repo):
        _write(repo / "drafts" / "f.md")
        sc = _sidecar(repo / "drafts" / f"f{SC}", slug="f")
        assert migrate_sidecars(repo, cfg={"excluded_paths": ["drafts/"]}) == 0
        assert sc.exists()

    def test_requires_sibling_source(self, repo):
        stray = _sidecar(repo / "docs" / f"ghost{SC}", slug="ghost")
        assert migrate_sidecars(repo) == 0
        assert stray.exists()

    def test_never_deletes_when_canonical_exists(self, repo):
        colocated = _sidecar(repo / "docs" / f"a{SC}", slug="a", status="pending")
        canonical = repo / ".carta" / "sidecars" / "docs" / f"a{SC}"
        assert migrate_sidecars(repo) == 0
        assert colocated.exists()
        assert yaml.safe_load(canonical.read_text())["status"] == "embedded"

    def test_moves_genuine_legacy_sidecar(self, repo):
        _write(repo / "docs" / "manuals" / "chip.pdf", "%PDF")
        old = _sidecar(repo / "docs" / "manuals" / f"chip{SC}", slug="chip")
        assert migrate_sidecars(repo) == 1
        assert not old.exists()
        assert (repo / ".carta" / "sidecars" / "docs" / "manuals" / f"chip.pdf{SC}").exists()

    def test_moves_extension_preserving_spreadsheet_sidecar(self, repo):
        _write(repo / "docs" / "data.csv", "a,b\n")
        old = _sidecar(repo / "docs" / f"data.csv{SC}", slug="data")
        assert migrate_sidecars(repo) == 1
        assert not old.exists()
        assert (repo / ".carta" / "sidecars" / "docs" / f"data.csv{SC}").exists()

    def test_run_embed_passes_config_to_migration(self, repo, monkeypatch):
        seen = {}

        def fake_migrate(root, verbose=False, cfg=None):
            seen["cfg"] = cfg
            raise RuntimeError("stop here")

        monkeypatch.setattr("carta.embed.orchestrator.migrate_sidecars", fake_migrate)
        cfg = {"qdrant_url": "http://x", "excluded_paths": ["drafts/"], "docs_root": "docs/"}
        with pytest.raises(RuntimeError):
            carta.embed.orchestrator.run_embed(repo, cfg, verbose=False, progress=None)
        assert seen["cfg"] is cfg


# ---------------------------------------------------------------------------
# Induction honours excluded_paths plus always-excluded junk names
# ---------------------------------------------------------------------------

class TestInductionExclusions:
    def test_junk_names_always_skipped(self, tmp_path):
        docs = tmp_path / "docs"
        for name in ("real.xlsx", "~$book.xlsx", "._scan.pdf", ".~lock.book.xlsx#",
                     "notes.md", ".DS_Store", "Thumbs.db"):
            _write(docs / name)
        found = {p.name for p in carta.embed.discovery._iter_inductable_files(
            docs, repo_root=tmp_path, excluded_paths=[])}
        assert found == {"real.xlsx", "notes.md"}

    def test_junk_names_skipped_with_legacy_signature(self, tmp_path):
        _write(tmp_path / "~$book.xlsx")
        _write(tmp_path / "ok.md")
        assert {p.name for p in carta.embed.discovery._iter_inductable_files(tmp_path)} == {"ok.md"}

    def test_config_excluded_paths_honoured(self, tmp_path):
        docs = tmp_path / "docs"
        _write(docs / "drafts" / "wip.md")
        _write(docs / "keep.md")
        _write(docs / "scratch.tmp.md")
        found = {p.relative_to(tmp_path).as_posix() for p in carta.embed.discovery._iter_inductable_files(
            docs, repo_root=tmp_path, excluded_paths=["drafts/", "*.tmp.md"])}
        assert found == {"docs/keep.md"}

    def test_worktrees_never_inducted_from_repo_root(self, repo):
        found = {p.relative_to(repo).as_posix() for p in carta.embed.discovery._iter_inductable_files(
            repo, repo_root=repo, excluded_paths=[])}
        assert found == {"docs/a.md"}


def test_is_excluded_rel_always_excludes_junk_names():
    from carta.graph.paths import is_excluded_rel
    for rel in ("docs/~$book.xlsx", "docs/._scan.pdf", "docs/.~lock.book.xlsx#",
                ".DS_Store", "docs/Thumbs.db", ".worktrees/feature-x/docs/a.md"):
        assert is_excluded_rel(rel, []), rel
    assert not is_excluded_rel("docs/book.xlsx", [])


def test_scanner_is_excluded_shares_graph_rule(tmp_path):
    """One exclusion rule: the scanner delegates to graph.paths.is_excluded_rel."""
    from carta.scanner.scanner import is_excluded
    assert is_excluded(tmp_path / "docs" / "~$book.xlsx", {"excluded_paths": []}, tmp_path)
    assert is_excluded(tmp_path / "drafts" / "a.md", {"excluded_paths": ["drafts/"]}, tmp_path)
    assert not is_excluded(tmp_path / "docs" / "a.md", {"excluded_paths": []}, tmp_path)


# ---------------------------------------------------------------------------
# The shared iterator and every reader
# ---------------------------------------------------------------------------

class TestSidecarIterator:
    def test_iter_skips_nested_and_junk_names(self, repo):
        from carta.embed.sidecar_walk import iter_sidecar_files
        _plant_nested_junk(repo)
        _plant_lock_junk(repo)
        root = repo / ".carta" / "sidecars"
        got = [p.relative_to(root).as_posix() for p in iter_sidecar_files(repo)]
        assert got == [f"docs/a{SC}"]

    def test_find_junk_sidecars(self, repo):
        from carta.embed.sidecar_walk import find_junk_sidecars
        nested = _plant_nested_junk(repo)
        lock = _plant_lock_junk(repo)
        junk = find_junk_sidecars(repo)
        assert junk["nested"] == [nested]
        assert junk["junk_name"] == [lock]

    def test_missing_sidecars_dir(self, tmp_path):
        from carta.embed.sidecar_walk import find_junk_sidecars, iter_sidecar_files
        assert list(iter_sidecar_files(tmp_path)) == []
        assert find_junk_sidecars(tmp_path) == {"nested": [], "junk_name": []}


class TestReadersIgnoreJunk:
    def test_discover_pending_files(self, repo):
        _plant_nested_junk(repo)
        _write(repo / "docs" / "~$book.xlsx")  # source present, still junk
        _plant_lock_junk(repo)
        assert carta.embed.discovery.discover_pending_files(repo) == []

    def test_discover_visual_pending(self, repo):
        _plant_nested_junk(repo)
        _plant_lock_junk(repo)
        assert carta.embed.visual_drain._discover_visual_pending(repo) == []

    def test_heal_does_not_touch_junk(self, repo):
        junk = _sidecar(repo / ".carta" / "sidecars" / ".worktrees" / "feature-x" / ".carta"
                        / "sidecars" / "docs" / f"a{SC}", slug="a")
        assert carta.embed.sidecar_updates._heal_sidecar_current_paths(repo) == 0
        assert "current_path" not in yaml.safe_load(junk.read_text())

    def test_status_corpus_counts(self, repo):
        from carta.status import _gather_corpus
        _plant_nested_junk(repo)
        _plant_lock_junk(repo)
        counts = _gather_corpus(repo)
        assert counts["total"] == 1
        assert counts["pending"] == 0

    def test_audit_registry_uses_canonical(self, repo):
        from carta.audit.audit import _build_sidecar_registry
        _plant_nested_junk(repo)
        reg = _build_sidecar_registry(repo, {"excluded_paths": []})
        assert reg["docs/a.md"]["path"] == repo / ".carta" / "sidecars" / "docs" / f"a{SC}"

    def test_scanner_sidecar_walk(self, repo):
        from carta.scanner.scanner import _iter_sidecar_files
        _plant_nested_junk(repo)
        _plant_lock_junk(repo)
        got = list(_iter_sidecar_files(repo, {"excluded_paths": []}))
        assert got == [repo / ".carta" / "sidecars" / "docs" / f"a{SC}"]

    def test_claude_md_latest_embed_time(self, repo):
        from carta.hook.claude_md_sidecar import latest_embed_time
        _plant_nested_junk(repo)  # indexed_at 2099 — must not win
        assert latest_embed_time(repo) is None

    def test_export_skips_junk(self, repo):
        import tarfile
        from carta import share
        _plant_nested_junk(repo)
        _plant_lock_junk(repo)
        _write(repo / ".carta" / "config.yaml", "project_name: acme\n")
        client = MagicMock()
        client.count.return_value.count = 0
        with patch("carta.share.make_client", return_value=client), \
             patch("carta.share._discover_collections", return_value=["acme_doc"]), \
             patch("carta.share._create_and_download_snapshot"), \
             patch("carta.share._qdrant_server_version", return_value="1.17.1"):
            out = share.run_export({"project_name": "acme", "qdrant_url": "http://q"},
                                   repo / ".carta", output_path=repo.parent / "b.tar.gz",
                                   include_visual=False, verbose=False)
        with tarfile.open(out) as tf:
            names = [n for n in tf.getnames() if n.endswith(SC)]
        assert names == [f"sidecars/docs/a{SC}"]

    def test_import_copy_skips_junk(self, tmp_path):
        from carta.share import _copy_sidecars_non_destructive
        src = tmp_path / "src"
        _write(src / "docs" / f"a{SC}")
        _write(src / ".worktrees" / "feature-x" / ".carta" / "sidecars" / "docs" / f"a{SC}")
        _write(src / "docs" / f"~$book.xlsx{SC}")
        dst = tmp_path / "dst"
        assert _copy_sidecars_non_destructive(src, dst) == 1
        assert [p.relative_to(dst).as_posix() for p in dst.rglob("*") if p.is_file()] == [
            f"docs/a{SC}"]


# ---------------------------------------------------------------------------
# Quarantine and `carta doctor`
# ---------------------------------------------------------------------------

def test_quarantine_moves_preserving_relative_paths(repo):
    from carta.embed.sidecar_walk import find_junk_sidecars, quarantine_sidecars
    nested = _plant_nested_junk(repo)
    lock = _plant_lock_junk(repo)
    junk = find_junk_sidecars(repo)
    dest, moved = quarantine_sidecars(repo, junk["nested"] + junk["junk_name"],
                                      stamp="20991231T000000")
    assert dest == repo / ".carta" / "quarantine" / "20991231T000000"
    assert not nested.exists() and not lock.exists()
    assert (dest / "sidecars" / ".worktrees" / "feature-x" / ".carta" / "sidecars" / "docs"
            / f"a{SC}").exists()
    assert (dest / "sidecars" / "docs" / f"~$book.xlsx{SC}").exists()
    assert len(moved) == 2
    # Emptied junk directories are pruned; the canonical sidecar is untouched.
    assert not (repo / ".carta" / "sidecars" / ".worktrees").exists()
    assert (repo / ".carta" / "sidecars" / "docs" / f"a{SC}").exists()


class TestDoctorSidecarHygiene:
    def _args(self, fix=False, json_flag=False):
        args = MagicMock()
        args.json = json_flag
        args.fix = fix
        args.yes = True
        args.verbose = False
        args.no_probe = True
        return args

    def _run(self, repo, args, capsys):
        from carta import cli
        _write(repo / ".carta" / "config.yaml",
               "project_name: acme\nqdrant_url: http://localhost:6333\n")
        result = MagicMock()
        result.fixable_failures = []
        result.can_proceed.return_value = True
        result.to_dict.return_value = {"status": "healthy"}
        result.to_json.return_value = json.dumps({"status": "healthy"})
        with patch("carta.cli.find_config", return_value=repo / ".carta" / "config.yaml"), \
             patch("carta.embed.integrity.scan_corpus_integrity",
                   side_effect=RuntimeError("qdrant down")), \
             patch("carta.install.preflight.PreflightChecker") as MockChecker, \
             patch("carta.install.auto_fix.AutoInstaller"), \
             patch("carta.cli._notify_if_update"):
            MockChecker.return_value.run.return_value = result
            with pytest.raises(SystemExit):
                cli.cmd_doctor(args)
        return capsys.readouterr().out

    def test_reports_counts_and_is_dry_by_default(self, repo, capsys):
        nested = _plant_nested_junk(repo)
        lock = _plant_lock_junk(repo)
        out = self._run(repo, self._args(), capsys)
        assert "1 nested junk sidecar" in out
        assert "1 junk-name sidecar" in out
        assert "carta doctor --fix" in out
        assert nested.exists() and lock.exists()
        assert not (repo / ".carta" / "quarantine").exists()

    def test_json_field(self, repo, capsys):
        _plant_nested_junk(repo)
        out = self._run(repo, self._args(json_flag=True), capsys)
        doc = json.loads(out)
        hyg = doc["sidecar_hygiene"]
        assert hyg["nested_junk"] == 1
        assert hyg["junk_name"] == 0
        assert hyg["quarantined"] == []

    def test_fix_quarantines(self, repo, capsys):
        nested = _plant_nested_junk(repo)
        out = self._run(repo, self._args(fix=True), capsys)
        assert not nested.exists()
        qdirs = list((repo / ".carta" / "quarantine").iterdir())
        assert len(qdirs) == 1
        assert list(qdirs[0].rglob(f"a{SC}"))
        assert "quarantine" in out and ".worktrees/feature-x" in out

    def test_clean_repo(self, repo, capsys):
        out = self._run(repo, self._args(), capsys)
        assert "no nested or junk sidecars" in out

    # -- #173: orphan sidecars (source file missing) --------------------------

    def _plant_orphan(self, repo, name="gone"):
        return _sidecar(repo / ".carta" / "sidecars" / "docs" / f"{name}{SC}",
                        slug=name, sidecar_id=f"sid-{name}", status="embedded",
                        current_path=f"docs/{name}.pdf", visual_pending=[1, 2])

    def test_reports_orphan_sidecars_dry(self, repo, capsys):
        orphan = self._plant_orphan(repo)
        out = self._run(repo, self._args(), capsys)
        assert "1 orphan sidecar" in out
        assert "docs/gone.pdf" in out
        assert orphan.exists()
        assert not (repo / ".carta" / "quarantine").exists()

    def test_orphan_json_field(self, repo, capsys):
        for i in range(7):
            self._plant_orphan(repo, name=f"gone{i}")
        out = self._run(repo, self._args(json_flag=True), capsys)
        hyg = json.loads(out)["sidecar_hygiene"]
        assert hyg["orphaned"] == 7
        assert len(hyg["orphan_samples"]) == 5
        assert hyg["orphan_samples"][0] == {
            "sidecar": f".carta/sidecars/docs/gone0{SC}", "source": "docs/gone0.pdf"}
        assert hyg["quarantined"] == []

    def test_fix_quarantines_orphans_never_deletes(self, repo, capsys):
        orphan = self._plant_orphan(repo)
        legacy_live = repo / ".carta" / "sidecars" / "docs" / f"a{SC}"
        self._run(repo, self._args(fix=True), capsys)
        assert not orphan.exists()
        # its source docs/a.md exists: kept, and renamed to the extension-preserving name (#89)
        assert not legacy_live.exists()
        assert (repo / ".carta" / "sidecars" / "docs" / f"a.md{SC}").exists()
        moved = list((repo / ".carta" / "quarantine").rglob(f"gone{SC}"))
        assert len(moved) == 1
        assert "docs/gone.pdf" in moved[0].read_text()

    def test_clean_repo_reports_no_orphans(self, repo, capsys):
        out = self._run(repo, self._args(), capsys)
        assert "no orphan sidecars" in out



# ---------------------------------------------------------------------------
# `carta doctor`: the quarantine must be git-ignored (#174)
# ---------------------------------------------------------------------------

class TestDoctorQuarantineIgnored:
    @pytest.fixture
    def git_repo(self, tmp_path):
        import subprocess
        root = tmp_path / "acme"
        root.mkdir()
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        _write(root / ".carta" / "quarantine" / "20991231T000000" / "sidecars" / f"a{SC}")
        return root

    def test_warns_when_quarantine_not_ignored(self, git_repo, capsys):
        from carta.cli import _doctor_quarantine_ignored
        assert _doctor_quarantine_ignored(git_repo, quiet=False) is False
        out = capsys.readouterr().out
        assert ".carta/quarantine/" in out and ".gitignore" in out

    def test_silent_when_ignored(self, git_repo, capsys):
        from carta.cli import _doctor_quarantine_ignored
        (git_repo / ".gitignore").write_text(".carta/quarantine/\n")
        assert _doctor_quarantine_ignored(git_repo, quiet=False) is True
        assert "⚠️" not in capsys.readouterr().out

    def test_none_when_no_quarantine(self, tmp_path):
        from carta.cli import _doctor_quarantine_ignored
        assert _doctor_quarantine_ignored(tmp_path, quiet=False) is None

    def test_doctor_reports_it(self, git_repo, capsys):
        out = TestDoctorSidecarHygiene()._run(
            git_repo, TestDoctorSidecarHygiene()._args(json_flag=True), capsys)
        assert json.loads(out)["sidecar_hygiene"]["quarantine_ignored"] is False


class TestDoctorLegacySidecarNames:
    """#89: doctor reports legacy extension-stripped sidecar names; --fix renames."""

    def _run(self, repo, capsys, **kw):
        t = TestDoctorSidecarHygiene()
        return t._run(repo, t._args(**kw), capsys)

    def test_dry_run_reports_and_moves_nothing(self, repo, capsys):
        out = self._run(repo, capsys, json_flag=True)
        names = json.loads(out)["sidecar_hygiene"]["legacy_names"]
        assert names == {"to_rename": 1, "renamed": 0, "ambiguous": [], "conflicts": []}
        assert (repo / ".carta" / "sidecars" / "docs" / f"a{SC}").exists()

    def test_reports_ambiguous_pair_and_fix_leaves_it(self, repo, capsys):
        _write(repo / "docs" / "b.md")
        _write(repo / "docs" / "b.pdf")
        amb = _sidecar(repo / ".carta" / "sidecars" / "docs" / f"b{SC}", slug="b")
        out = self._run(repo, capsys, fix=True)
        assert "ambiguous legacy sidecar .carta/sidecars/docs/b.embed-meta.yaml" in out
        assert "docs/b.md, docs/b.pdf" in out
        assert amb.exists()
        assert (repo / ".carta" / "sidecars" / "docs" / f"a.md{SC}").exists()

    def test_json_lists_ambiguous(self, repo, capsys):
        _write(repo / "docs" / "b.md")
        _write(repo / "docs" / "b.pdf")
        _sidecar(repo / ".carta" / "sidecars" / "docs" / f"b{SC}", slug="b")
        out = self._run(repo, capsys, json_flag=True)
        names = json.loads(out)["sidecar_hygiene"]["legacy_names"]
        assert names["ambiguous"] == [{"sidecar": f".carta/sidecars/docs/b{SC}",
                                       "sources": ["docs/b.md", "docs/b.pdf"]}]
