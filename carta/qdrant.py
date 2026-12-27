"""The one place Carta builds a Qdrant client (#191).

Every caller passes the URL it means (normally the project's ``qdrant_url``)
and an explicit per-request ``timeout`` in seconds; the timeouts differ by
caller on purpose (a 2 s status probe, a 5 s preflight, a long upsert client),
so there is no default. Building a client does not connect: a dead backend
surfaces at the first request.

``client_kwargs`` first asks ``carta.trust`` whether this machine allows the server and
the config its URL came from, and raises ``UntrustedServer`` when not: nothing may even
construct a client for it, since that sends a version request. An API key saved for
exactly this URL's origin is attached here (#192, ``carta.auth``). The two callers that build their own client
(``carta.sessions.brief``, ``carta.scanner.scanner``) pass ``client_kwargs``.

``qdrant_client`` is imported on first use, so importing this module stays
cheap for light callers such as the status line.
"""


def _scrubber(cred):
    """An httpx response hook: an error body that echoes the key is redacted, since
    qdrant-client puts error bodies in its exception messages."""
    def hook(response):
        if response.status_code >= 300:
            response._content = cred.redact(response.read())
    return hook


def client_kwargs(*, url: str | None, timeout: float) -> dict:
    """``QdrantClient`` arguments for ``url``, with this machine's API key for that
    origin when one is saved. Raises ``carta.trust.UntrustedServer``."""
    from carta import auth, trust
    url = trust.check(auth.QDRANT, url)
    kwargs: dict = {"url": url, "timeout": timeout, "follow_redirects": False}
    cred = auth.lookup(auth.QDRANT, url)
    if cred is None:
        return kwargs
    import warnings
    # Plain http reached here only for loopback or an origin the user opted in.
    warnings.filterwarnings("ignore", message="Api key is used with an insecure connection")
    kwargs.update(
        api_key=cred.key,
        # The version probe is one more request carrying the key, and it would skip
        # the settings here.
        check_compatibility=False,
        event_hooks={"response": [_scrubber(cred)]},
    )
    if cred.origin.startswith("http://"):
        kwargs["trust_env"] = False     # no proxy: it would see the key in the clear
    return kwargs


def make_client(*, url: str | None, timeout: float):
    """Return a ``QdrantClient`` for ``url`` with a per-request ``timeout``."""
    from qdrant_client import QdrantClient

    return QdrantClient(**client_kwargs(url=url, timeout=timeout))
