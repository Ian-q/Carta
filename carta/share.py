"""Share a project's embeddings between machines.

`carta export` bundles this project's Qdrant collections — plus a copy of the
config, the sidecar metadata, the spreadsheet companion notes, and a manifest —
into a single portable `.tar.gz`.
`carta import` restores that bundle into another machine's Qdrant and wires up
`.carta/` so `carta search` works immediately, with no re-embedding.

The mechanism is Qdrant's native snapshot API (via `qdrant-client` for
create/discover and `carta.backend` for the file download/upload the Python client
does not wrap). Snapshots round-trip the `_visual` collection's ColPali
multi-vectors natively, which is why they are preferred over a scroll-and-reupsert
format. Snapshots are coupled to the Qdrant server version, so export records the
version and import warns on a mismatch.

A bundle is untrusted input: it may come from someone else. Import checks the whole
manifest before it contacts a server or writes anything, uploads only regular files
from the bundle's own ``snapshots/``, and never lets the bundle choose a server on
another machine by itself (``_target_url``, ``_portable_config``).
"""

import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
import zlib
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import quote

import yaml

from carta import __version__, backend
from carta.embed.induct import legacy_sidecar_rel, sidecar_rel
from carta.embed.sidecar_walk import (
    SIDECAR_SUFFIX, is_nested, is_nested_dir, iter_sidecar_files, junk_reason,
)
from carta.config import DEFAULTS, collection_name, is_loopback_url, name_problem
from carta.qdrant import make_client
from carta.search.scoped import COLLECTION_TYPES, RETIRED_COLLECTION_TYPES
from carta.sessions.consent import QDRANT, EndpointError, _check_url, safe_text
from carta.trust import claim_name, name_taken, take_name, typed

VISUAL_SUFFIX = "_visual"
# Session-memory collections hold text from Claude Code transcripts — whatever was
# typed or pasted into a session — so export leaves them out unless asked (#137).
# `_session` is the older, unused name `carta init` still creates; `_sessions` is
# what `carta sessions index` writes.
SESSION_SUFFIXES = ("_session", "_sessions")

DEFAULT_QDRANT_URL = "http://localhost:6333"

# What a bundle contains (see run_export); anything else in the archive is ignored.
_BUNDLE_FILES = ("manifest.json", "config.yaml")
_BUNDLE_DIRS = ("snapshots", "sidecars", "companions")
_MAX_BUNDLE_FILE_BYTES = 16 * 1024 * 1024   # manifest.json / config.yaml

# A model name as Ollama and Hugging Face write them: at most one namespace, which
# cannot be a host name or a path.
_MODEL_RE = re.compile(r"(?:[A-Za-z0-9_-]+/)?[A-Za-z0-9][A-Za-z0-9._-]*(?::[A-Za-z0-9._-]+)?")


def _is_bool(v) -> bool:
    return isinstance(v, bool)


def _is_count(v) -> bool:
    return type(v) is int and 1 <= v <= 100_000


def _is_model(v) -> bool:
    return isinstance(v, str) and len(v) <= 200 and _MODEL_RE.fullmatch(v) is not None


# The only settings a new config takes from a bundle: what decides whether searches and
# re-embeds match the vectors in the imported collections. Endpoints, paths, sessions,
# hooks, cross-project recall and module switches are this machine's business, so a new
# config key stays out unless it is added here.
_PORTABLE_CONFIG = {
    ("embed", "ollama_model"): _is_model,
    # The two checkpoints Carta supports; from_pretrained downloads whatever it is given.
    ("embed", "colpali_model"):
        lambda v: v in ("vidore/colqwen2-v1.0-hf", "vidore/colpali-v1.3-hf"),
    ("embed", "chunking", "max_tokens"): _is_count,
    ("embed", "chunking", "overlap_fraction"):
        lambda v: type(v) in (int, float) and 0 <= v < 1,
    ("embed", "chunking", "contextual_header"): _is_bool,
    ("embed", "chunking", "contextual_header_section"): _is_bool,
    ("search", "hybrid", "enabled"): _is_bool,
    ("search", "hybrid", "bm25_model"): _is_model,
    ("search", "hybrid", "prefetch_limit"): _is_count,
    ("search", "hybrid", "rrf_k"): _is_count,
}
_MAX_DROPPED_SHOWN = 30


