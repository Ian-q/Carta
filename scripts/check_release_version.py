#!/usr/bin/env python3
"""Check that a checkout is ready to be released as a given version (#187).

    python3 -I scripts/check_release_version.py v1.2.3 [--root DIR] [--notes-out FILE]

Fails unless every version Carta ships carries the tag's version:

- ``__version__`` in ``carta/__init__.py`` (the package version, via pyproject),
- ``version`` in ``.claude-plugin/plugin.json``,
- ``metadata.version`` and each ``plugins[].version`` in ``.claude-plugin/marketplace.json``,

and ``CHANGELOG.md`` has a non-empty ``## [X.Y.Z]`` section. With ``--notes-out``
the body of that section (heading excluded) is written there, for the GitHub
Release.

Stdlib only, and it reads the files as text/JSON: it never imports or runs the
checkout's code. Exit codes: 0 ready, 1 not ready (every problem is listed on
stderr), 2 bad arguments.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

_VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?")
_INIT_RE = re.compile(r"""^__version__\s*=\s*["']([^"']*)["']""", re.MULTILINE)


def normalize_version(raw: str) -> str:
    """``v1.2.3`` or ``1.2.3`` → ``1.2.3``; anything else raises ValueError."""
    version = raw[1:] if raw.startswith("v") else raw
    if not _VERSION_RE.fullmatch(version):
        raise ValueError(f"not a release version or tag: {raw!r} (expected vX.Y.Z)")
    return version


def read_init_version(text: str) -> str:
    """The ``__version__`` string assigned in ``carta/__init__.py``."""
    match = _INIT_RE.search(text)
    if not match:
        raise ValueError("no __version__ assignment")
    return match.group(1)


def changelog_section(text: str, version: str) -> str | None:
    """Body of the ``## [version]`` section, stripped; None when there is no such heading."""
    heading = re.compile(rf"^## \[{re.escape(version)}\](?:\s.*)?$", re.MULTILINE)
    match = heading.search(text)
    if not match:
        return None
    rest = text[match.end():]
    following = re.search(r"^## ", rest, re.MULTILINE)
    body = rest[:following.start()] if following else rest
    return body.strip()


def check(root: Path, version: str) -> tuple[list[str], str | None]:
    """Return (errors, release notes) for releasing *root* as *version*."""
    errors: list[str] = []

    def mismatch(where: str, found) -> None:
        if found != version:
            errors.append(f"{where} is {found!r}, expected {version!r}")

    def read(rel: str) -> str | None:
        try:
            return (root / rel).read_text(encoding="utf-8")
        except OSError as e:
            errors.append(f"{rel}: cannot read ({e.strerror or e})")
            return None

    def read_json(rel: str) -> dict | None:
        text = read(rel)
        if text is None:
            return None
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            errors.append(f"{rel}: invalid JSON ({e})")
            return None
        if not isinstance(data, dict):
            errors.append(f"{rel}: expected a JSON object")
            return None
        return data

    init = read("carta/__init__.py")
    if init is not None:
        try:
            mismatch("carta/__init__.py __version__", read_init_version(init))
        except ValueError as e:
            errors.append(f"carta/__init__.py: {e}")

    plugin = read_json(".claude-plugin/plugin.json")
    if plugin is not None:
        mismatch(".claude-plugin/plugin.json version", plugin.get("version"))

    market = read_json(".claude-plugin/marketplace.json")
    if market is not None:
        meta = market.get("metadata")
        mismatch(".claude-plugin/marketplace.json metadata.version",
                 meta.get("version") if isinstance(meta, dict) else None)
        plugins = market.get("plugins")
        if not isinstance(plugins, list) or not plugins:
            errors.append(".claude-plugin/marketplace.json: no plugins[] entries")
        else:
            for i, entry in enumerate(plugins):
                mismatch(f".claude-plugin/marketplace.json plugins[{i}].version",
                         entry.get("version") if isinstance(entry, dict) else None)

    notes = None
    changelog = read("CHANGELOG.md")
    if changelog is not None:
        notes = changelog_section(changelog, version)
        if notes is None:
            errors.append(f"CHANGELOG.md has no '## [{version}]' section")
        elif not notes:
            errors.append(f"CHANGELOG.md '## [{version}]' section is empty")
            notes = None

    return errors, notes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("tag", help="release tag or version, e.g. v1.2.3")
    parser.add_argument("--root", type=Path, default=Path("."),
                        help="repository root (default: current directory)")
    parser.add_argument("--notes-out", type=Path,
                        help="write the CHANGELOG section body here")
    args = parser.parse_args(argv)

    try:
        version = normalize_version(args.tag)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2

    errors, notes = check(args.root, version)
    if errors:
        print(f"Not ready to release {version}:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1

    if args.notes_out is not None:
        args.notes_out.write_text(notes + "\n", encoding="utf-8")
    print(f"Release {version}: version files and CHANGELOG agree.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
