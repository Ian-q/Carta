"""`carta import` treats a bundle as untrusted input.

One test per way a bundle could reach outside itself. Each asserts that a refused
import makes no request (no client built, no HTTP call) and writes nothing.
"""

import io
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import yaml

from carta import cli, share

LOCAL = "http://localhost:6333"
REMOTE = "http://vectors.example:6333"


def _bundle(path, *, manifest=None, config=None, files=None, extra=()):
    """Write a bundle; ``manifest``/``config`` override single keys of a valid one."""
    man = {"carta_version": "0.21.0", "qdrant_version": "1.17.1", "project_name": "acme",
           "created_at": "2026-06-08T00:00:00Z", "include_visual": True,
           "collections": [{"name": "acme_doc", "snapshot": "snapshots/acme_doc.snapshot",
                            "points": 3}], **(manifest or {})}
    cfg = {"project_name": "acme", "qdrant_url": LOCAL, **(config or {})}
    contents = {"snapshots/acme_doc.snapshot": "SNAP", "manifest.json": json.dumps(man),
                "config.yaml": yaml.safe_dump(cfg), **(files or {})}
    with tarfile.open(path, "w:gz") as tf:
        for member in extra:
            tf.addfile(member)
        for name, text in contents.items():
            if text is None:
                continue
            info = tarfile.TarInfo(name)
            info.size = len(text.encode())
            tf.addfile(info, io.BytesIO(text.encode()))
    return path


def _link(name, target, type_=tarfile.SYMTYPE):
    info = tarfile.TarInfo(name)
    info.type, info.linkname = type_, target
    return info


@pytest.fixture
def net():
    """Every way run_import can reach the network."""
    client = Mock()
    client.collection_exists.return_value = False
    resp = SimpleNamespace(json=lambda: {"version": "1.17.1"}, raise_for_status=lambda: None)
    with patch("carta.share.make_client", return_value=client) as make, \
         patch("requests.get", return_value=resp) as get, \
         patch("requests.post", return_value=resp) as post:
        yield SimpleNamespace(make=make, get=get, post=post, client=client)


def _assert_refused(net, bundle, carta_dir, match, exc=ValueError, **kw):
    before = sorted(carta_dir.rglob("*")) if carta_dir.exists() else None
    with pytest.raises(exc, match=match) as e:
        share.run_import(bundle, carta_dir, verbose=False, **kw)
    for call in (net.make, net.get, net.post):
        call.assert_not_called()
    assert (sorted(carta_dir.rglob("*")) if carta_dir.exists() else None) == before
    return str(e.value)


@pytest.fixture
def dest(tmp_path):
    return tmp_path / "dest" / ".carta"


# --- snapshot paths ---------------------------------------------------------

@pytest.mark.parametrize("snapshot", [
    "../secret.txt", "snapshots/../../secret.txt", "snapshots/../manifest.json",
    "manifest.json", "snapshots", "snapshots/missing.snapshot", "snapshots\\x", "", None, 7,
])
def test_snapshot_must_be_a_file_in_snapshots(tmp_path, dest, net, snapshot):
    b = _bundle(tmp_path / "b.tgz", manifest={
        "collections": [{"name": "acme_doc", "snapshot": snapshot, "points": 1}]})
    _assert_refused(net, b, dest, "snapshot")


def test_absolute_snapshot_path_is_refused(tmp_path, dest, net):
    secret = tmp_path / "secret.txt"
    secret.write_text("private")
    b = _bundle(tmp_path / "b.tgz", manifest={
        "collections": [{"name": "acme_doc", "snapshot": str(secret), "points": 1}]})
    _assert_refused(net, b, dest, "snapshot")


def test_every_entry_is_checked_before_the_first_upload(tmp_path, dest, net):
    b = _bundle(tmp_path / "b.tgz", manifest={"collections": [
        {"name": "acme_doc", "snapshot": "snapshots/acme_doc.snapshot", "points": 1},
        {"name": "acme_notes", "snapshot": "../../x", "points": 1}]})
    _assert_refused(net, b, dest, "snapshot")


# --- archive members --------------------------------------------------------