def _now_iso() -> str:
    """UTC timestamp, second precision, e.g. 2026-06-08T12:00:00Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _project_collections(project_name: str) -> set[str]:
    """Every collection name Carta can have created for a project. A prefix match is not
    enough: ``a_b_doc`` starts with ``a_`` but belongs to project ``a_b``."""
    from carta.sessions.index import sessions_collection
    cfg = {"project_name": project_name}
    return {collection_name(cfg, t) for t in (*COLLECTION_TYPES, *RETIRED_COLLECTION_TYPES)
            } | {sessions_collection(cfg)}


def _discover_collections(client, project_name: str, include_visual: bool,
                          include_sessions: bool = False) -> list[str]:
    """Return this project's Qdrant collection names, sorted.

    Collections are named `{project_name}_{type}` with a type Carta creates (see
    `_project_collections`).
    Session-memory collections are skipped unless ``include_sessions``.
    """
    known = _project_collections(project_name)
    names = [
        c.name
        for c in client.get_collections().collections
        if c.name in known
    ]
    if not include_visual:
        names = [n for n in names if not n.endswith(VISUAL_SUFFIX)]
    if not include_sessions:
        session_names = {f"{project_name}{s}" for s in SESSION_SUFFIXES}
        names = [n for n in names if n not in session_names]
    return sorted(names)


def _build_manifest(
    *,
    project_name: str,
    qdrant_version,
    include_visual: bool,
    collections: list[dict],
    created_at: str,
) -> dict:
    """Build the bundle manifest dict.

    `collections` is a list of {"name", "snapshot", "points"} entries.
    """
    return {
        "carta_version": __version__,
        "qdrant_version": qdrant_version,
        "project_name": project_name,
        "created_at": created_at,
        "include_visual": include_visual,
        "collections": collections,
    }


def _read_manifest(bundle_dir) -> dict:
    """Read and validate manifest.json from an unpacked bundle directory."""
    path = Path(bundle_dir) / "manifest.json"
    if not path.exists():
        raise ValueError("Not a Carta bundle: manifest.json is missing")
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as e:
        raise ValueError(f"Corrupt manifest.json: {e}")
    if not isinstance(data, dict):
        raise ValueError("Corrupt manifest.json: not an object")
    for field in ("project_name", "collections"):
        if field not in data:
            raise ValueError(f"Invalid manifest.json: missing '{field}'")
    return data


def _rewrite_collection_name(name: str, old_project: str, new_project: str) -> str:
    """Rewrite a `{old_project}_*` collection name to use `new_project`."""
    prefix = f"{old_project}_"
    if name.startswith(prefix):
        return f"{new_project}_{name[len(prefix):]}"
    return name


def _qdrant_server_version(qdrant_url: str):
    """Best-effort Qdrant server version from the REST root; None on failure."""
    try:
        resp = backend.qdrant("get", qdrant_url, "/", timeout=5)
        resp.raise_for_status()
        return resp.json().get("version")
    except Exception:
        return None


def _create_and_download_snapshot(client, qdrant_url: str, collection: str, dest_dir: Path) -> Path:
    """Snapshot `collection`, download it to dest_dir, delete the server-side copy.

    The server-side snapshot is always cleaned up — even if the download fails —
    so a failed export doesn't leave snapshots piling up in Qdrant's storage dir.

    Returns the path to the downloaded `.snapshot` file.
    """
    snap = client.create_snapshot(collection_name=collection)
    name = snap.name
    dest = Path(dest_dir) / f"{collection}.snapshot"
    try:
        resp = backend.qdrant(
            "get", qdrant_url,
            f"/collections/{quote(collection, safe='')}/snapshots/{quote(name, safe='')}",
            timeout=600)
        resp.raise_for_status()
        dest.write_bytes(resp.content)
    finally:
        try:
            client.delete_snapshot(collection_name=collection, snapshot_name=name)
        except Exception:
            # Best-effort cleanup; never mask the original error.
            pass
    return dest


def _upload_snapshot(qdrant_url: str, collection: str, snapshot_file: Path) -> None:
    """Restore `collection` on the target Qdrant from a local snapshot file."""
    path = f"/collections/{quote(collection, safe='')}/snapshots/upload?priority=snapshot"
    with open(snapshot_file, "rb") as fh:
        resp = backend.qdrant(
            "post", qdrant_url, path,
            files={"snapshot": (Path(snapshot_file).name, fh)}, timeout=1800)
    resp.raise_for_status()


def run_export(cfg: dict, carta_dir: Path, *, output_path=None,
               include_visual: bool = True, include_sessions: bool = False,
               verbose: bool = True) -> Path:
    """Bundle this project's embeddings into a portable `.tar.gz`.

    Args:
        cfg: loaded carta config (needs project_name, qdrant_url).
        carta_dir: the project's `.carta/` directory (holds config.yaml, sidecars/).
        output_path: destination file; defaults to ./carta-<project>-<date>.tar.gz.
        include_visual: include the `_visual` ColPali collection (default True).
        include_sessions: include session-memory collections (default False: they
            hold transcript text, which may contain anything that was pasted).
        verbose: print progress.

    Returns:
        Path to the written bundle.

    Raises:
        RuntimeError: if Qdrant is unreachable or no collections exist.
    """
    project_name = _check_name("project", cfg["project_name"])
    qdrant_url = cfg["qdrant_url"]
    carta_dir = Path(carta_dir)

    try:
        client = make_client(url=qdrant_url, timeout=30)
        collections = _discover_collections(client, project_name, include_visual,
                                            include_sessions)
    except Exception as e:
        raise RuntimeError(f"Could not reach Qdrant at {qdrant_url}: {e}")

    if not collections:
        raise RuntimeError(
            f"Nothing to export: no collections found for project '{project_name}'. "
            "Run `carta embed` first."
        )

    for name in collections:
        _check_name("collection", name)   # import would refuse it

    created_at = _now_iso()
    if output_path is None:
        date = created_at[:10].replace("-", "")
        output_path = Path.cwd() / f"carta-{project_name}-{date}.tar.gz"
        if output_path.is_symlink():  # a predictable name, which a repository could hold
            raise RuntimeError(f"{output_path} is a symlink. Remove it, or pass --output.")
    output_path = Path(output_path)

    qdrant_version = _qdrant_server_version(qdrant_url)
    staging = Path(tempfile.mkdtemp(prefix="carta-export-"))
    try:
        snap_dir = staging / "snapshots"
        snap_dir.mkdir()
        manifest_collections = []
        for collection in collections:
            if verbose:
                print(f"Snapshotting {collection} ...", flush=True)
            _create_and_download_snapshot(client, qdrant_url, collection, snap_dir)
            points = client.count(collection_name=collection).count
            manifest_collections.append({
                "name": collection,
                "snapshot": f"snapshots/{collection}.snapshot",
                "points": points,
            })

        # Copy config + sidecars so the receiver is fully wired.
        config_src = carta_dir / "config.yaml"
        if not _linked(config_src) and config_src.exists():
            shutil.copy2(config_src, staging / "config.yaml")
        sidecars_src = carta_dir / "sidecars"
        # Nested worktree copies and junk-name sidecars stay behind.
        _copy_state_tree(sidecars_src, staging / "sidecars", _ignore_junk_sidecars(sidecars_src))
        # Spreadsheet companion notes: chunk payloads carry a companion_path into
        # .carta/companions/, so ship them too or the receiver's paths dangle (#99).
        _copy_state_tree(carta_dir / "companions", staging / "companions")

        manifest = _build_manifest(
            project_name=project_name,
            qdrant_version=qdrant_version,
            include_visual=include_visual,
            collections=manifest_collections,
            created_at=created_at,
        )
        (staging / "manifest.json").write_text(json.dumps(manifest, indent=2))

        output_path.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(output_path, "w:gz") as tf:
            for item in sorted(staging.iterdir()):
                tf.add(item, arcname=item.name)
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    if verbose:
        size_mb = output_path.stat().st_size / (1024 * 1024)
        total_points = sum(c["points"] for c in manifest_collections)
        print(
            f"Exported {len(collections)} collection(s), {total_points} points "
            f"-> {output_path} ({size_mb:.1f} MB)"
        )
        print("Send this file to your collaborator and have them run `carta import`.")
    return output_path


def _is_within(directory: Path, target: Path) -> bool:
    """True if `target` resolves to a path inside `directory`."""
    try:
        target.resolve().relative_to(directory.resolve())
        return True
    except ValueError:
        return False


def _escapes(path: str) -> bool:
    """True if ``path`` is absolute or has a ``..`` part, with either separator."""
    p = PureWindowsPath(path)
    return bool(p.drive or p.root) or ".." in p.parts


def _unpack_bundle(bundle_path: Path, dest_dir: Path) -> None:
    """Extract a bundle tarball into ``dest_dir``.

    Written out member by member rather than with ``extractall``: only plain files
    and directories are accepted (`carta export` writes nothing else), so no link can
    point anywhere, and the result does not depend on whether this Python has
    tarfile's ``data`` filter (3.11.4+). Raises ``ValueError`` for an unsafe or
    unreadable archive.
    """
    dest_dir = Path(dest_dir)
    free = shutil.disk_usage(dest_dir).free
    total = 0
    try:
        with tarfile.open(bundle_path, "r:gz") as tf:
            for member in tf:
                shown = safe_text(member.name)
                if _escapes(member.name):
                    raise ValueError(f"Unsafe path in bundle: {shown}")
                if not (member.isreg() or member.isdir()):
                    raise ValueError(f"Unsafe entry in bundle: {shown} is neither a file "
                                     "nor a directory")
                parts = PurePosixPath(member.name).parts
                if member.isdir() or not parts:
                    continue
                if not (parts in {(f,) for f in _BUNDLE_FILES}
                        or (len(parts) > 1 and parts[0] in _BUNDLE_DIRS)):
                    continue
                if len(parts) == 1 and member.size > _MAX_BUNDLE_FILE_BYTES:
                    raise ValueError(f"Bundle file {shown} is too large")
                total += member.size
                if total > free:
                    raise ValueError("Bundle does not fit in the free disk space of "
                                     f"{dest_dir.parent}")
                dst = dest_dir.joinpath(*parts)
                dst.parent.mkdir(parents=True, exist_ok=True)
                if os.path.lexists(dst):
                    raise ValueError(f"Bundle contains {shown} twice")
                with tf.extractfile(member) as src, open(dst, "xb") as out:
                    shutil.copyfileobj(src, out)
                try:
                    os.utime(dst, (member.mtime, member.mtime))
                except (OSError, OverflowError, ValueError):
                    pass
    except (tarfile.TarError, OSError, EOFError, zlib.error) as e:
        raise ValueError(f"Could not read bundle: {safe_text(e)}") from e


def _check_name(kind: str, name) -> str:
    """``name`` if it can be a Carta project or collection name, else ``ValueError``."""
    problem = name_problem(name)
    if problem:
        raise ValueError(f"Invalid {kind} name: {safe_text(str(name)[:80])}: {problem}")
    return name


def _snapshot_file(staging: Path, value) -> Path:
    """The bundled snapshot a manifest entry names: a regular file directly inside
    ``snapshots/``, else ``ValueError``."""
    bad = ValueError("Invalid manifest.json: snapshot must be a file in the bundle's "
                     f"snapshots/ folder: {safe_text(str(value)[:200])}")
    if not isinstance(value, str) or _escapes(value) or not value.isprintable():
        raise bad
    parts = PurePosixPath(value).parts
    if len(parts) != 2 or parts[0] != "snapshots":
        raise bad
    root = staging / "snapshots"
    path = root / parts[1]
    if root.is_symlink() or path.is_symlink() or not path.is_file() or not _is_within(root, path):
        raise bad
    return path


def _restore_targets(manifest: dict, staging: Path, target_project: str) -> list[dict]:
    """``[{"name", "points", "snapshot"}]`` for every collection in the manifest, all of
    it checked. Raises ``ValueError`` on the first bad value."""
    source_project = manifest["project_name"]
    known = _project_collections(source_project)
    if not isinstance(manifest["collections"], list):
        raise ValueError("Invalid manifest.json: 'collections' must be a list")
    targets, seen = [], set()
    for entry in manifest["collections"]:
        if not isinstance(entry, dict):
            raise ValueError("Invalid manifest.json: 'collections' entries must be objects")
        name = _check_name("collection", entry.get("name"))
        if name not in known:
            # Anything else could overwrite an unrelated project under --force.
            raise ValueError(f"Invalid collection name: {safe_text(name)} is not a collection of "
                             f"project {safe_text(source_project)}")
        target = _check_name("collection",
                             _rewrite_collection_name(name, source_project, target_project))
        if target in seen:
            raise ValueError(f"Invalid manifest.json: collection {safe_text(target)} is "
                             "listed twice")
        seen.add(target)
        points = entry.get("points")
        if points is not None and (type(points) is not int or points < 0):
            raise ValueError("Invalid manifest.json: 'points' must be a count")
        targets.append({"name": target, "points": points,
                        "snapshot": _snapshot_file(staging, entry.get("snapshot"))})
    return targets


def _read_bundled_config(path: Path) -> dict:
    """The bundle's config.yaml ({} when it has none), or ``ValueError``."""
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, UnicodeDecodeError, RecursionError) as e:
        raise ValueError(f"Corrupt config.yaml in bundle: {type(e).__name__}") from e
    if not isinstance(data, dict):
        raise ValueError("Corrupt config.yaml in bundle: not a mapping")
    for key in ("embed", "modules", "search", "graph", "sessions"):     # as load_config
        if key in data and not isinstance(data[key], dict):
            raise ValueError(f"Corrupt config.yaml in bundle: '{key}' is not a mapping")
    return data


