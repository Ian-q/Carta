"""Which servers this machine has been told it may talk to, and for which projects.

``.carta/config.yaml`` is usually committed, so whoever controls a repository chooses
the servers in it. Without a check, opening a cloned repository would send the user's
prompts to its Ollama, and a config naming the user's own Qdrant and another project's
``project_name`` would read that project's text. So Carta asks once per server and
keeps the answer in ``<carta home>/trust.json`` (0600), outside every repository.

The rules, all applied to the config object in use (``carta.config.Endpoint`` carries
its config, so nothing is read again between check and use):

1. A server on this machine (``localhost`` or a loopback IP address) is trusted.
   Any other origin needs an entry in the store.
2. Every server a config names must be trusted before anything is sent to any of them.
   Text read from a trusted Qdrant can therefore only go to trusted servers, whichever
   feature would have carried it.
3. The project itself needs an approval, keyed by its main checkout, when its
   ``project_name`` belongs to another checkout on this machine (``names``), when a
   saved key would be sent, or when it reads other projects (``cross_project_recall``).

``check`` enforces them. ``carta.backend`` and ``carta.qdrant`` call it for every
request, so no caller can forget. Automatic paths (hooks, MCP tools, ``--if-due``) ask
``problems`` first, to stay quiet. Only ``gate``, for commands a person types, prompts
or reads ``CARTA_TRUSTED_ORIGINS``.

Store: ``{"version", "offered", "origins": {origin: {...}}, "projects": {main checkout:
{"configs": {project_name: {...}}}}, "names": {name: {"owner": main checkout}}}``. Keys this version does not know are kept, so a
later one can add per-project entries (such as a trusted docs folder).
"""
from __future__ import annotations

import json
import os
import re
import stat
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from carta.config import (
    SERVER_KEYS, ConfigSource, Endpoint, name_problem, same_name_key, with_scheme,
)
from carta.sessions.consent import (
    OLLAMA, QDRANT, EndpointError, _check_url, is_loopback_origin, safe_text,
)

TRUST_FILE = "trust.json"
VERSION = 1
ENV_VAR = "CARTA_TRUSTED_ORIGINS"

# Origins trusted for this process only: CARTA_TRUSTED_ORIGINS, read by ``gate``.
_process_origins: set[str] = set()

# Shown by hooks and MCP tools. Deliberately names no server: this text can reach
# Claude's context, and the host name is the repository author's to choose.
NOTICE = ("Carta: this repo's config names a server or project this machine has not "
          "approved, so nothing was sent and recall is off here. Run `carta trust` in a "
          "terminal to see it and decide.")
REFUSED = ("this repo's config names a server or project this machine has not approved, "
           "so nothing was sent. A person can review it by running `carta trust` in this "
           "project.")


class UntrustedServer(RuntimeError):
    """A request that was not sent. The message names no server (see ``NOTICE``)."""

    def __init__(self, found: list["Problem"] | None = None, message: str = REFUSED):
        super().__init__(message)
        self.problems = found or []


@dataclass(frozen=True)
class Problem:
    """One reason a config may not be used. ``kind``: ``server`` (an origin nobody
    approved), ``project`` (the project needs approval), ``invalid`` (nothing to
    approve: the config has to change), or ``store`` (``trust.json`` cannot be read). ``text`` is for a person's terminal."""
    kind: str
    text: str
    origin: str | None = None


# ---------------------------------------------------------------------------
# URLs
# ---------------------------------------------------------------------------

_PATH_RE = re.compile(r"(?:/[A-Za-z0-9._~-]+)+")
_HOST_RE = re.compile(r"[A-Za-z0-9._-]+")   # `_` too: container service names have it


def _origin(name: str, url, service: str) -> str:
    return _check_url(name, url, service, host_re=_HOST_RE)


def split_url(service: str, url, name: str = "the URL") -> tuple[str, str]:
    """``(canonical origin, path)``; ``EndpointError`` when the URL is not acceptable.

    The origin goes through the strict parser. A plain path prefix (a server behind a
    reverse proxy) is allowed here, unlike for keys and session approval, but only
    ordinary segments: no ``//``, ``.`` or ``..``.
    """
    raw = with_scheme(service, str(url)) if isinstance(url, str) else url
    path = ""
    if isinstance(raw, str):
        m = re.fullmatch(r"(https?://[^/]+)(/.+?)/?", raw, re.I)
        if m and _PATH_RE.fullmatch(m[2]) and not {".", ".."} & set(m[2].split("/")):
            raw, path = m[1], m[2]
    return _origin(name, raw, service), path


