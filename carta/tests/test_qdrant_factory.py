"""carta.qdrant.make_client is the one place Carta builds a Qdrant client (#191)."""

import ast
from pathlib import Path
from unittest.mock import patch

from carta.qdrant import make_client

_CARTA = Path(__file__).resolve().parents[1]

# Constructions that differ from make_client on purpose; each says why in a comment.
_ALLOWED = {
    "qdrant.py",                # the factory itself
    "sessions/brief.py",        # check_compatibility=False: no version probe at session start
    "scanner/scanner.py",       # qdrant-client is optional there (QdrantClient may be None)
}


def test_make_client_passes_url_and_timeout():
    with patch("qdrant_client.QdrantClient") as cls:
        client = make_client(url="http://qdrant.invalid:6333", timeout=7)
    cls.assert_called_once_with(url="http://qdrant.invalid:6333", timeout=7,
                                follow_redirects=False)
    assert client is cls.return_value


def test_no_other_module_constructs_qdrantclient():
    offenders = []
    for path in sorted(_CARTA.rglob("*.py")):
        rel = path.relative_to(_CARTA).as_posix()
        if "/tests/" in f"/{rel}" or rel in _ALLOWED:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "QdrantClient"):
                offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, (
        "build Qdrant clients with carta.qdrant.make_client: " + ", ".join(offenders))