def _target_url(qdrant_url, local_cfg: dict | None, bundled_cfg: dict, confirm_url) -> str:
    """The Qdrant to restore into: the caller's, else this project's local config's,
    else the bundle's. A bundled URL on another machine is used only when
    ``confirm_url(url)`` says yes; without a ``confirm_url`` it is refused."""
    if qdrant_url:
        return qdrant_url
    if local_cfg is not None:
        url = local_cfg.get("qdrant_url")
        if not isinstance(url, str) or not url.strip():
            raise RuntimeError("The local .carta/config.yaml has no usable qdrant_url. "
                               "Fix it, or pass --qdrant-url.")
        return url
    raw = bundled_cfg.get("qdrant_url")
    if raw is None:
        return typed(DEFAULT_QDRANT_URL)
    try:
        url = _check_url("the bundle's qdrant_url", raw, QDRANT)
    except EndpointError as e:
        raise RuntimeError(f"{e}. Pass --qdrant-url to choose the server "
                           f"(e.g. {DEFAULT_QDRANT_URL}).") from None
    if is_loopback_url(url) or (confirm_url is not None and confirm_url(url)):
        return typed(url)
    raise RuntimeError(
        f"This bundle's config points at a Qdrant server on another machine: {url}. "
        "Nothing was sent. Pass --qdrant-url with the server to restore into "
        f"(e.g. {DEFAULT_QDRANT_URL}, or that address if you trust it).")


