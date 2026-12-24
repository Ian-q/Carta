"""Extension-preserving sidecar names and the legacy-name migration (#89)."""

from pathlib import Path

import yaml

from carta.embed.induct import (
    canonical_sidecar_path,
    generate_sidecar_stub,
    iter_canonical_sidecars,
    read_sidecar,
    sidecar_path,
    write_sidecar,
)
from carta.embed.sidecar_names import migrate_sidecar_names

CFG = {"project_name": "proj", "qdrant_url": "http://localhost:6333"}


def _src(repo: Path, rel: str, text: str = "x") -> Path:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


def _sc(repo: Path, rel_under_sidecars: str, data: dict) -> Path:
    p = repo / ".carta" / "sidecars" / rel_under_sidecars
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump(data))
    return p


SC = Path(".carta") / "sidecars"


# --- naming ---------------------------------------------------------------

def test_md_and_pdf_same_stem_get_separate_sidecars(tmp_path):
    md = _src(tmp_path, "docs/foo.md")
    pdf = _src(tmp_path, "docs/foo.pdf")
    a = write_sidecar(md, generate_sidecar_stub(md, tmp_path, CFG), tmp_path)
    b = write_sidecar(pdf, generate_sidecar_stub(pdf, tmp_path, CFG), tmp_path)
    assert a == tmp_path / SC / "docs" / "foo.md.embed-meta.yaml"
    assert b == tmp_path / SC / "docs" / "foo.pdf.embed-meta.yaml"
    assert read_sidecar(a)["current_path"] == "docs/foo.md"
    assert read_sidecar(b)["current_path"] == "docs/foo.pdf"
    assert {d["current_path"] for _p, d in iter_canonical_sidecars(tmp_path)} == {
        "docs/foo.md", "docs/foo.pdf"}


def test_legacy_sidecar_still_resolves_for_its_own_source(tmp_path):
    md = _src(tmp_path, "docs/foo.md")
    pdf = _src(tmp_path, "docs/foo.pdf")
    legacy = _sc(tmp_path, "docs/foo.embed-meta.yaml",
                 {"current_path": "docs/foo.md", "sidecar_id": "abc", "status": "embedded"})
    assert sidecar_path(md, tmp_path) == legacy
    # The same-stem PDF no longer collides with it.
    assert sidecar_path(pdf, tmp_path) == tmp_path / SC / "docs" / "foo.pdf.embed-meta.yaml"
    assert [p for p, _d in iter_canonical_sidecars(tmp_path)] == [legacy]


def test_legacy_without_current_path_resolves_only_when_unambiguous(tmp_path):
    md = _src(tmp_path, "docs/foo.md")
    legacy = _sc(tmp_path, "docs/foo.embed-meta.yaml", {"status": "embedded"})
    assert sidecar_path(md, tmp_path) == legacy
    pdf = _src(tmp_path, "docs/foo.pdf")
    assert sidecar_path(md, tmp_path) == canonical_sidecar_path(md, tmp_path)
    assert sidecar_path(pdf, tmp_path) == canonical_sidecar_path(pdf, tmp_path)


def test_new_name_wins_over_legacy(tmp_path):
    md = _src(tmp_path, "docs/foo.md")
    legacy = _sc(tmp_path, "docs/foo.embed-meta.yaml", {"current_path": "docs/foo.md"})
    new = _sc(tmp_path, "docs/foo.md.embed-meta.yaml", {"current_path": "docs/foo.md"})
    assert sidecar_path(md, tmp_path) == new
    assert [p for p, _d in iter_canonical_sidecars(tmp_path)] == [new]
    assert legacy.exists()


def test_legacy_spreadsheet_name_is_never_canonical(tmp_path):
    """#95 negative case: data.csv never had a stripped name."""
    csv = _src(tmp_path, "docs/data.csv")
    _sc(tmp_path, "docs/data.embed-meta.yaml", {"current_path": "docs/data.csv"})
    assert list(iter_canonical_sidecars(tmp_path)) == []
    assert sidecar_path(csv, tmp_path) == tmp_path / SC / "docs" / "data.csv.embed-meta.yaml"


# --- migration ------------------------------------------------------------

def test_migration_renames_legacy_and_keeps_contents(tmp_path):
    _src(tmp_path, "docs/foo.md")
    _src(tmp_path, "docs/foo.pdf")
    data = {"current_path": "docs/foo.md", "sidecar_id": "id-1", "slug": "foo",
            "file_hash": "h", "status": "embedded"}
    legacy = _sc(tmp_path, "docs/foo.embed-meta.yaml", data)
    out = migrate_sidecar_names(tmp_path)
    new = tmp_path / SC / "docs" / "foo.md.embed-meta.yaml"
    assert out["renamed"] == [(legacy, new)]
    assert out["ambiguous"] == [] and out["conflicts"] == []
    assert not legacy.exists()
    assert read_sidecar(new) == data  # ids, slug, hash untouched