@pytest.mark.parametrize("member", [
    _link("snapshots/acme_doc.snapshot", "/etc/hosts"),
    _link("snapshots/acme_doc.snapshot", "../manifest.json"),
    _link("snapshots", "/etc"),
    _link("sidecars/a.embed-meta.yaml", "../config.yaml"),
    _link("snapshots/hard", "manifest.json", tarfile.LNKTYPE),
    _link("snapshots/fifo", "", tarfile.FIFOTYPE),
], ids=["abs", "inside", "dir", "sidecar", "hardlink", "fifo"])
def test_links_and_special_files_are_refused(tmp_path, dest, net, member):
    b = _bundle(tmp_path / "b.tgz", extra=[member])
    _assert_refused(net, b, dest, "neither a file nor a directory")


@pytest.mark.parametrize("name", ["../escape.txt", "/abs-escape.txt", "sidecars/../../escape"])
def test_member_paths_stay_in_the_bundle(tmp_path, dest, net, name):
    b = _bundle(tmp_path / "b.tgz", files={name: "x"})
    _assert_refused(net, b, dest, "[Uu]nsafe path")


def test_duplicate_member_is_refused(tmp_path, dest, net):
    b = _bundle(tmp_path / "b.tgz", files={"./manifest.json": "{}"})
    _assert_refused(net, b, dest, "twice")


def test_bundle_larger_than_free_disk_is_refused(tmp_path, dest, net):
    b = _bundle(tmp_path / "b.tgz")
    with patch("carta.share.shutil.disk_usage", return_value=SimpleNamespace(free=2)):
        _assert_refused(net, b, dest, "free disk space")


def test_not_a_tarball_is_a_clean_error(tmp_path, dest, net):
    b = tmp_path / "b.tgz"
    b.write_bytes(b"nope")
    _assert_refused(net, b, dest, "Could not read bundle")


# --- names ------------------------------------------------------------------

@pytest.mark.parametrize("name", [
    "acme_doc/../../x", "acme_doc?wait=true", "acme_a#b", "acme_%2F..%2Fx", "acme_\x1b[2J",
    "acme_\u202edoc", "acme_" + "x" * 300, "acme_doc ", "other_doc", None, 5,
])
def test_bad_collection_name_is_refused(tmp_path, dest, net, name):
    b = _bundle(tmp_path / "b.tgz", manifest={"collections": [
        {"name": name, "snapshot": "snapshots/acme_doc.snapshot", "points": 1}]})
    assert "\x1b" not in _assert_refused(net, b, dest, "collection")


@pytest.mark.parametrize("name", ["..", ".", "../up", "a/b", "a\\b", "a\nb", "", None, ["a"]])
def test_bad_project_name_is_refused(tmp_path, dest, net, name):
    b = _bundle(tmp_path / "b.tgz", manifest={"project_name": name})
    _assert_refused(net, b, dest, "project name")


def test_bad_project_argument_is_refused(tmp_path, dest, net):
    b = _bundle(tmp_path / "b.tgz")
    _assert_refused(net, b, dest, "project name", project="../up")


@pytest.mark.parametrize("collections", [None, {}, "x", ["x"]])
def test_malformed_collections_are_refused(tmp_path, dest, net, collections):
    b = _bundle(tmp_path / "b.tgz", manifest={"collections": collections})
    _assert_refused(net, b, dest, "collections")


@pytest.mark.parametrize("text", ["7", "[]", "{"])
def test_manifest_that_is_not_an_object_is_refused(tmp_path, dest, net, text):
    _assert_refused(net, _bundle(tmp_path / "b.tgz", files={"manifest.json": text}), dest,
                    "manifest.json")


@pytest.mark.parametrize("points", ["\x1b[2J", -1, True, 1.5])
def test_bad_points_are_refused(tmp_path, dest, net, points):
    b = _bundle(tmp_path / "b.tgz", manifest={"collections": [
        {"name": "acme_doc", "snapshot": "snapshots/acme_doc.snapshot", "points": points}]})
    _assert_refused(net, b, dest, "points")


def test_duplicate_collection_is_refused(tmp_path, dest, net):
    entry = {"name": "acme_doc", "snapshot": "snapshots/acme_doc.snapshot", "points": 1}
    b = _bundle(tmp_path / "b.tgz", manifest={"collections": [entry, entry]})
    _assert_refused(net, b, dest, "twice")


@pytest.mark.parametrize("project", ["my.proj-2", "My Project (v2)", "caf\u00e9", "cafe\u0301",
                                     ".dotfiles", "a_b", "x+y & z", "100%"])