def _config_leaves(value, default, path=()):
    """``(path, value, default)`` for each setting, down to the depth of the allowlist
    (deeper values count as one setting, so a self-referencing YAML file ends)."""
    if isinstance(value, dict) and value and len(path) < 3:
        for key, v in value.items():
            yield from _config_leaves(v, default.get(key) if isinstance(default, dict) else None,
                                      (*path, key))
    else:
        yield path, value, default


def _portable_config(bundled_cfg: dict, project: str, qdrant_url: str) -> tuple[dict, list[str]]:
    """``(config to write, bundle settings left out that differ from the defaults)``.

    Every later command follows this file, so only ``_PORTABLE_CONFIG`` settings of the
    right type are copied, beside the name and the Qdrant URL the import really used.
    """
    cfg: dict = {"project_name": project, "qdrant_url": qdrant_url}
    dropped = []
    for path, value, default in _config_leaves(bundled_cfg, DEFAULTS):
        if path in (("project_name",), ("qdrant_url",)):
            continue
        valid = _PORTABLE_CONFIG.get(path)
        if valid is not None and isinstance(value, (str, int, float)) and valid(value):
            section = cfg
            for key in path[:-1]:
                section = section.setdefault(key, {})
            section[path[-1]] = value
        elif type(value) is not type(default) or value != default:
            shown = f": {safe_text(value)[:120]}" if isinstance(value, (str, int, float)) else ""
            dropped.append(safe_text(".".join(str(k) for k in path))[:120] + shown)
    return cfg, dropped