def test_migration_without_current_path_uses_the_only_source(tmp_path):
    _src(tmp_path, "docs/sub/chip.pdf")
    legacy = _sc(tmp_path, "docs/sub/chip.embed-meta.yaml", {"slug": "chip"})
    out = migrate_sidecar_names(tmp_path)
    assert out["renamed"] == [(legacy, tmp_path / SC / "docs/sub/chip.pdf.embed-meta.yaml")]


def test_migration_leaves_ambiguous_pair_in_place(tmp_path):
    _src(tmp_path, "docs/foo.md")
    _src(tmp_path, "docs/foo.pdf")
    legacy = _sc(tmp_path, "docs/foo.embed-meta.yaml", {"slug": "foo"})
    out = migrate_sidecar_names(tmp_path)
    assert out["renamed"] == []
    assert out["ambiguous"] == [(legacy, [Path("docs/foo.md"), Path("docs/foo.pdf")])]
    assert legacy.exists()
    assert not (tmp_path / SC / "docs" / "foo.md.embed-meta.yaml").exists()
    assert not (tmp_path / SC / "docs" / "foo.pdf.embed-meta.yaml").exists()


def test_migration_never_overwrites_existing_new_name(tmp_path):
    _src(tmp_path, "docs/foo.md")
    legacy = _sc(tmp_path, "docs/foo.embed-meta.yaml",
                 {"current_path": "docs/foo.md", "sidecar_id": "old"})
    new = _sc(tmp_path, "docs/foo.md.embed-meta.yaml",
              {"current_path": "docs/foo.md", "sidecar_id": "new"})
    out = migrate_sidecar_names(tmp_path)
    assert out["renamed"] == []
    assert out["conflicts"] == [(legacy, new)]
    assert read_sidecar(new)["sidecar_id"] == "new"
    assert read_sidecar(legacy)["sidecar_id"] == "old"


def test_migration_is_idempotent(tmp_path):
    _src(tmp_path, "docs/a.md")
    _src(tmp_path, "docs/b.pdf")
    _src(tmp_path, "docs/data.csv")
    _sc(tmp_path, "docs/a.embed-meta.yaml", {"current_path": "docs/a.md"})
    _sc(tmp_path, "docs/b.embed-meta.yaml", {"current_path": "docs/b.pdf"})
    _sc(tmp_path, "docs/data.csv.embed-meta.yaml", {"current_path": "docs/data.csv"})
    first = migrate_sidecar_names(tmp_path)
    assert len(first["renamed"]) == 2
    before = sorted(p.relative_to(tmp_path) for p in (tmp_path / SC).rglob("*.yaml"))
    second = migrate_sidecar_names(tmp_path)
    assert second == {"renamed": [], "ambiguous": [], "conflicts": []}
    after = sorted(p.relative_to(tmp_path) for p in (tmp_path / SC).rglob("*.yaml"))
    assert before == after == [
        Path(".carta/sidecars/docs/a.md.embed-meta.yaml"),
        Path(".carta/sidecars/docs/b.pdf.embed-meta.yaml"),
        Path(".carta/sidecars/docs/data.csv.embed-meta.yaml"),
    ]


def test_migration_dry_run_moves_nothing(tmp_path):
    _src(tmp_path, "docs/a.md")
    legacy = _sc(tmp_path, "docs/a.embed-meta.yaml", {"current_path": "docs/a.md"})
    out = migrate_sidecar_names(tmp_path, dry_run=True)
    assert len(out["renamed"]) == 1
    assert legacy.exists()


def test_migration_skips_misplaced_and_orphan_sidecars(tmp_path):
    # current_path names another location: not this sidecar's to move.
    _src(tmp_path, "docs/x.md")
    drift = _sc(tmp_path, "old/x.embed-meta.yaml", {"current_path": "docs/x.md"})
    # no current_path and no source at all: orphan, not a naming problem.
    orphan = _sc(tmp_path, "docs/gone.embed-meta.yaml", {"slug": "gone"})
    out = migrate_sidecar_names(tmp_path)
    assert out == {"renamed": [], "ambiguous": [], "conflicts": []}
    assert drift.exists() and orphan.exists()


# --- heal (sidecars missing current_path) ----------------------------------

def test_heal_fills_current_path_from_extension_preserving_name(tmp_path):
    from carta.embed.sidecar_updates import _heal_sidecar_current_paths
    _src(tmp_path, "docs/foo.md")
    _src(tmp_path, "docs/foo.pdf")
    sc = _sc(tmp_path, "docs/foo.pdf.embed-meta.yaml", {"slug": "foo"})
    assert _heal_sidecar_current_paths(tmp_path) == 1
    assert read_sidecar(sc)["current_path"] == "docs/foo.pdf"


def test_heal_does_not_guess_owner_of_ambiguous_legacy_sidecar(tmp_path):
    from carta.embed.sidecar_updates import _heal_sidecar_current_paths
    _src(tmp_path, "docs/foo.md")
    _src(tmp_path, "docs/foo.pdf")
    sc = _sc(tmp_path, "docs/foo.embed-meta.yaml", {"slug": "foo"})
    assert _heal_sidecar_current_paths(tmp_path) == 0
    assert "current_path" not in read_sidecar(sc)


# --- export / import ------------------------------------------------------

