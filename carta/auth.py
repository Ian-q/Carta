"""Machine-local credentials for a remote Qdrant or Ollama (#192).

``.carta/config.yaml`` is usually committed, so the endpoints in it are written by
whoever controls the repository. A key must therefore never follow the config. Each
credential is saved on this machine for one exact origin (``scheme://host:port``)
and is attached only to requests whose configured URL is that origin:

- ``<carta home>/credentials.json`` (mode 0600), written by ``carta auth set``; or
- ``CARTA_QDRANT_AUTH`` / ``CARTA_OLLAMA_AUTH``, one value holding the origin and the
  key together: ``"https://qdrant.example:6333 KEY"``. A key without an origin is
  ignored, so there is no way to say "send this key wherever the config points".

Origins are parsed by ``carta.sessions.consent.canonical_origin`` (the strict parser
behind ``carta sessions approve``). A URL it refuses (path, userinfo, query, odd
host) never gets a key. A request that does carry one goes to the canonical origin,
not to the config's string, so a difference between URL parsers cannot redirect it.

A key is not sent over plain http to another host unless that origin was saved with
``--allow-http`` (or the variable ends in `` allow-http``).
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import stat
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from carta.sessions.consent import OLLAMA, QDRANT, canonical_origin

SERVICES = (QDRANT, OLLAMA)
ENV_VARS = {QDRANT: "CARTA_QDRANT_AUTH", OLLAMA: "CARTA_OLLAMA_AUTH"}
CREDENTIALS_FILE = "credentials.json"
VERSION = 1
ALLOW_HTTP = "allow-http"
_MAX_KEY = 4096

_warned: set[str] = set()


class CredentialError(ValueError):
    """A credential that cannot be saved. The message never contains the key."""


@dataclass(frozen=True)
class Credential:
    service: str
    origin: str
    key: str = field(repr=False)        # never in a repr, so never in a traceback or log
    allow_http: bool = False
    source: str = "file"                # "file" | "env"

    @property
    def sendable(self) -> bool:
        """False for a non-loopback plain-http origin nobody opted in to."""
        return self.allow_http or _is_private_channel(self.origin)

    def redact(self, body: bytes) -> bytes:
        """``body`` without the key, also where JSON escaped it (``\\"``, ``\\/``,
        ``\\u003c``)."""
        pattern = "".join(rf"(?:\\u00(?i:{ord(ch):02x})|\\?{re.escape(ch)})" for ch in self.key)
        return re.sub(pattern.encode(), b"[redacted]", body)


def credentials_path() -> Path:
    from carta.registry import carta_home
    return carta_home() / CREDENTIALS_FILE


def _is_private_channel(origin: str) -> bool:
    """https, or this machine. Stricter than ``config.is_loopback_url``: a
    ``*.localhost`` name may still be looked up in DNS."""
    parts = urlsplit(origin)
    if parts.scheme == "https":
        return True
    host = parts.hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _valid_key(key) -> bool:
    return (isinstance(key, str) and 0 < len(key) <= _MAX_KEY
            and all(33 <= ord(ch) <= 126 for ch in key))


def _warn_once(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        print(f"carta: {message}", file=sys.stderr, flush=True)


def _from_env(service: str) -> Credential | None:
    var = ENV_VARS[service]
    parts = os.environ.get(var, "").split()
    if not parts:
        return None
    allow = len(parts) == 3 and parts[2] == ALLOW_HTTP
    origin = canonical_origin(parts[0], service)
    if len(parts) not in (2, 3) or (len(parts) == 3 and not allow) \
            or origin is None or not _valid_key(parts[1]):
        # Never echo the value: it holds the key.
        _warn_once(f"{var} ignored: expected \"scheme://host:port KEY\" "
                   f"(optionally followed by {ALLOW_HTTP})")
        return None
    return Credential(service, origin, parts[1], allow, "env")


def _read_file() -> tuple[dict, str | None]:
    """``(services, problem)``. A file other users can read, or that belongs to
    someone else, is refused rather than used."""
    path = credentials_path()
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return {}, None
    except OSError as e:
        return {}, f"{path} cannot be read ({e.strerror or type(e).__name__})"
    with os.fdopen(fd, encoding="utf-8") as f:
        if os.name == "posix":
            st = os.fstat(f.fileno())
            if stat.S_IMODE(st.st_mode) & 0o077:
                return {}, (f"{path} ignored: other users can access it "
                            f"(fix: chmod 600 {path})")
            if st.st_uid != os.getuid():
                return {}, f"{path} ignored: it belongs to another user"
        try:
            data = json.load(f)
        except (ValueError, OSError):
            return {}, f"{path} ignored: not valid JSON"
    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(services, dict):
        return {}, f"{path} ignored: unexpected format"
    return services, None


def file_problem() -> str | None:
    """Why the credentials file is not being used, or ``None``."""
    return _read_file()[1]


def _entry(service: str, origin: str, rec) -> Credential | None:
    if not isinstance(rec, dict) or not _valid_key(rec.get("key")):
        return None
    return Credential(service, origin, rec["key"], rec.get("allow_http") is True, "file")


def saved_for(service: str, url) -> Credential | None:
    """The credential saved for ``url``'s exact origin, whether or not it may be
    sent (see ``Credential.sendable``). For reporting; requests use ``lookup``."""
    origin = canonical_origin(url, service)
    if origin is None:
        return None
    env = _from_env(service)
    if env is not None and env.origin == origin:
        return env
    services, problem = _read_file()
    if problem:
        _warn_once(problem)
    recs = services.get(service)
    return _entry(service, origin, recs.get(origin)) if isinstance(recs, dict) else None


def lookup(service: str, url) -> Credential | None:
    """The credential to attach to a request to ``url``, or ``None``."""
    cred = saved_for(service, url)
    if cred is not None and not cred.sendable:
        _warn_once(f"the saved {service} key for {cred.origin} was not sent: plain http to "
                   f"another host. Use https, or opt in with `carta auth set {service} "
                   f"--url {cred.origin} --allow-http`")
        return None
    return cred


def all_saved() -> list[Credential]:
    """Every credential on this machine (environment first), for ``carta auth list``."""
    out = [c for c in map(_from_env, SERVICES) if c is not None]
    services, _ = _read_file()
    for service in SERVICES:
        recs = services.get(service)
        for origin, rec in sorted(recs.items() if isinstance(recs, dict) else ()):
            cred = _entry(service, origin, rec)
            if cred is not None:
                out.append(cred)
    return out


def _write(services: dict) -> Path:
    path = credentials_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".credentials.", dir=str(path.parent))  # mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"version": VERSION, "services": services}, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def _services_for_update() -> dict:
    services, problem = _read_file()
    if problem:
        raise CredentialError(problem)  # never overwrite a file we would not read
    return {k: dict(v) for k, v in services.items() if isinstance(v, dict)}


def save(service: str, url: str, key: str, *, allow_http: bool = False) -> Credential:
    """Save ``key`` for ``url``'s origin. Raises ``CredentialError``."""
    from carta.sessions.consent import EndpointError, _check_url
    try:
        origin = _check_url("--url", url, service)
    except EndpointError as e:
        raise CredentialError(str(e)) from None
    if not _valid_key(key):
        raise CredentialError("the key must be non-empty printable ASCII without spaces")
    cred = Credential(service, origin, key, allow_http)
    if not cred.sendable:
        raise CredentialError(
            f"{origin} is plain http to another host, so the key would cross the network "
            "unencrypted. Use https, or pass --allow-http if that network is trusted "
            "(for example a VPN)")
    services = _services_for_update()
    services.setdefault(service, {})[origin] = {"key": key, "allow_http": bool(allow_http)}
    _write(services)
    return cred