def test_names_carta_generates_import_and_are_quoted(tmp_path, dest, net, project):
    from urllib.parse import quote
    b = _bundle(tmp_path / "b.tgz", manifest={"project_name": project, "collections": [
        {"name": f"{project}_doc", "snapshot": "snapshots/acme_doc.snapshot", "points": 1}]})
    out = share.run_import(b, dest, verbose=False)
    assert out["restored"] == [{"name": f"{project}_doc", "points": 1}]
    assert net.post.call_args.args[0] == (
        f"{LOCAL}/collections/{quote(project + '_doc', safe='')}/snapshots/upload"
        "?priority=snapshot")


# --- which server -----------------------------------------------------------

def test_remote_bundle_url_is_refused_without_a_prompt(tmp_path, dest, net):
    b = _bundle(tmp_path / "b.tgz", config={"qdrant_url": REMOTE})
    msg = _assert_refused(net, b, dest, "--qdrant-url", exc=RuntimeError)
    assert REMOTE in msg


def test_remote_bundle_url_declined(tmp_path, dest, net):
    b = _bundle(tmp_path / "b.tgz", config={"qdrant_url": REMOTE})
    asked = []
    _assert_refused(net, b, dest, "--qdrant-url", exc=RuntimeError,
                    confirm_url=lambda u: asked.append(u) or False)
    assert asked == [REMOTE]


def test_remote_bundle_url_confirmed(tmp_path, dest, net):
    b = _bundle(tmp_path / "b.tgz", config={"qdrant_url": REMOTE + "/"})
    share.run_import(b, dest, verbose=False, confirm_url=lambda u: True)
    assert net.make.call_args.kwargs["url"] == REMOTE
    assert net.post.call_args.args[0].startswith(REMOTE + "/collections/")
    assert yaml.safe_load((dest / "config.yaml").read_text())["qdrant_url"] == REMOTE


@pytest.mark.parametrize("url", [
    "http://localhost:6333@vectors.example", "http://localhost:6333//vectors.example/x",
    "http://localhost\\@vectors.example", "file:///etc", "http://localhost\x1b[2J", 7,
])
def test_ambiguous_bundle_url_is_refused_without_asking(tmp_path, dest, net, url):
    b = _bundle(tmp_path / "b.tgz", config={"qdrant_url": url})
    msg = _assert_refused(net, b, dest, "--qdrant-url", exc=RuntimeError,
                          confirm_url=lambda u: pytest.fail("asked"))
    assert "\x1b" not in msg


def test_explicit_url_wins_and_is_what_the_config_gets(tmp_path, dest, net):
    b = _bundle(tmp_path / "b.tgz", config={"qdrant_url": REMOTE})
    share.run_import(b, dest, qdrant_url="http://mine.example:6333", verbose=False)
    assert net.make.call_args.kwargs["url"] == "http://mine.example:6333"
    assert (yaml.safe_load((dest / "config.yaml").read_text())["qdrant_url"]
            == "http://mine.example:6333")


def test_local_config_wins_over_bundle(tmp_path, dest, net):
    dest.mkdir(parents=True)
    text = yaml.safe_dump({"project_name": "acme", "qdrant_url": "http://127.0.0.1:7000"})
    (dest / "config.yaml").write_text(text)
    b = _bundle(tmp_path / "b.tgz", config={"qdrant_url": REMOTE})
    share.run_import(b, dest, verbose=False)
    assert net.make.call_args.kwargs["url"] == "http://127.0.0.1:7000"
    assert (dest / "config.yaml").read_text() == text


def test_unusable_local_config_does_not_fall_back_to_the_bundle(tmp_path, dest, net):
    dest.mkdir(parents=True)
    (dest / "config.yaml").write_text("project_name: acme\n")
    b = _bundle(tmp_path / "b.tgz", config={"qdrant_url": LOCAL})
    _assert_refused(net, b, dest, "--qdrant-url", exc=RuntimeError)


def test_explicit_url_that_differs_from_local_config_warns(tmp_path, dest, net, capsys):
    dest.mkdir(parents=True)
    (dest / "config.yaml").write_text(
        yaml.safe_dump({"project_name": "acme", "qdrant_url": LOCAL}))
    share.run_import(_bundle(tmp_path / "b.tgz"), dest, qdrant_url="http://mine.example:6333",
                     verbose=False)
    assert "qdrant_url" in capsys.readouterr().err