def _bundle(tmp_path: Path, sidecars: dict) -> Path:
    """A bundle .tar.gz holding the given sidecars (rel -> data) and no snapshots."""
    import json
    import tarfile
    staging = tmp_path / "staging"
    (staging / "sidecars").mkdir(parents=True)
    (staging / "manifest.json").write_text(json.dumps({
        "carta_version": "0", "qdrant_version": "1.17.1", "project_name": "proj",
        "created_at": "2026-01-01T00:00:00Z", "include_visual": False, "collections": []}))
    (staging / "config.yaml").write_text(yaml.safe_dump(CFG))
    for rel, data in sidecars.items():
        p = staging / "sidecars" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(yaml.safe_dump(data))
    out = tmp_path / "b.tar.gz"
    with tarfile.open(out, "w:gz") as tf:
        for item in sorted(staging.iterdir()):
            tf.add(item, arcname=item.name)
    return out


def _import(bundle: Path, carta_dir: Path) -> dict:
    from types import SimpleNamespace
    from unittest.mock import Mock, patch
    from carta import share
    client = Mock()
    client.collection_exists.return_value = False
    ver = SimpleNamespace(status_code=200, json=lambda: {"version": "1.17.1"},
                          raise_for_status=lambda: None)
    with patch("carta.share.QdrantClient", return_value=client), \
         patch("carta.share.requests.get", return_value=ver), \
         patch("carta.share._upload_snapshot"):
        return share.run_import(bundle, carta_dir, verbose=False)


def test_export_import_round_trip_keeps_names_and_contents(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import Mock, patch
    from carta import share
    src_repo = tmp_path / "src"
    md = _src(src_repo, "docs/foo.md")
    pdf = _src(src_repo, "docs/foo.pdf")
    a = write_sidecar(md, {"current_path": "docs/foo.md", "sidecar_id": "m"}, src_repo)
    b = write_sidecar(pdf, {"current_path": "docs/foo.pdf", "sidecar_id": "p"}, src_repo)
    (src_repo / ".carta" / "config.yaml").write_text(yaml.safe_dump(CFG))
    client = Mock()
    client.get_collections.return_value = SimpleNamespace(
        collections=[SimpleNamespace(name="proj_doc")])
    client.create_snapshot.side_effect = (
        lambda collection_name, **kw: SimpleNamespace(name=f"{collection_name}-snap"))
    client.count.side_effect = lambda collection_name, **kw: SimpleNamespace(count=3)

    def fake_get(url, **kw):
        if url.rstrip("/").endswith("6333"):
            return SimpleNamespace(status_code=200, json=lambda: {"version": "1.17.1"},
                                   raise_for_status=lambda: None)
        return SimpleNamespace(status_code=200, content=b"SNAP",
                               raise_for_status=lambda: None)

    with patch("carta.share.QdrantClient", return_value=client), \
         patch("carta.share.requests.get", side_effect=fake_get):
        bundle = share.run_export(CFG, src_repo / ".carta",
                                  output_path=tmp_path / "out.tar.gz", verbose=False)
    dest = tmp_path / "dest"
    _src(dest, "docs/foo.md")
    _src(dest, "docs/foo.pdf")
    (dest / ".carta").mkdir()
    _import(bundle, dest / ".carta")
    assert read_sidecar(sidecar_path(dest / "docs/foo.md", dest))["sidecar_id"] == "m"
    assert read_sidecar(sidecar_path(dest / "docs/foo.pdf", dest))["sidecar_id"] == "p"
    assert sidecar_path(dest / "docs/foo.md", dest).name == "foo.md.embed-meta.yaml"


def test_import_of_legacy_bundle_writes_extension_preserving_names(tmp_path):
    bundle = _bundle(tmp_path, {
        "docs/foo.embed-meta.yaml": {"current_path": "docs/foo.md", "sidecar_id": "m"},
        "docs/old.embed-meta.yaml": {"slug": "old"},  # no recorded path: copied as is
    })
    dest = tmp_path / "dest"
    (dest / ".carta").mkdir(parents=True)
    out = _import(bundle, dest / ".carta")
    scs = dest / SC / "docs"
    assert out["sidecars_written"] == 2
    assert read_sidecar(scs / "foo.md.embed-meta.yaml")["sidecar_id"] == "m"
    assert not (scs / "foo.embed-meta.yaml").exists()
    assert (scs / "old.embed-meta.yaml").exists()


def test_import_of_legacy_bundle_never_shadows_local_new_name(tmp_path):
    bundle = _bundle(tmp_path, {
        "docs/foo.embed-meta.yaml": {"current_path": "docs/foo.md", "sidecar_id": "bundled"}})
    dest = tmp_path / "dest"
    local = _sc(dest, "docs/foo.md.embed-meta.yaml",
                {"current_path": "docs/foo.md", "sidecar_id": "local"})
    out = _import(bundle, dest / ".carta")
    assert out["sidecars_written"] == 0
    assert read_sidecar(local)["sidecar_id"] == "local"
    assert not (dest / SC / "docs" / "foo.embed-meta.yaml").exists()