def remove(service: str, url: str) -> bool:
    """Delete the saved credential for ``url``'s origin. Returns whether there was one."""
    origin = canonical_origin(url, service)
    services = _services_for_update()
    if origin is None or origin not in services.get(service, {}):
        return False
    del services[service][origin]
    _write(services)
    return True


# ---------------------------------------------------------------------------
# `carta auth`
# ---------------------------------------------------------------------------

def add_parser(sub) -> None:
    """Register ``auth`` on the top-level subparsers."""
    p = sub.add_parser(
        "auth", help="Save keys for a remote Qdrant or Ollama on this machine",
        description="Save keys for a remote Qdrant (api-key) or Ollama (bearer token) on this "
                    "machine. A key is bound to one origin and is never sent anywhere else, "
                    "whatever a repo's config says.")
    asub = p.add_subparsers(dest="auth_action")
    sp = asub.add_parser("set", help="Save a key for one origin (asks for it, or reads stdin)")
    sp.add_argument("service", choices=SERVICES)
    sp.add_argument("--url", required=True, metavar="ORIGIN",
                    help="The server the key is for, as scheme://host[:port]")
    sp.add_argument("--allow-http", action="store_true",
                    help="Allow sending this key over plain http to another host")
    rp = asub.add_parser("remove", help="Delete the key saved for one origin")
    rp.add_argument("service", choices=SERVICES)
    rp.add_argument("--url", required=True, metavar="ORIGIN")
    asub.add_parser("list", help="List the origins that have a key (never the keys)")
    p.set_defaults(auth_usage=p.format_usage())


def run(args) -> None:
    """Dispatch ``carta auth <action>``."""
    action = getattr(args, "auth_action", None)
    try:
        if action == "set":
            if sys.stdin.isatty():
                import getpass
                key = getpass.getpass(f"{args.service} key: ")
            else:
                key = sys.stdin.readline()
            cred = save(args.service, args.url, key.strip(), allow_http=args.allow_http)
            print(f"Saved the {cred.service} key for {cred.origin} in {credentials_path()}.")
        elif action == "remove":
            if remove(args.service, args.url):
                print(f"Removed the {args.service} key for {args.url}.")
            else:
                print(f"No {args.service} key saved for that origin.")
        elif action == "list":
            problem = file_problem()
            if problem:
                print(f"Warning: {problem}", file=sys.stderr)
            creds = all_saved()
            for c in creds:
                where = ENV_VARS[c.service] if c.source == "env" else "saved"
                note = "" if c.sendable else "  NOT SENT: plain http, not opted in"
                if c.allow_http:
                    note = "  plain http allowed"
                print(f"{c.service:<7} {c.origin}  ({where}){note}")
            if not creds:
                print("No keys saved.")
        else:
            print(args.auth_usage, end="", file=sys.stderr)
            sys.exit(1)
    except CredentialError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