def _check_name_is_free(carta_dir: Path, target_project: str, qdrant_url,
                        replace_project, confirm_name) -> bool:
    """Before any request: may this directory write under ``target_project``? The name
    can come from the bundle, or from a cloned repo's config. When it belongs to another
    checkout on this machine, ``replace_project`` must name it or ``confirm_name(why)``
    say yes. Returns whether the name is this directory's own."""
    taken = name_taken(carta_dir.absolute().parent, target_project, QDRANT, qdrant_url)
    if taken is None:
        return True
    if target_project == replace_project:
        return False
    if confirm_name is not None and confirm_name(taken):
        take_name(carta_dir.absolute().parent, target_project)
        return False
    raise RuntimeError(
        f"Cannot restore as '{target_project}': {taken}. "
        "Nothing was sent. Restore under another name with --project, or, to change that "
        f"project's data, pass --replace-project '{target_project}'.")


def _check_replace(conflicts: list[str], target_project: str, local_project,
                   replace_project, confirm_replace) -> None:
    """Before ``--force`` deletes anything: replacing this project's own collections is
    what the flag is for (``local_project`` is ``None`` when the config's name is another
    checkout's); another project's need ``replace_project`` to name it, or a
    yes from ``confirm_replace(names)``."""
    if not conflicts or target_project in (local_project, replace_project):
        return
    if confirm_replace is not None and confirm_replace(conflicts):
        return
    raise RuntimeError(
        "These existing collections do not belong to this directory's project: "
        + ", ".join(conflicts) + ". Nothing was replaced. To replace them, pass "
        f"--replace-project '{target_project}'; to keep them, restore under another name "
        "with --project.")


