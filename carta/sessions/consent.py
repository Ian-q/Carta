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


class EndpointError(ValueError):
    """A configured endpoint that cannot be shown to a person faithfully, so it
    cannot be approved (and an existing approval does not cover it)."""


def _norm(url) -> str:
    return str(url or "").strip().rstrip("/")


def _check_url(name: str, raw) -> str:
    """``raw`` normalised, or ``EndpointError``.

    The approval prompt shows these URLs to a person who decides on what they see,
    and the URL comes from a file the repository's author wrote. So anything that
    could make the text shown differ from the endpoint used is refused: control or
    non-printable characters (terminal escapes, newlines, bidi overrides), any
    whitespace or non-ASCII (look-alike hosts), userinfo (``trusted@evil``), a
    fragment, and anything but an http(s) URL with a host.
    """
    from urllib.parse import urlsplit
    if not isinstance(raw, str) or not raw.strip():
        raise EndpointError(f"{name} is not set")
    if any(not (33 <= ord(ch) <= 126) for ch in raw.strip()):
        raise EndpointError(f"{name} contains whitespace, control, non-printable or "
                            f"non-ASCII characters: {raw!r}")
    url = _norm(raw)
    try:
        parts = urlsplit(url)
        parts.port                      # raises on a malformed port
    except ValueError as e:
        raise EndpointError(f"{name} is not a valid URL ({e}): {raw!r}") from None
    if parts.scheme not in ("http", "https"):
        raise EndpointError(f"{name} must be an http:// or https:// URL: {raw!r}")
    if not parts.hostname:
        raise EndpointError(f"{name} has no host: {raw!r}")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise EndpointError(f"{name} must not carry userinfo (user@host): {raw!r}")
    if parts.fragment or "#" in url:
        raise EndpointError(f"{name} must not carry a fragment (#...): {raw!r}")
    return url


def endpoints(cfg: dict) -> dict:
    """Where indexing would send this project's session records, validated
    (``EndpointError`` when one cannot be approved; see ``_check_url``)."""
    from carta.config import ingest_ollama_url
    return {"qdrant": _check_url("qdrant_url", cfg.get("qdrant_url")),
            "ollama": _check_url("Ollama URL", ingest_ollama_url(cfg))}


def origin(url: str) -> str:
    """``scheme://host:port`` of a validated URL, port always explicit: the part
    of an endpoint a person must recognise."""
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}:{port}"


def safe_text(value) -> str:
    """``value`` as is when it is plain printable ASCII, else its ``repr``: for
    config-derived text printed to a terminal."""
    s = str(value)
    return s if s and all(32 <= ord(ch) <= 126 for ch in s) else repr(s)


def show(url) -> str:
    """An endpoint for display: its origin, then the full URL escaped."""
    try:
        checked = _check_url("endpoint", url)
    except EndpointError:
        return f"(invalid) {safe_text(url)}"
    full = safe_text(checked)
    o = origin(checked)
    return o if full in (o, o.rsplit(":", 1)[0]) else f"{o}  (full URL: {full})"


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
    try:
        cur = endpoints(cfg)
    except EndpointError:
        return STALE, rec               # nothing approvable: no approval covers it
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


def check_bound(cfg: dict, repo_root: Path | str, expected: tuple[str, str]) -> str | None:
    """For the index run a hook started: ``None`` when ``cfg`` (the config this
    process loaded and will index with) is approved AND names exactly the
    endpoints ``expected`` (those the hook approved before spawning it); else why
    not. Binds the consent check to the config actually used, so a config edited
    between the hook's check and this run cannot redirect the upload."""
    try:
        cur = endpoints(cfg)
    except EndpointError as e:
        return str(e)
    if (cur["qdrant"], cur["ollama"]) != tuple(expected):
        return "the project's endpoints changed after the hook checked its approval"
    if approved_at(cfg, repo_root) is None:
        return "automatic session indexing is not approved for this project's endpoints"
    return None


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
        return (f"approved {safe_text(rec.get('approved', ''))} for Qdrant "
                f"{show(rec['qdrant'])}, Ollama {show(rec['ollama'])}")
    if state == STALE:
        return ("approval is stale: endpoints changed since it was given "
                f"(was Qdrant {show(rec.get('qdrant'))}, Ollama {show(rec.get('ollama'))}); "
                "run `carta sessions approve`")
    return "not approved on this machine; run `carta sessions approve`"


HINT = ("Carta: session memory is on in this repo's config but not approved on this "
        "machine; nothing is indexed. Run `carta sessions approve` to allow it.")
STALE_HINT = ("Carta: this repo's session endpoints changed since you approved them; "
              "nothing is indexed. Run `carta sessions approve` to re-approve.")