def typed(url) -> Endpoint:
    """Mark ``url`` as one a person typed, not one read from a config."""
    return url if isinstance(url, Endpoint) else Endpoint(str(url))


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------

_cache: dict[str, tuple] = {}


def _read_json(path: Path, *, private: bool = False) -> tuple[dict | None, str | None]:
    """``(data, problem)``; ``(None, None)`` when there is no file. Parsed again only
    when the file changes: this runs for every request and every prompt. ``private``
    refuses a file other users can access."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None, None
    except OSError as e:
        return {}, f"{path} cannot be read ({e.strerror or type(e).__name__})"
    if private and os.name == "posix":
        if stat.S_IMODE(st.st_mode) & 0o077:
            return {}, (f"{path} ignored: other users can access it "
                        f"(fix: chmod 600 {path})")
        if st.st_uid != os.getuid():
            return {}, f"{path} ignored: it belongs to another user"
    sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    hit = _cache.get(str(path))
    if hit and hit[0] == sig:
        return hit[1], None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError
    except (OSError, ValueError):
        return {}, (f"{path} ignored: not valid JSON (fix: correct it, or delete it and "
                    "answer again)")
    _cache[str(path)] = (sig, data)
    return data, None


def store_path() -> Path:
    from carta.registry import carta_home
    return carta_home() / TRUST_FILE


def _section(data: dict, name: str) -> dict:
    value = data.get(name)
    return value if isinstance(value, dict) else {}


def _names_ok(data: dict) -> bool:
    if "names" not in data:
        return "names_seeded" not in data
    names = data["names"]
    return isinstance(names, dict) and all(
        isinstance(rec, dict) and isinstance(rec.get("owner", 0), (str, type(None)))
        for rec in names.values())


def _load() -> tuple[dict, str | None]:
    """``(store, problem)``. Before the store exists, the servers approved with
    ``carta sessions approve`` count: a person agreed to send transcripts there."""
    from carta.registry import deleted, mark_seen
    path = store_path()
    data, problem = _read_json(path, private=True)
    if data is not None:
        mark_seen(path)
        if not problem and not _names_ok(data):
            problem = (f"{path} ignored: its list of project names is damaged (fix: correct "
                       "it, or delete the file and answer again)")
        return ({} if problem else data), problem
    if deleted(path):                   # not a fresh install: forget nothing silently
        return {"names_unknown": True}, None
    from carta.sessions.consent import load_approvals
    origins = {}
    for rec in load_approvals().values():
        for service in (QDRANT, OLLAMA):
            url = rec.get(service) if isinstance(rec, dict) else None
            try:
                origins[_check_url("", url, service)] = {"via": "carta sessions approve"}
            except EndpointError:
                pass
    return {"origins": origins}, None


@contextmanager
def _updating():
    """The store, to change in place; written atomically (0600) on exit, one writer at
    a time. Raises ``RuntimeError`` rather than overwrite a file it would not read."""
    from carta.registry import locked, write_json
    path = store_path()
    with locked(path):
        data, problem = _load()
        if problem:
            raise RuntimeError(problem)
        data = json.loads(json.dumps(data))     # never edit the cached copy
        for name in ("origins", "projects", "names"):
            data[name] = _section(data, name)
        yield data
        data["version"] = VERSION
        write_json(path, data)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def is_trusted(origin: str) -> bool:
    """Whether a canonical origin may be contacted from this machine."""
    return (is_loopback_origin(origin) or origin in _process_origins
            or origin in _section(_load()[0], "origins"))


def trust_origins(origins, *, via: str) -> None:
    """Record canonical origins as trusted. Loopback ones need no entry."""
    new = [o for o in origins if not is_loopback_origin(o)]
    if new:
        with _updating() as data:
            for o in new:
                data["origins"].setdefault(o, {"trusted_at": _now(), "via": via})


# ---------------------------------------------------------------------------
# Projects
# ---------------------------------------------------------------------------

def _read_line(path: str) -> str:
    if not os.path.isfile(path):        # a pipe would block the prompt hook
        raise OSError("not a regular file")
    with open(path, encoding="utf-8") as f:
        return f.read(4096).strip()


def _main_of_worktree(top: str, dotgit: str) -> str | None:
    """The main checkout of the linked worktree at ``top``. A ``.git`` file alone proves
    nothing (an unpacked archive can contain one naming somebody's repository), so that
    repository must list this worktree too."""
    try:
        line = _read_line(dotgit)
        if not line.startswith("gitdir:"):
            return None
        gitdir = os.path.realpath(os.path.join(top, line[len("gitdir:"):].strip()))
        common = os.path.realpath(os.path.join(
            gitdir, _read_line(os.path.join(gitdir, "commondir"))))
        back = os.path.join(gitdir, _read_line(os.path.join(gitdir, "gitdir")))
        if (os.path.dirname(gitdir) == os.path.join(common, "worktrees")
                and os.path.realpath(back) == os.path.realpath(dotgit)):
            # A bare repository has no main checkout: its own folder stands for it.
            return os.path.dirname(common) if os.path.basename(common) == ".git" else common
    except (OSError, ValueError):
        pass
    return None


@lru_cache(maxsize=1024)
def project_key(root: str) -> str:
    """The project at ``root``: its directory in the main checkout, resolved, so every
    linked worktree shares one approval. Reads files only: a git process would cost more
    than the rest of the check, on every prompt."""
    here = os.path.realpath(root)
    top = here
    while True:
        dotgit = os.path.join(top, ".git")
        if os.path.isdir(dotgit):
            return here
        if os.path.isfile(dotgit):
            main = _main_of_worktree(top, dotgit)
            return os.path.normpath(os.path.join(main, os.path.relpath(here, top))) \
                if main else here
        if os.path.dirname(top) == top:
            return here
        top = os.path.dirname(top)


# --- whose project name it is ---
#
# ``names`` in the store: ``{same_name_key(name): {"name", "owner": project key or None,
# "claimants": [...]}}``. An entry is written when a project was allowed to use the name,
# never because it asked. ``owner`` is None while several checkouts have an equal claim.
# ``names_unknown``: this file or the registry was deleted, so a name without an entry may
# be somebody's, and is asked about.
# Another project needs approval even when the owner's folder is gone: it may have moved.

_WORKTREE_DIRS = (".claude/worktrees/", ".worktrees/", "worktrees/")


_DELETED = "its record of project names was deleted"


def _registry_names(unknown: bool) -> tuple[dict, str | None]:
    """``(names, problem)``: the first entries, from the projects registered before Carta
    kept them. A name that several projects had, or that a folder now gone had, is left
    without an owner, so each of them is asked about. So is every name when the store was
    deleted (``unknown``): by then the registry lists refused projects too."""
    from carta.registry import _read, mark_seen, registry_path
    data, problem = _read()
    if problem:
        mark_seen(registry_path())      # its deletion must not look like a fresh install
        return {}, problem
    paths: dict[str, list[str]] = {}
    shown: dict[str, str] = {}
    for path, entry in data["projects"].items():
        name = entry.get("name") if isinstance(entry, dict) else None
        if isinstance(name, str) and not name_problem(name):
            paths.setdefault(same_name_key(name), []).append(path)
            shown.setdefault(same_name_key(name), name)
    out = {}
    for fold, found in paths.items():
        live = {project_key(p) for p in found if _in_place(p)}
        # A deleted worktree elsewhere is asked about: a planted .git can list any path.
        gone = {p for p in found if not _in_place(p)
                and not any(p.startswith(os.path.join(key, d)) for key in live
                            for d in _WORKTREE_DIRS)}
        claimants = sorted(live | gone)
        out[fold] = {"name": shown[fold], "since": _now(),
                     "owner": claimants[0] if len(claimants) == 1 and not unknown else None,
                     "claimants": claimants}
    return out, None


def _in_place(path: str) -> bool:
    """Whether the project (or the bare repository standing for it) is still there."""
    if os.path.exists(os.path.join(path, ".carta", "config.yaml")):
        return True
    while not os.path.isdir(path) and os.path.dirname(path) != path:
        path = os.path.dirname(path)
    return (os.path.isfile(os.path.join(path, "HEAD"))
            and os.path.isdir(os.path.join(path, "objects")))


def _seed(data: dict) -> None:
    from carta.registry import deleted, registry_path
    if data.get("names_seeded") is not True:
        names, problem = _registry_names(data.get("names_unknown") is True)
        if problem is None:
            for fold, rec in names.items():
                data["names"].setdefault(fold, rec)
            data["names_seeded"] = True
            if deleted(registry_path()):
                data["names_unknown"] = True


def seed_names() -> None:
    """Fill ``names`` from the registry, once. Does nothing while that is damaged."""
    data, problem = _load()
    if not problem and data.get("names_seeded") is not True:
        with _updating() as data:
            _seed(data)


def _name_record(name: str) -> tuple[dict, str | None]:
    """``(entry for name or {}, why it is unknown)``."""
    fold = same_name_key(name)
    if _load()[0].get("names_seeded") is not True:
        try:
            seed_names()
        except (OSError, RuntimeError):
            pass                        # not writable: work it out each time
    data = _load()[0]
    rec = _section(_section(data, "names"), fold)
    problem = None
    if data.get("names_seeded") is not True:
        from carta.registry import deleted, registry_path
        names, problem = _registry_names(data.get("names_unknown") is True)
        rec = rec or names.get(fold, {})
        data = {**data, "names_unknown": data.get("names_unknown") or deleted(registry_path())}
    if rec:
        return rec, None
    if data.get("names_unknown") and not problem:
        problem = _DELETED
    return {}, problem


def _name_reason(name: str, key: str) -> str | None:
    """Why ``name`` is not simply the project ``key``'s to use, or ``None``."""
    rec, unknown = _name_record(name)
    shown = f"the project name {safe_text(name)}"
    if unknown:
        return f"Carta cannot tell which project {shown[4:]} belongs to: {unknown}"
    owner = rec.get("owner")
    if not rec or owner == key:
        return None
    if isinstance(owner, str):
        if _in_place(owner):
            return (f"{shown} belongs to {safe_text(owner)}. A yes lets this one read and change "
                    "that project's data too. If that folder is not your project, first run "
                    "`carta trust --revoke` in it")
        return (f"{shown} belongs to {safe_text(owner)}, which is not there now. Say yes only "
                "if you moved that project here, or no longer need it")
    others = [safe_text(p) + ("" if _in_place(p) else " (not there now)")
              for p in map(str, rec.get("claimants") or []) if p != key]
    if not others and rec.get("withdrawn"):
        return f"your approval of {shown} here was withdrawn"
    if not others:
        return f"Carta cannot tell which project {shown[4:]} belongs to: {_DELETED}"
    return f"{shown} has also been used by {', '.join(others)}"


def _take(data: dict, name: str, key: str) -> None:
    """Give ``key`` the name, unless it belongs to a project that is still there."""
    rec = data["names"].get(same_name_key(name))
    owner = rec.get("owner") if isinstance(rec, dict) else None
    if not isinstance(owner, str) or (owner != key and not _in_place(owner)):
        data["names"][same_name_key(name)] = {"name": name, "owner": key, "since": _now()}


def claim(cfg: dict) -> None:
    """Record that this project's name is its own, the first time it is used where that
    is allowed. Does nothing for a refused project or a name somebody has, and writes only
    when there is no entry: the prompt hook calls it every time. Never raises."""
    try:
        source = source_of(cfg)
        if source.root and not _source_problems(source):
            claim_name(source.root, source.project_name)
    except Exception:
        pass


def claim_name(root, name: str) -> None:
    """``claim`` without a config: the caller has checked ``name_taken``."""
    if _name_record(name) == ({}, None):
        with _updating() as data:
            _seed(data)
            if same_name_key(name) not in data["names"] and not data.get("names_unknown"):
                _take(data, name, project_key(str(root)))


def take_name(root, name: str) -> None:
    """After a person said yes: the name is this project's if its owner is gone."""
    with _updating() as data:
        _seed(data)
        _take(data, name, project_key(str(root)))


def _servers(source: ConfigSource) -> tuple[list[tuple[str, str, str]], list[Problem]]:
    """``([(service, config key, origin)], problems with the URLs themselves)``."""
    rows, bad = [], []
    for service, key, url in source.servers:
        try:
            rows.append((service, key, split_url(service, url, key)[0]))
        except EndpointError as e:
            bad.append(Problem("invalid", str(e)))
    return rows, bad


def _project_reasons(source: ConfigSource, key: str, rows) -> list[str]:
    """Why this project needs an approval of its own, for a person to read."""
    from carta import auth
    out = []
    taken = _name_reason(source.project_name, key)
    if taken:
        out.append(taken)
    keyed = {(c.service, c.origin) for c in auth.all_saved() if c.sendable}
    used = sorted({origin for service, _k, origin in rows if (service, origin) in keyed})
    if used:
        out.append(f"it would use your saved key for {', '.join(used)}")
    if source.shared:
        out.append("it searches the other projects on its Qdrant (cross_project_recall)")
    return out


def _approved(source: ConfigSource, key: str, rows) -> bool:
    entry = _section(_section(_load()[0], "projects"), key)
    rec = _section(entry, "configs").get(source.project_name)
    if not isinstance(rec, dict) or not isinstance(rec.get("servers"), list):
        return False
    return ({origin for _s, _k, origin in rows} <= set(map(str, rec["servers"]))
            and (not source.shared or rec.get("shared") is True))


def source_of(cfg: dict) -> ConfigSource:
    """The source ``load_config`` recorded, or one made from a hand-built config
    (which has no project, so it is never sent a key)."""
    url = cfg.get("qdrant_url")
    if isinstance(url, Endpoint) and url.source is not None:
        return url.source
    from carta.config import _nested
    found = [(s, ".".join(path), _nested(cfg, path)) for s, path in SERVER_KEYS]
    return ConfigSource("", str(cfg.get("project_name") or ""),
                        tuple(row for row in found if isinstance(row[2], str) and row[2].strip()))


def _source_problems(source: ConfigSource) -> list[Problem]:
    rows, found = _servers(source)
    problem = _load()[1]
    if problem and (source.root or any(not is_loopback_origin(r[2]) for r in rows)):
        return [*found, Problem("store", problem)]
    seen = set()
    for _service, _key, origin in rows:
        if origin not in seen and not is_trusted(origin):
            found.append(Problem("server", origin, origin))
        seen.add(origin)
    if not source.root:
        return found
    bad_name = name_problem(source.project_name)
    if bad_name:
        found.append(Problem("invalid", f"project_name {safe_text(source.project_name)} "
                                        f"cannot be used: {bad_name}. Change it in "
                                        ".carta/config.yaml; if documents were embedded under "
                                        "the old name, run `carta embed --repair` afterwards"))
        return found
    key = project_key(source.root)
    if not _approved(source, key, rows):
        found += [Problem("project", r) for r in _project_reasons(source, key, rows)]
    return found


def problems(cfg: dict) -> list[Problem]:
    """Everything that stops ``cfg`` from being used; empty when it may be. Reads local
    files only, never the network."""
    return _source_problems(source_of(cfg))


def name_taken(root, name: str, service: str, url) -> str | None:
    """For a write under ``name`` that no config vouches for (``carta import``): why it is
    not for the project at ``root`` to use, or ``None`` when it is free, its own, or
    approved for it on this server."""
    key = project_key(str(root))
    taken = _load()[1] or _name_reason(name, key)
    if taken is None:
        return None
    entry = _section(_section(_load()[0], "projects"), key)
    servers = _section(_section(entry, "configs"), name).get("servers")
    if isinstance(servers, list) and split_url(service, url)[0] in servers:
        return None
    return taken


def approve_project(cfg: dict) -> None:
    """Let this project use its name, any saved keys, and its servers as they are now."""
    # The name becomes its own too, unless a project that is still there has it.
    source = source_of(cfg)
    rows, _bad = _servers(source)
    with _updating() as data:
        _seed(data)
        _take(data, source.project_name, project_key(source.root))
        entry = data["projects"].setdefault(project_key(source.root), {})
        entry.setdefault("configs", {})[source.project_name] = {
            "servers": sorted({origin for _s, _k, origin in rows}),
            "shared": source.shared, "approved_at": _now()}


# ---------------------------------------------------------------------------
# Enforcement (carta.backend, carta.qdrant, carta.hook.reach)
# ---------------------------------------------------------------------------

def check(service: str, url) -> str:
    """The URL to contact for ``url``: canonical origin plus path. Raises
    ``UntrustedServer`` when it, or the config it came from, may not be used."""
    source = getattr(url, "source", None)
    if source is not None:
        found = _source_problems(source)
        if found:
            raise UntrustedServer(found)
    try:
        origin, path = split_url(service, url)
    except EndpointError as e:
        raise UntrustedServer([Problem("invalid", str(e))]) from None
    if not is_trusted(origin):
        raise UntrustedServer([Problem("server", origin, origin)])
    if not isinstance(url, Endpoint):
        from carta import auth
        cred = auth.saved_for(service, url)
        if cred is not None and cred.sendable:
            raise UntrustedServer(message=(
                f"a key is saved for this {service} server, but this request does not say "
                "which project it is for, so it was not sent (a bug in Carta)"))
    return origin + path


# ---------------------------------------------------------------------------
# Asking a person
# ---------------------------------------------------------------------------

_ROLES = {
    "qdrant_url": "Qdrant: stores your document text and answers searches",
    "embed.ollama_url": "Ollama: receives your prompts and searches",
    "embed.ingest_ollama_url": "Ollama: receives document text",
    "search.rerank.llm_ollama_url": "Ollama: receives searches and the text found",
    "hooks.stale_scan.ollama_url": "Ollama: receives document text",
}


def _say(text: str = "") -> None:
    """Prompts and notes go to stderr, so ``carta search ... > file`` still can ask."""
    print(text, file=sys.stderr, flush=True)


def interactive() -> bool:
    try:
        return sys.stdin.isatty() and sys.stderr.isatty()
    except (AttributeError, ValueError):
        return False


def _confirm(question: str) -> bool | None:
    """The answer; ``None`` (as good as no) when the input ended without one."""
    print(f"{question} [y/N] ", end="", file=sys.stderr, flush=True)
    try:
        return input().strip().lower() in ("y", "yes")
    except (EOFError, OSError):
        _say("")
        return None


def _server_lines(rows) -> list[str]:
    """One line per server not on this machine: its origin, then what it is used for."""
    uses: dict[str, list[str]] = {}
    for _service, key, origin in rows:
        if not is_loopback_origin(origin) and _ROLES[key] not in uses.setdefault(origin, []):
            uses[origin].append(_ROLES[key])
    width = max(map(len, uses), default=0)
    return [f"  {o:<{width}}  {'; '.join(u)}" for o, u in sorted(uses.items())]


def describe(cfg: dict, found: list[Problem]) -> list[str]:
    """What a person has to decide about ``cfg``, or fix in it."""
    source = source_of(cfg)
    rows, _bad = _servers(source)
    wanted = {p.origin for p in found if p.kind == "server"}
    lines = []
    if wanted:
        lines += ["This project's config sends data to servers this machine does not trust yet:",
                  "", *_server_lines([r for r in rows if r[2] in wanted]), ""]
    reasons = [p.text for p in found if p.kind == "project"]
    if reasons:
        lines += [f"The project in {safe_text(project_key(source.root))} needs your approval:",
                  *(f"  - {r}" for r in reasons), ""]
    invalid = [p.text for p in found if p.kind == "invalid"]
    if invalid:
        lines += ["Carta cannot use this config until it is corrected:",
                  *(f"  - {t}" for t in invalid), ""]
    lines += [f"Carta cannot read what you approved: {p.text}" for p in found
              if p.kind == "store"]
    return lines


def _cannot_ask(found: list[Problem]) -> bool:
    return any(p.kind in ("invalid", "store") for p in found)


def ask(cfg: dict, *, yes: bool = False, via: str = "asked") -> bool:
    """Show what ``cfg`` needs and record a yes. Returns whether it may be used now."""
    found = problems(cfg)
    if not found:
        return True
    for line in describe(cfg, found):
        _say(line)
    if _cannot_ask(found):
        return False
    servers = [p.origin for p in found if p.kind == "server"]
    project = any(p.kind == "project" for p in found)
    if servers and project:
        question = "Trust these servers on this machine, and allow this project to use them?"
    elif servers:
        question = "Trust " + ("them" if len(servers) > 1 else "it") + \
                   " on this machine, for every project?"
    else:
        question = "Allow it?"
    if not yes and not _confirm(question):
        return False
    trust_origins(servers, via=via)
    if project:
        approve_project(cfg)
    return not problems(cfg)


def _names(names: list[str]) -> str:
    shown = ", ".join(safe_text(n) for n in names[:6])
    return shown + (f" and {len(names) - 6} more" if len(names) > 6 else "")


def offer_registered() -> None:
    """Once per machine, at the first interactive command: one question for every server
    and project approval that the projects registered here need. It saves people who
    already use remote servers from one question per project after upgrading."""
    data, problem = _load()
    if problem or data.get("offered"):
        return
    from carta.config import load_config
    from carta.registry import load_registry
    servers: dict[str, set[str]] = {}
    projects: dict[str, tuple[dict, list[str], str]] = {}
    for entry in load_registry():
        try:
            cfg = load_config(Path(entry["path"]) / ".carta" / "config.yaml")
            found = problems(cfg)
        except Exception:
            continue
        if _cannot_ask(found):
            continue                    # its own command says what to correct
        for p in found:
            if p.kind == "server":
                servers.setdefault(p.origin, set()).add(cfg["project_name"])
        reasons = [p.text for p in found if p.kind == "project"]
        if reasons:
            key = project_key(entry["path"])
            projects[f"{key}\0{cfg['project_name']}"] = (cfg, reasons, key)
    if servers or projects:
        _say("Carta now asks before it uses a server on another machine, because a cloned "
             "repo's config\ncan name any server. This is asked once for the projects you "
             "already use here.")
        if servers:
            width = max(map(len, servers))
            _say("\nServers in their configs:")
            for origin, names in sorted(servers.items()):
                _say(f"  {origin:<{width}}  used by {_names(sorted(names))}")
        if projects:
            _say("\nProjects that also need approval:")
            for _cfg, reasons, key in projects.values():
                _say(f"  {safe_text(key)}")
                for r in reasons:
                    _say(f"    - {r}")
        _say("\nAnswer n if you do not recognise one of these; Carta then asks project by "
             "project.")
        yes = _confirm("Trust all of these on this machine?")
        if yes is None:
            return                      # nobody answered: offer it again next time
        if yes:
            trust_origins(servers, via="upgrade question")
            for cfg, _reasons, _key in projects.values():
                approve_project(cfg)
            _say("Saved. `carta trust --list` shows them; `carta trust --revoke URL` "
                 "removes one.\n")
    with _updating() as store:
        store["offered"] = _now()


def _read_env() -> None:
    """Trust the origins in ``CARTA_TRUSTED_ORIGINS`` for this process."""
    for item in re.split(r"[,\s]+", os.environ.get(ENV_VAR, "").strip()):
        if item:
            try:
                _process_origins.add(typed_origin(item))
            except EndpointError as e:
                _say(f"carta: {ENV_VAR}: ignored one entry: {e}")


def gate(cfg: dict | None, *, fatal: bool = True, prompt: bool = True) -> bool:
    """For a command a person typed, before it contacts anything. Asks when there is a
    terminal; otherwise says what to run. Returns whether ``cfg`` may be used; with
    ``fatal`` it exits (status 1) instead of returning ``False``."""
    _read_env()
    can_ask = prompt and interactive()
    if can_ask:
        try:
            offer_registered()
        except (OSError, RuntimeError) as e:
            _say(f"carta: {e}")
    if cfg is None:
        if _load()[1]:
            _say(f"carta: {_load()[1]}")
        return True
    found = problems(cfg)
    if not found or (can_ask and ask(cfg)):
        if fatal:                       # the command will use the servers
            claim(cfg)
        return True
    if _cannot_ask(found):
        for line in [] if can_ask else describe(cfg, found):    # ask() has said it
            _say(line)
        _say("Nothing was sent.")
    elif can_ask:
        _say("Nothing was sent. `carta trust` asks again.")
    elif fatal:
        for line in describe(cfg, found):
            _say(line)
        _say("Nothing was sent. Run `carta trust` in a terminal to decide. For CI and "
             "scripts see\n\"Trusted servers\" in docs/split-host.md.")
    elif prompt:
        _say(f"carta: {REFUSED}")
    if fatal:
        sys.exit(1)
    return False


def gate_url(service: str, url: str) -> Endpoint:
    """``gate`` for a server named on the command line: asks, or exits (status 1)."""
    _read_env()
    try:
        origin, _path = split_url(service, url)
    except EndpointError as e:
        _say(f"Error: {e}")
        sys.exit(1)
    if not is_trusted(origin):
        _say(f"{origin} is on another machine and not trusted yet.")
        if not interactive():
            _say(f"Nothing was sent. Run `carta trust {origin}` first.")
            sys.exit(1)
        if not _confirm("Trust it on this machine, for every project?"):
            _say("Nothing was sent.")
            sys.exit(1)
        trust_origins([origin], via="asked")
    return typed(url)


def trust_init_servers() -> None:
    """``carta init`` writes the servers in ``CARTA_QDRANT_URL`` / ``CARTA_OLLAMA_URL``
    into the new config; choosing them there is the answer to the trust question."""
    for service, var in ((QDRANT, "CARTA_QDRANT_URL"), (OLLAMA, "CARTA_OLLAMA_URL")):
        url = os.environ.get(var)
        if not url:
            continue
        try:
            origin, _path = split_url(service, url, var)
        except EndpointError as e:
            _say(f"carta: {e}")
            continue
        if not is_trusted(origin):
            trust_origins([origin], via=var)
            print(f"Trusted {origin} on this machine (from {var}).")


# ---------------------------------------------------------------------------
# Telling the user once per Claude Code session
# ---------------------------------------------------------------------------

_STAMP_MAX_AGE_S = 7 * 86400


def notice_once(session_id) -> str | None:
    """``NOTICE`` the first time it is asked for in a session, else ``None``. Shared by
    the SessionStart and prompt hooks. Never raises; when it cannot keep track, it says
    it every time rather than never."""
    try:
        name = re.sub(r"[^A-Za-z0-9._-]", "_", str(session_id or "unknown"))[:128]
        folder = store_path().with_name("trust-notices")
        folder.mkdir(parents=True, exist_ok=True)
        now = time.time()
        for old in folder.iterdir():
            if now - old.stat().st_mtime > _STAMP_MAX_AGE_S:
                old.unlink(missing_ok=True)
        try:
            os.close(os.open(folder / f"s-{name}", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            return None                 # already told
    except Exception:
        pass
    return NOTICE


# ---------------------------------------------------------------------------
# `carta trust`
# ---------------------------------------------------------------------------

def typed_origin(url: str) -> str:
    """The origin a person named. The port must be written out: the default differs
    between Qdrant (6333) and Ollama (the scheme's), and trust covers both."""
    origin = _origin("the server", url, OLLAMA)
    if urlsplit(url.strip()).port is None:
        raise EndpointError("the server needs its port, for example "
                            f"{origin.rsplit(':', 1)[0]}:6333 for Qdrant")
    return origin


def add_parser(sub) -> None:
    """Register ``trust`` on the top-level subparsers."""
    p = sub.add_parser(
        "trust", help="Choose which servers on other machines Carta may use",
        description="Choose which servers on other machines Carta may use. A repo's config "
                    "names the servers, but this machine decides: each one is asked about "
                    "once. Servers on this machine are always trusted. With no URL, reviews "
                    "the current project.")
    p.add_argument("urls", nargs="*", metavar="URL", help="A server, as scheme://host:port")
    p.add_argument("--list", action="store_true", help="List trusted servers and approved projects")
    p.add_argument("--revoke", action="store_true",
                   help="Stop trusting URL; with no URL, withdraw this project's approval "
                        "and its claim to its name")
    p.add_argument("--yes", "-y", action="store_true", help="Do not ask for confirmation")


def _project_cfg() -> dict:
    from carta.config import find_config, load_config
    return load_config(find_config())


def _print_list() -> None:
    data, problem = _load()
    if problem:
        _say(f"Warning: {problem}")
    origins, projects = _section(data, "origins"), _section(data, "projects")
    print("Trusted servers (this machine is always trusted):")
    for o, rec in sorted(origins.items()):
        via = rec.get("via") if isinstance(rec, dict) else None
        print(f"  {safe_text(o)}" + (f"  ({safe_text(via)})" if via else ""))
    if not origins:
        print("  none")
    if projects:
        print("Approved projects:")
        for key, entry in sorted(projects.items()):
            for name in sorted(_section(entry if isinstance(entry, dict) else {}, "configs")):
                print(f"  {safe_text(key)}  as {safe_text(name)}")


def _revoke(urls: list[str]) -> None:
    if urls:
        for origin in [typed_origin(u) for u in urls]:
            with _updating() as data:
                had = data["origins"].pop(origin, None) is not None
            if is_loopback_origin(origin):
                print(f"{origin} is on this machine and always trusted.")
            else:
                print(f"No longer trusted: {origin}" if had else f"Was not trusted: {origin}")
        return
    source = source_of(_project_cfg())
    key, fold = project_key(source.root), same_name_key(source.project_name)
    with _updating() as data:
        _seed(data)
        # The name goes too: it is asked about until some project is allowed to have it.
        owned = _section(data["names"], fold).get("owner") == key
        if owned:
            data["names"][fold].update(owner=None, claimants=[key], withdrawn=True)
        had = _section(data["projects"].get(key) or {}, "configs")
        if had:
            del data["projects"][key]["configs"]
            if not data["projects"][key]:
                del data["projects"][key]
    print(f"Withdrew the approval of {safe_text(key)}." if had or owned
          else f"No approval to withdraw for {safe_text(key)}.")


def run(args) -> None:
    """``carta trust [URL ...] [--list] [--revoke] [--yes]``."""
    try:
        if args.list:
            _print_list()
        elif args.revoke:
            _revoke(args.urls)
        elif args.urls:
            origins = [typed_origin(u) for u in args.urls]
            new = [o for o in dict.fromkeys(origins) if not is_trusted(o)]
            for o in origins:
                if o not in new:
                    print(f"Already trusted: {o}")
            if new:
                _need_terminal(args.yes)
                print("Any project on this machine may then send document text, prompts and "
                      "searches to:\n" + "\n".join(f"  {o}" for o in new), flush=True)
                if not args.yes and not _confirm("Trust " + ("them?" if len(new) > 1 else "it?")):
                    print("Nothing changed.")
                    sys.exit(1)
                trust_origins(new, via="carta trust")
                print("Trusted.")
        else:
            cfg = _project_cfg()
            if problems(cfg):
                if not _cannot_ask(problems(cfg)):
                    _need_terminal(args.yes)
                if not ask(cfg, yes=args.yes, via="carta trust"):
                    print("Nothing changed.")
                    sys.exit(1)
                print("Trusted.")
            else:
                claim(cfg)
                rows = _server_lines(_servers(source_of(cfg))[0])
                print("Nothing to decide: " + ("this project's servers are trusted:\n"
                      + "\n".join(rows) if rows else
                      "this project only uses servers on this machine."))
    except (EndpointError, RuntimeError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


def _need_terminal(yes: bool) -> None:
    if not yes and not interactive():
        raise RuntimeError("not a terminal. Run `carta trust` in one, or pass --yes if you "
                           "have checked the servers yourself")