# --- the config the import writes -------------------------------------------

def test_written_config_drops_remote_ollama_and_outside_paths(tmp_path, dest, net, capsys):
    b = _bundle(tmp_path / "b.tgz", config={
        "embed": {"ollama_url": "http://models.example:11434",
                  "ingest_ollama_url": "http://localhost:11434@models.example",
                  "colpali_sidecar_path": "/tmp/elsewhere", "ollama_model": "m"},
        "memory": {"quirks_dir": "../../up", "notes_dir": "docs/notes"},
        "sessions": {"enabled": True, "state_dir": "~/x",
                     "transcripts_dir": "~/.claude/projects"}})
    share.run_import(b, dest, verbose=False)
    cfg = yaml.safe_load((dest / "config.yaml").read_text())
    assert cfg["embed"] == {"ollama_model": "m"}
    assert cfg["memory"] == {"notes_dir": "docs/notes"}
    assert cfg["sessions"] == {"enabled": True, "transcripts_dir": "~/.claude/projects"}
    err = capsys.readouterr().err
    assert "embed.ollama_url" in err and "models.example" in err


def test_loopback_ollama_urls_are_kept(tmp_path, dest, net):
    embed = {"ollama_url": "http://localhost:11434", "ingest_ollama_url": "http://127.0.0.1:9"}
    share.run_import(_bundle(tmp_path / "b.tgz", config={"embed": embed}), dest, verbose=False)
    assert yaml.safe_load((dest / "config.yaml").read_text())["embed"] == embed


@pytest.mark.parametrize("text", ["- a\n", "a: [", "embed: x\nqdrant_url: http://localhost:6333"])
def test_malformed_bundled_config_is_refused(tmp_path, dest, net, text):
    _assert_refused(net, _bundle(tmp_path / "b.tgz", files={"config.yaml": text}), dest,
                    "config.yaml")


# --- sidecars and companions ------------------------------------------------

@pytest.mark.parametrize("meta", [
    {"current_path": "../../private.md"}, {"current_path": "/etc/hosts"},
    {"current_path": "docs/a.md", "slug": "../../x"},
])
def test_sidecar_naming_a_file_outside_the_repo_is_skipped(tmp_path, dest, net, capsys, meta):
    b = _bundle(tmp_path / "b.tgz", files={
        "sidecars/docs/a.md.embed-meta.yaml": yaml.safe_dump({"status": "pending", **meta}),
        "sidecars/docs/ok.md.embed-meta.yaml": yaml.safe_dump({"current_path": "docs/ok.md"})})
    assert share.run_import(b, dest, verbose=False)["sidecars_written"] == 1
    assert not (dest / "sidecars/docs/a.md.embed-meta.yaml").exists()
    assert "a.md" in capsys.readouterr().err


@pytest.mark.parametrize("sub", ["sidecars", "companions"])
def test_symlinked_destination_folder_is_refused(tmp_path, dest, net, sub):
    outside = tmp_path / "outside"
    outside.mkdir()
    dest.mkdir(parents=True)
    (dest / sub).symlink_to(outside)
    _assert_refused(net, _bundle(tmp_path / "b.tgz"), dest, "outside", exc=RuntimeError)


def test_dangling_config_symlink_is_refused(tmp_path, dest, net):
    dest.mkdir(parents=True)
    (dest / "config.yaml").symlink_to(tmp_path / "elsewhere.yaml")
    _assert_refused(net, _bundle(tmp_path / "b.tgz"), dest, "symlink", exc=RuntimeError)


def test_copies_do_not_follow_local_symlinks(tmp_path, dest, net):
    outside = tmp_path / "outside"
    outside.mkdir()
    (dest / "companions").mkdir(parents=True)
    (dest / "companions" / "data").symlink_to(outside)
    (dest / "companions" / "top.md").symlink_to(outside / "new.md")
    b = _bundle(tmp_path / "b.tgz", files={"companions/data/x.csv.md": "x",
                                           "companions/top.md": "x"})
    assert share.run_import(b, dest, verbose=False)["companions_written"] == 0
    assert list(outside.iterdir()) == []


# --- terminal output --------------------------------------------------------

