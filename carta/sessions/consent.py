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
import re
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


# The port each consumer uses when the URL names none. qdrant-client defaults to
# 6333 whatever the scheme (QdrantRemote: ``port=6333`` unless the URL has one);
# Carta's Ollama calls are plain ``requests`` calls to ``{url}/api/...``, so the
# scheme's own port.
QDRANT = "qdrant"
OLLAMA = "ollama"
_HOSTNAME_RE = re.compile(r"[A-Za-z0-9.-]+")


def _default_port(service: str, scheme: str) -> int:
    if service == QDRANT:
        return 6333
    return 443 if scheme == "https" else 80


def _check_url(name: str, raw, service: str = OLLAMA, *, host_re=_HOSTNAME_RE) -> str:
    """``raw`` as a canonical bare origin ``scheme://host:port``, or ``EndpointError``.

    The approval prompt shows these URLs to a person who decides on what they see,
    and the URL comes from a file the repository's author wrote. Every parser
    quirk between this check and the HTTP clients is a way to approve one host and
    reach another (e.g. qdrant-client urljoins ``http://ok:6333//evil:6333/x`` to
    ``evil``). So only a bare origin is accepted: ``scheme://host[:port]`` with at
    most one trailing ``/``, and no path, query, fragment, userinfo, backslash or
    ``%``; a host in ``[A-Za-z0-9.-]`` or a bracketed IPv6 literal; port not 0; no
    whitespace, control, non-printable or non-ASCII characters; http(s) only; and
    urllib3's ``parse_url`` (what qdrant-client and requests use) must agree on
    scheme, host and port. The port each consumer uses when none is given is made
    explicit (Qdrant 6333, Ollama the scheme's), so ``http://h`` and
    ``http://h:6333`` are one Qdrant endpoint. Hook-started indexing then talks to
    this canonical origin, not to the config string (``check_bound``).
    """
    import ipaddress
    from urllib.parse import urlsplit
    if not isinstance(raw, str) or not raw.strip():
        raise EndpointError(f"{name} is not set")
    if any(not (33 <= ord(ch) <= 126) for ch in raw.strip()):
        raise EndpointError(f"{name} contains whitespace, control, non-printable or "
                            f"non-ASCII characters: {raw!r}")
    url = raw.strip()
    if url.endswith("/"):
        url = url[:-1]                  # one trailing slash, no more
    if "\\" in url:
        raise EndpointError(f"{name} must not contain a backslash: {raw!r}")
    if "@" in url:
        raise EndpointError(f"{name} must not carry userinfo (user@host): {raw!r}")
    if "#" in url:
        raise EndpointError(f"{name} must not carry a fragment (#...): {raw!r}")
    if "?" in url:
        raise EndpointError(f"{name} must not carry a query (?...): {raw!r}")
    if "%" in url:
        raise EndpointError(f"{name} must not contain '%': {raw!r}")
    if "://" not in url:
        raise EndpointError(f"{name} is missing http:// or https:// in front: {raw!r}")
    try:
        parts = urlsplit(url)
        port = parts.port               # raises on a malformed port
    except ValueError as e:
        raise EndpointError(f"{name} is not a valid URL ({e}): {raw!r}") from None
    if parts.path or parts.query or parts.fragment:
        raise EndpointError(f"{name} must be a bare origin (scheme://host[:port]) with "
                            f"no path: {raw!r}")
    if parts.scheme not in ("http", "https"):
        raise EndpointError(f"{name} must be an http:// or https:// URL: {raw!r}")
    host = parts.hostname or ""
    if not host:
        raise EndpointError(f"{name} has no host: {raw!r}")
    if "%" in parts.netloc:
        raise EndpointError(f"{name} must not percent-encode its host or carry an "
                            f"IPv6 zone: {raw!r}")
    if parts.username is not None or parts.password is not None:
        raise EndpointError(f"{name} must not carry userinfo (user@host): {raw!r}")
    if "[" in parts.netloc:
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise EndpointError(f"{name} has an invalid IPv6 host: {raw!r}") from None
        shown_host = f"[{host}]"
    elif host_re.fullmatch(host):
        shown_host = host
    else:
        raise EndpointError(f"{name} has a host outside [A-Za-z0-9.-]: {raw!r}")
    if port is not None and port == 0:
        raise EndpointError(f"{name} must not use port 0: {raw!r}")
    try:
        from urllib3.util import parse_url
        u3 = parse_url(url)
    except Exception as e:
        raise EndpointError(f"{name} is not a valid URL ({e}): {raw!r}") from None
    if ((u3.scheme or "").lower() != parts.scheme or (u3.host or "").lower() != shown_host
            or u3.port != port):
        raise EndpointError(f"{name} parses differently in the HTTP client: {raw!r}")
    if port is None:
        port = _default_port(service, parts.scheme)
    # Connecting to the unspecified address reaches this machine, but a proxy would
    # connect to it on its own side.
    shown_host = {"0.0.0.0": "127.0.0.1", "[::]": "[::1]"}.get(shown_host, shown_host)
    return f"{parts.scheme}://{shown_host}:{port}"