def _check_destination(carta_dir: Path) -> None:
    """Refuse a local ``.carta/`` whose symlinks would take the import's writes elsewhere."""
    for name in ("sidecars", "companions"):
        if not _is_within(carta_dir, carta_dir / name):
            raise RuntimeError(f"{carta_dir / name} is a link to a folder outside {carta_dir}. "
                               "Remove it before importing.")
    config = carta_dir / "config.yaml"
    if config.is_symlink() and not config.exists():
        raise RuntimeError(f"{config} is a broken symlink. Remove it before importing.")


def _linked(path: Path) -> bool:
    """Whether something in ``.carta`` is a symlink, which a bundle leaves out (with a
    warning): a bundle is shared, and a link could bring in any file of this machine.
    ``.carta`` itself may be one."""
    if not path.is_symlink():
        return False
    print(f"Warning: {safe_text(path)} is a symlink and was left out of the bundle.",
          file=sys.stderr)
    return True


def _copy_state_tree(src: Path, dest: Path, ignore=None) -> None:
    """Copy a folder of ``.carta`` into a bundle, without symlinks (:func:`_linked`)."""
    if _linked(src) or not src.exists():
        return

    def skip(directory, names):
        ignored = ignore(directory, names) if ignore else set()
        return ignored | {n for n in names if n not in ignored and _linked(Path(directory) / n)}
    shutil.copytree(src, dest, ignore=skip)


def _ignore_junk_sidecars(root: Path):
    """A ``shutil.copytree`` ignore hook for the sidecars tree at ``root``: nested
    ``.carta`` trees and junk-name sidecars. Companion notes' sidecars, under the
    root-level ``.carta/companions/``, are copied (#220)."""
    def ignore(directory, names):
        here = Path(directory).relative_to(root)
        return {n for n in names
                if (is_nested_dir(here / n) if (Path(directory) / n).is_dir()
                    else is_nested(here / n)
                    or (n.endswith(SIDECAR_SUFFIX) and junk_reason(here / n)))}
    return ignore


def _import_rel(src: Path, rel: Path) -> Path:
    """Where a bundled sidecar lands: legacy extension-stripped names (bundles made
    before #89) take the extension-preserving name their recorded ``current_path``
    gives, so they neither duplicate nor shadow a local sidecar of the new name.
    Contents are copied unchanged. Anything else keeps its bundled path."""
    if not src.name.endswith(SIDECAR_SUFFIX):
        return rel
    try:
        data = yaml.safe_load(src.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError, UnicodeDecodeError):
        return rel
    cp = data.get("current_path") if isinstance(data, dict) else None
    if not isinstance(cp, str) or not cp:
        return rel
    if legacy_sidecar_rel(Path(cp)) == rel:
        return sidecar_rel(Path(cp))
    return rel


