"""``embed.colpali_scoped_paths`` matching: which files get ColPali page embeddings.

Kept apart from the embed modules so light callers (``carta.embed.integrity``)
can import it without the extraction stack.
"""

import re
from pathlib import PurePath


def _glob_scope_re(pattern: str):
    """Compile a glob pattern (possibly with **) to a full-path anchored regex.

    Rules:
    - ``**`` between slashes matches zero or more path segments.
    - ``**`` elsewhere matches anything (including slashes).
    - ``*`` matches any chars except '/'.
    - ``?`` matches any single char except '/'.
    """
    escaped = re.escape(pattern)
    # Use a placeholder so we can differentiate ** from single *
    escaped = escaped.replace(r"\*\*", "\x00DSTAR\x00")
    escaped = escaped.replace(r"\*", "[^/]*")
    escaped = escaped.replace(r"\?", "[^/]")
    # /**/ → allow zero or more intermediate segments
    escaped = escaped.replace("/\x00DSTAR\x00/", "(?:/.*/|/)")
    # Any remaining DSTAR (leading/trailing) → match anything
    escaped = escaped.replace("\x00DSTAR\x00", ".*")
    return re.compile("^" + escaped + "$")


def _colpali_path_in_scope(rel_path: str, scopes: list[str]) -> bool:
    """Return True if rel_path should receive ColPali visual embedding.

    Empty scopes means no restriction — all paths are in scope (current behavior).

    Matching rules (applied in order; first match wins True):
    - A scope entry ending with '/' is treated as a directory prefix: any path
      that starts with that prefix is in scope.
    - All other entries are treated as a glob pattern supporting both ``*``
      (single-segment wildcard) and ``**`` (cross-segment wildcard). Matching
      is anchored to the full repo-relative path.
    """
    if not scopes:
        return True
    p = PurePath(rel_path)
    for scope in scopes:
        if scope.endswith("/"):
            # Directory-prefix match: rel_path must be inside the dir
            dir_prefix = scope.rstrip("/")
            try:
                p.relative_to(dir_prefix)
                return True
            except ValueError:
                pass
        else:
            # Glob pattern match — use regex engine for ** support
            if _glob_scope_re(scope).match(rel_path):
                return True
    return False
