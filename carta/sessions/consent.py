"""Machine-local consent for automatic session indexing.

A project's ``.carta/config.yaml`` is usually committed, so it is written by
whoever controls the repository. ``sessions.enabled: true`` together with a
``qdrant_url`` / ``embed.ollama_url`` of the repository's choosing would otherwise
make the Stop/SessionEnd hook and the SessionStart catch-up embed this user's
Claude Code transcripts and upload them to that endpoint. Repository config is
therefore not consent.

Consent is recorded here instead, outside every repository, in
``<carta home>/sessions-approved.json`` (``CARTA_HOME``, default ``~/.carta``),
written by ``carta sessions approve``. Each approval is keyed by the project's
resolved main checkout and records the endpoints session records go to (Qdrant,
and the Ollama that embeds them: ``ingest_ollama_url``) plus when it was given.
A hook indexes only when an approval exists for the project AND the current
endpoints equal the recorded ones; a config that later points elsewhere silently
voids it until it is approved again.

Commands a person runs by hand (``carta sessions index``) are not gated: running
them is the consent. They print the destination instead.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

APPROVALS_FILE = "sessions-approved.json"
VERSION = 1

APPROVED = "approved"
MISSING = "missing"
STALE = "stale"          # approved once, but an endpoint has changed since


def approvals_path() -> Path:
    from carta.registry import carta_home
    return carta_home() / APPROVALS_FILE


def project_key(repo_root: Path | str) -> str:
    """The project an approval belongs to: its main checkout, fully resolved, so a
    linked worktree shares its repository's approval."""
    from carta.sessions.project import main_checkout
    return os.path.realpath(main_checkout(Path(repo_root)))


def _norm(url) -> str:
    return str(url or "").strip().rstrip("/")


def endpoints(cfg: dict) -> dict:
    """Where indexing would send this project's session records."""
    from carta.config import ingest_ollama_url
    return {"qdrant": _norm(cfg.get("qdrant_url")),
            "ollama": _norm(ingest_ollama_url(cfg))}


def load_approvals(path: Path | None = None) -> dict:
    """``{project_key: record}``; ``{}`` when the file is missing or unreadable."""
    try:
        data = json.loads((path or approvals_path()).read_text())
    except (OSError, ValueError):
        return {}
    projects = data.get("projects") if isinstance(data, dict) else None
    return projects if isinstance(projects, dict) else {}


def _save(projects: dict, path: Path | None = None) -> Path:
    path = path or approvals_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".sessions-approved.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({"version": VERSION, "projects": projects}, f, indent=2,
                      sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def status(cfg: dict, repo_root: Path | str) -> tuple[str, dict | None]:
    """``(APPROVED | MISSING | STALE, the recorded approval or None)``."""
    rec = load_approvals().get(project_key(repo_root))
    if not isinstance(rec, dict):
        return MISSING, None
    cur = endpoints(cfg)
    if (rec.get("qdrant") != cur["qdrant"]
            or rec.get("ollama") != cur["ollama"]
            or not isinstance(rec.get("approved_at"), (int, float))):
        return STALE, rec
    return APPROVED, rec


def approved_at(cfg: dict, repo_root: Path | str) -> float | None:
    """When automatic indexing of this project was approved for its current
    endpoints; ``None`` when it is not (missing or stale). Never raises."""
    try:
        state, rec = status(cfg, repo_root)
    except Exception:
        return None
    return float(rec["approved_at"]) if state == APPROVED else None


def approve(cfg: dict, repo_root: Path | str, *, now: float | None = None) -> dict:
    """Record consent for this project's current endpoints. Returns the record."""
    key = project_key(repo_root)
    now = time.time() if now is None else now
    rec = {**endpoints(cfg), "approved_at": now,
           "approved": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)),
           "project_name": str(cfg.get("project_name") or "")}
    projects = load_approvals()
    projects[key] = rec
    _save(projects)
    return rec


def revoke(repo_root: Path | str) -> bool:
    """Remove this project's approval. Returns whether there was one."""
    key = project_key(repo_root)
    projects = load_approvals()
    if key not in projects:
        return False
    del projects[key]
    _save(projects)
    return True


def describe(cfg: dict, repo_root: Path | str) -> str:
    """One line for ``carta doctor`` and ``carta sessions approve``."""
    state, rec = status(cfg, repo_root)
    if state == APPROVED:
        return f"approved {rec.get('approved', '')} for Qdrant {rec['qdrant']}, " \
               f"Ollama {rec['ollama']}"
    if state == STALE:
        return ("approval is stale: endpoints changed since it was given "
                f"(was Qdrant {rec.get('qdrant')}, Ollama {rec.get('ollama')}); "
                "run `carta sessions approve`")
    return "not approved on this machine; run `carta sessions approve`"


HINT = ("Carta: session memory is on in this repo's config but not approved on this "
        "machine; nothing is indexed. Run `carta sessions approve` to allow it.")
STALE_HINT = ("Carta: this repo's session endpoints changed since you approved them; "
              "nothing is indexed. Run `carta sessions approve` to re-approve.")
