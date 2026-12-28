"""Global registry of carta projects on this machine.

Records each project carta runs in so `carta status` can list projects beyond
the current directory — without crawling the filesystem. Lives at
``~/.carta/registry.json`` (override the home dir with ``CARTA_HOME``).

All functions are best-effort and never raise: a registry failure must never
affect the command that triggered it.
"""

import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = 1  # on-disk registry shape; bump when the structure changes


def carta_home() -> Path:
    """Machine-level carta state directory (``~/.carta``; ``CARTA_HOME`` overrides).

    Public because it is not registry-specific: anything that must live outside
    every repo (the registry, the hook's retrieval traces) resolves through it,
    so there is exactly one definition of where machine-level state lives.
    """
    override = os.environ.get("CARTA_HOME")
    return Path(override) if override else Path.home() / ".carta"


def registry_path() -> Path:
    """Return the path to the registry JSON file."""
    return carta_home() / "registry.json"


def _read() -> tuple[dict, str | None]:
    """``({schema, projects}, problem)``. A file that exists but cannot be used is a
    problem, never an empty registry: nothing may be concluded from it or written over it."""
    path = registry_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("projects"), dict):
            return data, None
    except FileNotFoundError:
        return {"schema": SCHEMA, "projects": {}}, None
    except Exception:
        pass
    return {"schema": SCHEMA, "projects": {}}, (
        f"Carta's list of projects, {path}, is damaged (fix: correct it, or delete it and "
        "answer once for each project)")


def registry_problem() -> str | None:
    """Why the registry cannot be used, or ``None``."""
    return _read()[1]


def _read_raw() -> dict:
    return _read()[0]


def _lock_path(path: Path) -> Path:
    return path.with_name(path.name + ".lock")


def mark_seen(path: Path) -> None:
    """Note, in the lock file beside it, that ``path`` has existed (see ``deleted``).
    Writes once; does nothing where it cannot."""
    try:
        if _lock_path(path).exists() and _lock_path(path).stat().st_size > 0:
            return
        with open(_lock_path(path), "a") as f:
            if f.tell() == 0:
                f.write("1")
    except OSError:
        pass


def deleted(path: Path) -> bool:
    """Whether ``path`` existed and was removed, which must not read as a fresh install.
    An empty lock file does not count: a first writer has one before it writes."""
    try:
        return not path.exists() and _lock_path(path).stat().st_size > 0
    except OSError:
        return False


@contextmanager
def locked(path: Path):
    """One writer at a time for the file at ``path`` (through a ``.lock`` beside it)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(_lock_path(path), "a") as lock:
        try:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        except ImportError:             # Windows: last writer wins
            pass
        yield


def write_json(path: Path, data: dict) -> None:
    """Replace ``path`` in one step, readable only by the user."""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))   # mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        mark_seen(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _config_exists(path: str) -> bool:
    return (Path(path) / ".carta" / "config.yaml").exists()


def register_project(
    repo_root: str | Path, name: str, qdrant_url: str, *, now: float | None = None
) -> None:
    """Upsert a project entry, keyed by absolute root path.

    Best-effort: any error is swallowed, and a damaged registry is left as it is. Dead
    entries are pruned at read time by load_registry (not here), so a project on a
    temporarily unavailable path is never evicted by an unrelated write. Being listed
    gives a project no right to its name: that is recorded by ``carta.trust``.
    """
    try:
        # Whose name is whose is taken from this list once, before anything is added.
        from carta.trust import seed_names
        seed_names()
    except Exception:
        pass
    try:
        path = registry_path()
        with locked(path):
            data, problem = _read()
            if problem:
                return
            data["projects"][str(Path(repo_root).resolve())] = {
                "name": name,
                "qdrant_url": qdrant_url,
                "last_seen": time.time() if now is None else now,
            }
            data["schema"] = SCHEMA
            write_json(path, data)
    except Exception:
        pass


def load_registry() -> list[dict]:
    """Return live registry entries (pruning projects whose config is gone).

    Each entry: {"path", "name", "qdrant_url", "last_seen"}. Never raises.
    """
    data = _read_raw()
    out = []
    for path, entry in data["projects"].items():
        if not _config_exists(path):
            continue
        out.append({
            "path": path,
            "name": entry.get("name") or Path(path).name,
            "qdrant_url": entry.get("qdrant_url"),
            "last_seen": entry.get("last_seen") or 0,
        })
    return out


def unavailable_projects(name: str) -> list[str]:
    """Paths registered under ``name`` whose config cannot be seen now, sorted.

    Usually a deleted clone or worktree, but possibly one on an unmounted volume —
    the entries :func:`load_registry` leaves out. Never raises.
    """
    return sorted(path for path, entry in _read_raw()["projects"].items()
                  if isinstance(entry, dict) and entry.get("name") == name
                  and not _config_exists(path))