def canonical_origin(url, service: str = OLLAMA) -> str | None:
    """``url`` as a strict canonical origin (``_check_url``), or ``None`` when it is
    not a bare origin. ``carta.auth`` binds credentials to this."""
    try:
        return _check_url("endpoint", url, service)
    except EndpointError:
        return None


def is_loopback_origin(url: str) -> bool:
    """Whether a canonical origin is this machine: exactly ``localhost``, or a loopback
    IP address. No name lookup, so ``box.localhost`` is not (it can resolve anywhere)."""
    import ipaddress
    from urllib.parse import urlsplit
    host = urlsplit(url).hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def endpoints(cfg: dict) -> dict:
    """Where indexing would send this project's session records, validated and in
    canonical form (``EndpointError`` when one cannot be approved; see
    ``_check_url``)."""
    from carta.config import ingest_ollama_url
    return {"qdrant": _check_url("qdrant_url", cfg.get("qdrant_url"), QDRANT),
            "ollama": _check_url("Ollama URL", ingest_ollama_url(cfg), OLLAMA)}


def origin(url: str, service: str = OLLAMA) -> str:
    """``scheme://host:port`` of a validated URL, with the port the consumer uses
    (see ``_default_port``): the part of an endpoint a person must recognise."""
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    port = parts.port if parts.port is not None else _default_port(service, parts.scheme)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}:{port}"


def safe_text(value) -> str:
    """``value`` as is when it is plain printable ASCII, else its ``repr``: for
    config-derived text printed to a terminal."""
    s = str(value)
    return s if s and all(32 <= ord(ch) <= 126 for ch in s) else repr(s)


def show(url, service: str = OLLAMA) -> str:
    """An endpoint for display: its origin, then the full URL escaped."""
    try:
        checked = _check_url("endpoint", url, service)
    except EndpointError:
        return f"(invalid) {safe_text(url)}"
    o = origin(checked, service)
    return o if checked == o else f"{o}  (full URL: {safe_text(checked)})"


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


def check_bound(cfg: dict, repo_root: Path | str,
                expected: tuple[str, str]) -> tuple[dict | None, str | None]:
    """For an index run a hook started: ``(cfg_to_index_with, None)`` when ``cfg``
    (the config this process just loaded) is approved and names exactly the
    endpoints ``expected`` (those the hook checked before spawning it), else
    ``(None, why)``.

    The returned config is a copy whose ``qdrant_url`` and Ollama URLs are the
    canonical origins stored in the approval, not the repository's strings: the
    repository config is only compared with the approval, so no difference between
    this validator and an HTTP client's URL parser can send data elsewhere.
    """
    import copy
    try:
        cur = endpoints(cfg)
    except EndpointError as e:
        return None, str(e)
    if (cur["qdrant"], cur["ollama"]) != tuple(expected):
        return None, "the project's endpoints changed after the hook checked its approval"
    try:
        state, rec = status(cfg, repo_root)
    except Exception as e:
        return None, str(e)
    if state != APPROVED or (rec["qdrant"], rec["ollama"]) != tuple(expected):
        return None, "automatic session indexing is not approved for this project's endpoints"
    from carta import trust
    from carta.config import Endpoint
    if trust.problems(cfg):
        return None, trust.REFUSED
    source = trust.source_of(cfg)       # never None: that would mean "typed by a person"
    bound = copy.deepcopy(cfg)
    bound["qdrant_url"] = Endpoint(rec["qdrant"], source)
    embed = bound.setdefault("embed", {})
    # Both Ollama keys (written, not read: see carta.config's URL helpers).
    ollama = Endpoint(rec["ollama"], source)
    embed.update({"ollama_url": ollama, "ingest_ollama_url": ollama})
    return bound, None


def approve(cfg: dict, repo_root: Path | str, *, now: float | None = None) -> dict:
    """Record consent for this project's current endpoints, and trust those servers
    (``carta.trust``): agreeing to send transcripts there answers that question too.
    Returns the record."""
    from carta import trust
    key = project_key(repo_root)
    now = time.time() if now is None else now
    rec = {**endpoints(cfg), "approved_at": now,
           "approved": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)),
           "project_name": str(cfg.get("project_name") or "")}
    projects = load_approvals()
    projects[key] = rec
    _save(projects)
    trust.trust_origins([rec["qdrant"], rec["ollama"]], via="carta sessions approve")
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
                f"{show(rec['qdrant'], QDRANT)}, Ollama {show(rec['ollama'], OLLAMA)}")
    if state == STALE:
        return ("approval is stale: endpoints changed since it was given "
                f"(was Qdrant {show(rec.get('qdrant'), QDRANT)}, "
                f"Ollama {show(rec.get('ollama'), OLLAMA)}); "
                "run `carta sessions approve`")
    return "not approved on this machine; run `carta sessions approve`"


HINT = ("Carta: session memory is on in this repo's config but not approved on this "
        "machine; nothing is indexed. Run `carta sessions approve` to allow it.")
STALE_HINT = ("Carta: this repo's session endpoints changed since you approved them; "
              "nothing is indexed. Run `carta sessions approve` to re-approve.")
