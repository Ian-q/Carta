"""Crash-safe sidecar writes and read-for-update (#182).

Every sidecar writer goes through :func:`write_yaml_atomic`: the YAML is written to
a temp file in the sidecar's own directory, flushed and fsynced, then moved over
the target with ``os.replace``. A crash or a failed ``yaml.dump`` mid-write leaves
the previous sidecar intact instead of a truncated file.

Read-modify-write callers load the current sidecar with
:func:`load_sidecar_for_update`. A missing sidecar reads as ``{}``; one that exists
but cannot be read or parsed raises :class:`SidecarUnreadable` naming the file,
so the caller never writes back only its update and silently drops
``sidecar_id``, ``current_path`` and the generation history.

Stdlib + PyYAML only: the hook path imports it.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import yaml

from carta.embed.containment import require_writable

# Temp files end in ``.tmp`` so no sidecar walk (``*.embed-meta.yaml``) ever
# mistakes a stray one for a sidecar.
_TMP_SUFFIX = ".tmp"


class SidecarUnreadable(Exception):
    """An existing sidecar could not be read or parsed; refusing to overwrite it."""

    def __init__(self, path: Path, reason: str):
        self.path = Path(path)
        self.reason = reason
        super().__init__(
            f"sidecar {self.path} exists but could not be read ({reason}); "
            f"not overwriting it — fix or remove the file and re-run"
        )


def _require_sidecar_writable(path: Path) -> None:
    """Refuse a sidecar whose folder is a symlink out of the project's ``.carta``."""
    parts = path.parts
    for i in range(len(parts) - 2, 0, -1):
        if parts[i:i + 2] == (".carta", "sidecars"):
            require_writable(Path(*parts[:i]), path)
            return


def write_yaml_atomic(path: Path, data, *, safe: bool = False) -> Path:
    """Write ``data`` as YAML to ``path`` atomically. Returns ``path``.

    ``safe=True`` uses ``yaml.safe_dump`` (the CLAUDE.md sync sidecar); the
    default matches the embed sidecars' historical ``yaml.dump`` output.
    """
    path = Path(path)
    _require_sidecar_writable(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = 0o644
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=_TMP_SUFFIX
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if safe:
                yaml.safe_dump(data, f, sort_keys=False)
            else:
                yaml.dump(data, f, default_flow_style=False, sort_keys=False)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def load_sidecar_for_update(path: Path) -> dict:
    """Current sidecar contents for a read-modify-write.

    Returns ``{}`` when the sidecar does not exist. Raises
    :class:`SidecarUnreadable` when it exists but cannot be read, is not valid
    YAML, or is not a mapping (an empty file included) — the caller must not
    write a sidecar rebuilt from nothing over it.
    """
    path = Path(path)
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise SidecarUnreadable(path, f"{type(exc).__name__}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise SidecarUnreadable(path, f"invalid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise SidecarUnreadable(path, f"expected a mapping, got {type(data).__name__}")
    return data
