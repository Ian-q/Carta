"""Whether the carta-cc Claude Code plugin is active for a project (#176).

The plugin ships every Carta skill as ``carta-cc:<name>``. When it is active,
``carta init`` must not copy the skills again, and ``carta doctor`` must not
report them as missing.
"""

import json
from pathlib import Path
from typing import Optional

CARTA_PLUGIN_ID = "carta-cc@carta-cc"


def _read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _resolve(path: Path) -> Path:
    try:
        return path.expanduser().resolve()
    except (OSError, RuntimeError):
        return path


def _entry_applies(entry: object, project: Path) -> bool:
    """A ``user`` (or unscoped) install applies everywhere; a ``project`` or
    ``local`` install only inside the directory named by its ``projectPath``."""
    if not isinstance(entry, dict):
        return False
    scope = entry.get("scope")
    if scope in (None, "user"):
        return True
    if scope in ("project", "local"):
        where = entry.get("projectPath")
        if not isinstance(where, str) or not where:
            return False
        root = _resolve(Path(where))
        return project == root or root in project.parents
    return False


def _enabled_setting(project_root: Path) -> Optional[bool]:
    """``enabledPlugins[carta-cc@carta-cc]`` from the most specific settings
    file that sets it (local, then project, then user), or None if none does."""
    for path in (
        project_root / ".claude" / "settings.local.json",
        project_root / ".claude" / "settings.json",
        Path.home() / ".claude" / "settings.json",
    ):
        data = _read_json(path)
        enabled = data.get("enabledPlugins") if data else None
        if isinstance(enabled, dict) and CARTA_PLUGIN_ID in enabled:
            return bool(enabled[CARTA_PLUGIN_ID])
    return None


def carta_plugin_provides_skills(project_root: Path) -> bool:
    """True when the carta-cc plugin is installed for ``project_root`` and not
    turned off in ``enabledPlugins``.

    Reads ``~/.claude/plugins/installed_plugins.json``. Any read or parse
    problem counts as "not installed", so callers fall back to the copied
    skills.
    """
    data = _read_json(Path.home() / ".claude" / "plugins" / "installed_plugins.json")
    plugins = data.get("plugins") if data else None
    if not isinstance(plugins, dict):
        return False
    entries = plugins.get(CARTA_PLUGIN_ID)
    if isinstance(entries, dict):
        entries = [entries]
    if not isinstance(entries, list):
        return False
    project = _resolve(Path(project_root))
    if not any(_entry_applies(e, project) for e in entries):
        return False
    return _enabled_setting(project) is not False