def _unsafe_sidecar(path: Path) -> bool:
    """True if a sidecar names a source outside the repository, or a slug that is a
    path: later commands read ``current_path`` and name files after ``slug``."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError, UnicodeDecodeError, RecursionError):
        return False                    # unreadable to every later command too
    if not isinstance(data, dict):
        return False
    source, slug = data.get("current_path"), data.get("slug")
    return ((isinstance(source, str) and _escapes(source))
            or (isinstance(slug, str) and (slug in (".", "..") or "/" in slug or "\\" in slug)))


def _copy_sidecars_non_destructive(src_dir: Path, dst_dir: Path,
                                   rename_legacy: bool = False) -> int:
    """Copy sidecar (or companion) files from src to dst, skipping any that already exist locally.

    Nested ``.carta`` subtrees and junk-name sidecars (see
    ``carta.embed.sidecar_walk``) are never copied. With ``rename_legacy``, a
    legacy-named sidecar is written under its extension-preserving name (#89),
    and skipped when either name already exists locally. Local symlinks are never
    written through, and a sidecar naming a file outside the repository is skipped
    with a warning. Returns the number of files written.
    """
    if not src_dir.exists():
        return 0
    written = 0
    for src in src_dir.rglob("*"):
        if src.is_symlink() or not src.is_file():
            continue
        rel = src.relative_to(src_dir)
        if is_nested(rel) or (src.name.endswith(SIDECAR_SUFFIX) and junk_reason(rel)):
            continue
        dst = dst_dir / rel
        if os.path.lexists(dst):
            continue
        if src.name.endswith(SIDECAR_SUFFIX) and _unsafe_sidecar(src):
            print(f"Warning: skipped sidecar {safe_text(rel)}: it names a file outside "
                  "this repository.", file=sys.stderr)
            continue
        if rename_legacy:
            dst = dst_dir / _import_rel(src, rel)
            if os.path.lexists(dst):
                continue
        if not _is_within(dst_dir, dst.parent):
            print(f"Warning: skipped {safe_text(rel)}: its folder is a link to outside "
                  f"{dst_dir}.", file=sys.stderr)
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        written += 1
    return written


def run_import(bundle_path, carta_dir: Path, *, qdrant_url=None, project=None,
               force: bool = False, verbose: bool = True, confirm_url=None,
               replace_project=None, confirm_replace=None, confirm_name=None) -> dict:
    """Restore a bundle into the local Qdrant and wire up `.carta/`.

    Args:
        bundle_path: path to a `carta export` .tar.gz.
        carta_dir: target `.carta/` directory (created if missing).
        qdrant_url: target Qdrant; falls back to ``carta_dir``'s own config, then the
            bundled config's url (see ``confirm_url``), then the default localhost.
        project: rename the project on import (rewrites collection names + config).
        force: delete any pre-existing target collections before restoring.
        verbose: print progress.
        confirm_url: called with a bundled Qdrant URL that is on another machine;
            returns whether to use it. ``None`` (nobody to ask) refuses it.
        replace_project: name of a project other than the local one whose existing
            collections ``force`` may replace.
        confirm_replace: called with the names of such collections when
            ``replace_project`` does not cover them; returns whether to replace them.
            ``None`` refuses.
        confirm_name: called with the reason (``trust.name_taken``) when the target
            project name is not this directory's to use and
            ``replace_project`` does not name it; returns whether to go on. ``None``
            refuses.

    Returns:
        Summary dict: {"project", "restored": [{"name","points"}], "sidecars_written",
        "qdrant_url"}.

    Raises:
        ValueError: bundle is not a valid Carta bundle, or ``project`` is not a valid name.
        RuntimeError: no server may be used, Qdrant unreachable, or target collections
            exist without force.
    """
    carta_dir = Path(carta_dir)
    staging = Path(tempfile.mkdtemp(prefix="carta-import-"))
    try:
        _unpack_bundle(Path(bundle_path), staging)
        manifest = _read_manifest(staging)

        # Everything the bundle says is checked here, before any request or write.
        source_project = _check_name("project", manifest["project_name"])
        target_project = _check_name("project", project) if project else source_project
        targets = _restore_targets(manifest, staging, target_project)
        bundled_cfg = _read_bundled_config(staging / "config.yaml")
        _check_destination(carta_dir)
        config_dst = carta_dir / "config.yaml"
        local_cfg = None
        if config_dst.exists():
            try:
                local_cfg = yaml.safe_load(config_dst.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError, UnicodeDecodeError) as e:
                raise RuntimeError(f"Could not read {config_dst}: {e}") from e
            if not isinstance(local_cfg, dict):
                local_cfg = {}
        local_project = local_cfg.get("project_name") if local_cfg is not None else None
        if force and local_cfg is not None and not project and local_project != target_project:
            raise RuntimeError(
                f"This bundle is for project '{target_project}', but this directory's project "
                f"is {safe_text(local_project)}. Nothing was replaced. Pass --project with the "
                "name to restore under.")
        effective_url = _target_url(qdrant_url, local_cfg, bundled_cfg, confirm_url)
        own_name = _check_name_is_free(carta_dir, target_project, effective_url,
                                       replace_project, confirm_name)

        try:
            client = make_client(url=effective_url, timeout=30)
            # Version preflight (warn-only).
            server_version = _qdrant_server_version(effective_url)
            bundle_version = manifest.get("qdrant_version")
            if server_version and bundle_version and server_version != bundle_version:
                print(
                    f"Warning: Qdrant version mismatch — bundle made with "
                    f"{safe_text(bundle_version)}, this server is {safe_text(server_version)}. "
                    "Snapshots are usually compatible across close versions; "
                    "restore may fail if they diverge.",
                    file=sys.stderr,
                )
            # Conflict preflight (before any upload).
            conflicts = [t["name"] for t in targets if client.collection_exists(collection_name=t["name"])]
        except Exception as e:
            raise RuntimeError(f"Could not reach Qdrant at {effective_url}: {e}")

        if conflicts and not force:
            raise RuntimeError(
                "These collections already exist: " + ", ".join(sorted(conflicts)) +
                ". Re-run with --force to overwrite them."
            )
        if conflicts and force:
            _check_replace(sorted(conflicts), target_project, local_project if own_name else None,
                           replace_project, confirm_replace)
            for name in conflicts:
                client.delete_collection(collection_name=name)

        restored = []
        try:
            for t in targets:
                if verbose:
                    print(f"Restoring {t['name']} ...", flush=True)
                _upload_snapshot(effective_url, t["name"], t["snapshot"])
                restored.append({"name": t["name"], "points": t["points"]})
        except Exception:
            if restored:
                names = ", ".join(r["name"] for r in restored)
                print(
                    f"Import failed partway. Already restored: {names}. "
                    "Re-run with --force to retry cleanly.",
                    file=sys.stderr,
                )
            raise

        if own_name:
            claim_name(carta_dir.absolute().parent, target_project)

        # Wire up .carta/: config + sidecars.
        carta_dir.mkdir(parents=True, exist_ok=True)
        if local_cfg is None and bundled_cfg:
            out_cfg, dropped = _portable_config(bundled_cfg, target_project, effective_url)
            config_dst.write_text(yaml.safe_dump(out_cfg, sort_keys=False), encoding="utf-8")
            if dropped:
                more = len(dropped) - _MAX_DROPPED_SHOWN
                print(
                    f"Note: {config_dst} takes only the settings that must match the imported "
                    "vectors. These bundle settings were left out and use the defaults; add "
                    "them yourself if you want them:\n  "
                    + "\n  ".join(dropped[:_MAX_DROPPED_SHOWN])
                    + (f"\n  ... and {more} more" if more > 0 else ""),
                    file=sys.stderr,
                )
        elif local_cfg is not None:
            if local_cfg.get("project_name") != target_project:
                print(
                    f"Warning: local config project_name is "
                    f"{safe_text(local_cfg.get('project_name'))} but restored collections use "
                    f"'{target_project}'. Set project_name to '{target_project}' in "
                    f"{config_dst} for `carta search` to find them.",
                    file=sys.stderr,
                )
            if str(local_cfg.get("qdrant_url") or "").rstrip("/") != effective_url.rstrip("/"):
                print(
                    f"Warning: restored into {safe_text(effective_url)}, but qdrant_url in "
                    f"{config_dst} is {safe_text(local_cfg.get('qdrant_url'))}. Change it for "
                    "`carta search` to find these collections.",
                    file=sys.stderr,
                )

        sidecars_written = _copy_sidecars_non_destructive(
            staging / "sidecars", carta_dir / "sidecars", rename_legacy=True
        )
        # Companions follow the same rule as sidecars: a local copy (regenerated
        # by a re-embed here) is never overwritten. Older bundles have none (#99).
        companions_written = _copy_sidecars_non_destructive(
            staging / "companions", carta_dir / "companions"
        )
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    # Stamp a terminal embed-status.json so `carta status` reflects the imported
    # corpus instead of reporting the project as 'embed never run' (#80). Import
    # restores vectors + sidecars but never runs the embed pipeline, so nothing
    # else writes this file. Best-effort: never fail the import over a status write.
    try:
        from carta.embed.status import StatusWriter
        n_docs = sum(1 for _ in iter_sidecar_files(carta_dir.parent))
        sw = StatusWriter(carta_dir.parent, enabled=True)
        sw.start(total=n_docs)
        if n_docs:
            sw.file_done(embedded=n_docs)
        sw.finish("done")
    except Exception:
        pass

    summary = {
        "project": target_project,
        "restored": restored,
        "sidecars_written": sidecars_written,
        "companions_written": companions_written,
        "qdrant_url": effective_url,
    }
    if verbose:
        total = sum(r["points"] or 0 for r in restored)
        print(
            f"Imported {len(restored)} collection(s), {total} points into {effective_url}."
        )
        if sidecars_written:
            print(f"Wrote {sidecars_written} new sidecar file(s).")
        if companions_written:
            print(f"Wrote {companions_written} new companion note(s).")
        print(f'Try: carta search "your query"')
    return summary
