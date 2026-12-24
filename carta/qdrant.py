"""The one place Carta builds a Qdrant client (#191).

Every caller passes the URL it means (normally the project's ``qdrant_url``)
and an explicit per-request ``timeout`` in seconds; the timeouts differ by
caller on purpose (a 2 s status probe, a 5 s preflight, a long upsert client),
so there is no default. Building a client does not connect: a dead backend
surfaces at the first request.

``qdrant_client`` is imported on first use, so importing this module stays
cheap for light callers such as the status line.
"""


def make_client(*, url: str | None, timeout: float):
    """Return a ``QdrantClient`` for ``url`` with a per-request ``timeout``."""
    from qdrant_client import QdrantClient

    return QdrantClient(url=url, timeout=timeout)
