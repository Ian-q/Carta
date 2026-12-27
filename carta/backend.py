"""The one place Carta sends its own HTTP requests to Ollama and Qdrant (#192).

``request`` attaches the credential saved on this machine for the exact origin
(``carta.auth``), if there is one. Everything else is a plain ``requests`` call.
Qdrant traffic that goes through ``qdrant_client`` is built in ``carta.qdrant``.

With a credential attached the request goes to the canonical origin, follows no
redirects (``requests`` would repeat an ``api-key`` header to whatever host the
redirect names), skips any proxy for plain http, and an error body that echoes the
key is scrubbed before a caller can put it in a message.
"""
from __future__ import annotations

import requests

from carta import auth
from carta.sessions.consent import OLLAMA, QDRANT

REDACTED = b"[redacted]"


class _KeyAuth(requests.auth.AuthBase):
    """Sets the header as an ``auth`` hook: ``requests`` replaces a plain
    ``Authorization`` header with a ``~/.netrc`` entry for the same host."""

    def __init__(self, cred: auth.Credential):
        self._cred = cred

    def __call__(self, r):
        if self._cred.service == QDRANT:
            r.headers["api-key"] = self._cred.key
        else:
            r.headers["Authorization"] = f"Bearer {self._cred.key}"
        return r


def request(service: str, method: str, base_url: str, path: str, **kwargs):
    """``requests.<method>(base_url + path)``, authenticated when a credential is
    saved for ``base_url``'s origin. ``path`` starts with ``/`` (or is empty)."""
    base = str(base_url or "").rstrip("/")
    send = getattr(requests, method)
    cred = auth.lookup(service, base)
    if cred is None:
        resp = send(f"{base}{path}", **kwargs)
    else:
        kwargs.update(auth=_KeyAuth(cred), allow_redirects=False)
        if cred.origin.startswith("http://"):
            kwargs["proxies"] = {"http": None, "all": None}
        resp = send(f"{cred.origin}{path}", **kwargs)
        if resp.status_code >= 300 and cred.key.encode() in resp.content:
            resp._content = resp.content.replace(cred.key.encode(), REDACTED)
    from carta.hook import down_cache
    down_cache.clear(service, base)     # it answered
    return resp


def ollama(method: str, base_url: str, path: str, **kwargs):
    """A request to an Ollama endpoint (``/api/...``)."""
    return request(OLLAMA, method, base_url, path, **kwargs)


def qdrant(method: str, base_url: str, path: str, **kwargs):
    """A direct REST request to Qdrant (health checks, snapshot files)."""
    return request(QDRANT, method, base_url, path, **kwargs)
