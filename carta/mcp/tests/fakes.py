"""Qdrant test doubles that enforce the real server's contract.

The MCP carta_search bug (empty results on every hybrid collection) survived
because the existing fakes accepted any query_points() call. Real Qdrant
returns 400 "Not existing vector name error" when a collection has named
vectors and the query omits `using=`. This double does the same.
"""
from unittest.mock import MagicMock


class NamedVectorContractError(Exception):
    """Stand-in for Qdrant's 400 on an unnamed query against named vectors."""


class ContractFakeQdrant:
    def __init__(self, named_vectors: bool = True, points=None):
        self._named = named_vectors
        self._points = points if points is not None else []
        self.calls: list[dict] = []

    def get_collection(self, name):
        info = MagicMock()
        if self._named:
            info.config.params.vectors = {"dense": MagicMock()}
            info.config.params.sparse_vectors = {"bm25": MagicMock()}
        else:
            info.config.params.vectors = MagicMock()   # unnamed single vector
            info.config.params.sparse_vectors = None
        return info

    def query_points(self, **kwargs):
        self.calls.append(kwargs)
        if self._named and "using" not in kwargs and "prefetch" not in kwargs:
            raise NamedVectorContractError(
                "Wrong input: Not existing vector name error: "
            )
        resp = MagicMock()
        resp.points = self._points
        return resp

    def close(self):
        """No-op: the code under test closes the client in a finally block."""


class HybridLaneFakeQdrant:
    """A hybrid-schema Qdrant double that answers the dense and the BM25 lane with
    different rankings, so a dense-only search and the hybrid run_search disagree.

    `lanes` maps a collection name to {"dense": [points], "bm25": [points]}. Any
    other collection behaves as missing: get_collection 404s and a query raises a
    not-found error, the way a project with no notes/sessions collection looks.
    """

    def __init__(self, lanes: dict):
        self._lanes = lanes
        self.calls: list[dict] = []

    def get_collection(self, name):
        if name not in self._lanes:
            from qdrant_client.http.exceptions import UnexpectedResponse
            raise UnexpectedResponse(status_code=404, reason_phrase="Not Found",
                                     content=b"not found", headers=None)
        info = MagicMock()
        info.config.params.vectors = {"dense": MagicMock()}
        info.config.params.sparse_vectors = {"bm25": MagicMock()}
        info.points_count = 0
        return info

    def query_points(self, **kwargs):
        self.calls.append(kwargs)
        name = kwargs["collection_name"]
        if name not in self._lanes:
            raise RuntimeError(f"404: Collection `{name}` not found")
        if "using" not in kwargs:
            raise NamedVectorContractError("Wrong input: Not existing vector name error: ")
        resp = MagicMock()
        resp.points = list(self._lanes[name].get(kwargs["using"], []))
        return resp

    def close(self):
        pass