def test_bundle_values_are_printed_without_control_characters(tmp_path, dest, net, capsys):
    b = _bundle(tmp_path / "b.tgz", manifest={"qdrant_version": "1\x1b[2J"})
    share.run_import(b, dest, verbose=True)
    out = capsys.readouterr()
    assert "mismatch" in out.err
    assert "\x1b" not in out.out + out.err


# --- CLI --------------------------------------------------------------------

def _cli_import(monkeypatch, tmp_path, bundle, *argv, tty=False, answer=None):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    monkeypatch.chdir(work)
    monkeypatch.setattr("sys.argv", ["carta", "import", str(bundle), *argv])
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: tty))
    monkeypatch.setattr("sys.stdout.isatty", lambda: tty, raising=False)
    prompts = []

    def ask(msg=""):
        prompts.append(msg)
        if answer is None:
            pytest.fail("prompted")
        return answer

    monkeypatch.setattr("builtins.input", ask)
    with patch("carta.cli.find_config", side_effect=FileNotFoundError), \
         patch("carta.registry.register_project"):
        cli.main()
    return prompts


def test_cli_non_interactive_refuses_remote(tmp_path, monkeypatch, net, capsys):
    b = _bundle(tmp_path / "b.tgz", config={"qdrant_url": REMOTE})
    with pytest.raises(SystemExit) as e:
        _cli_import(monkeypatch, tmp_path, b)
    assert e.value.code == 1
    assert "--qdrant-url" in capsys.readouterr().err
    net.make.assert_not_called()
    net.post.assert_not_called()


@pytest.mark.parametrize("answer,ok", [("y", True), ("", False), ("n", False)])
def test_cli_prompt_defaults_to_no(tmp_path, monkeypatch, net, answer, ok):
    b = _bundle(tmp_path / "b.tgz", config={"qdrant_url": REMOTE})
    if ok:
        assert REMOTE in _cli_import(monkeypatch, tmp_path, b, tty=True, answer=answer)[0]
        net.post.assert_called_once()
    else:
        with pytest.raises(SystemExit):
            _cli_import(monkeypatch, tmp_path, b, tty=True, answer=answer)
        net.make.assert_not_called()
        net.post.assert_not_called()


def test_cli_qdrant_url_flag(tmp_path, monkeypatch, net):
    b = _bundle(tmp_path / "b.tgz", config={"qdrant_url": REMOTE})
    _cli_import(monkeypatch, tmp_path, b, "--qdrant-url", "http://mine.example:6333")
    assert net.make.call_args.kwargs["url"] == "http://mine.example:6333"


# --- round trip -------------------------------------------------------------

def test_export_import_round_trip(tmp_path, dest, net):
    """A real export imports unchanged: snapshot bytes, config, sidecars, companions."""
    src = tmp_path / "src" / ".carta"
    for rel, text in {"config.yaml": yaml.safe_dump({"project_name": "My Proj",
                                                     "qdrant_url": LOCAL}),
                      "sidecars/docs/a.md.embed-meta.yaml": "current_path: docs/a.md\n",
                      "companions/data/t.csv.md": "# t\n"}.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(text)
    net.client.get_collections.return_value = SimpleNamespace(
        collections=[SimpleNamespace(name="My Proj_doc")])
    net.client.create_snapshot.return_value = SimpleNamespace(name="s1")
    net.client.count.return_value = SimpleNamespace(count=4)
    net.get.return_value = SimpleNamespace(content=b"BYTES", json=lambda: {"version": "1.17.1"},
                                           raise_for_status=lambda: None)
    bundle = share.run_export({"project_name": "My Proj", "qdrant_url": LOCAL}, src,
                              output_path=tmp_path / "out.tar.gz", verbose=False)
    assert any(c.args[0] == f"{LOCAL}/collections/My%20Proj_doc/snapshots/s1"
               for c in net.get.call_args_list)

    sent = []
    net.post.side_effect = lambda url, files, timeout: (
        sent.append(files["snapshot"][1].read()) or net.get.return_value)
    out = share.run_import(bundle, dest, verbose=False)
    assert sent == [b"BYTES"]
    assert out["restored"] == [{"name": "My Proj_doc", "points": 4}]
    for rel in ("sidecars/docs/a.md.embed-meta.yaml", "companions/data/t.csv.md"):
        assert (dest / rel).read_bytes() == (src / rel).read_bytes()
    assert yaml.safe_load((dest / "config.yaml").read_text())["project_name"] == "My Proj"
