"""The one place Carta sends its own HTTP requests to Ollama and Qdrant (#192).

``request`` first asks ``carta.trust`` whether this machine allows the server and the
config its URL came from (``UntrustedServer`` when not, before any connection), then
attaches the credential saved for the exact origin (``carta.auth``), if there is one.
Qdrant traffic that goes through ``qdrant_client`` is built in ``carta.qdrant``.

Requests go to the canonical origin and follow no redirects: the answer would come from
a server nobody approved, and ``requests`` would repeat an ``api-key`` header to it.
With a credential attached, plain http also skips any proxy, and an error body that
echoes the key is scrubbed before a caller can put it in a message.
"""
from __future__ import annotations

import requests

from carta import auth, trust
from carta.sessions.consent import OLLAMA, QDRANT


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


class RedirectRefused(requests.RequestException):
    """The server answered with a redirect, which Carta does not follow."""


def request(service: str, method: str, base_url: str, path: str, **kwargs):
    """``requests.<method>(base_url + path)``, authenticated when a credential is
    saved for ``base_url``'s origin. ``path`` starts with ``/`` (or is empty)."""
    base = trust.check(service, base_url)
    send = getattr(requests, method)
    cred = auth.lookup(service, base)
    kwargs["allow_redirects"] = False
    if cred is not None:
        kwargs["auth"] = _KeyAuth(cred)
        if cred.origin.startswith("http://"):
            kwargs["proxies"] = {"http": None, "all": None}
    resp = send(f"{base}{path}", **kwargs)
    if cred is not None and resp.status_code >= 300:
        resp._content = cred.redact(resp.content)
    from carta.hook import down_cache
    down_cache.clear(service, base)     # it answered
    if getattr(resp, "is_redirect", False) is True:
        raise RedirectRefused(f"{service} at {base} answered with a redirect (HTTP "
                              f"{resp.status_code}), which Carta does not follow; put the "
                              "final address in .carta/config.yaml", response=resp)
    return resp


def ollama(method: str, base_url: str, path: str, **kwargs):
    """A request to an Ollama endpoint (``/api/...``)."""
    return request(OLLAMA, method, base_url, path, **kwargs)


def qdrant(method: str, base_url: str, path: str, **kwargs):
    """A direct REST request to Qdrant (health checks, snapshot files)."""
    return request(QDRANT, method, base_url, path, **kwargs)
