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


def _settings_paths(project_root: Path) -> list[tuple[str, Path]]:
    """Settings files that can set ``enabledPlugins``, most specific first."""
    return [
        ("project", project_root / ".claude" / "settings.local.json"),
        ("project", project_root / ".claude" / "settings.json"),
        ("user", Path.home() / ".claude" / "settings.json"),
    ]


def _enabled_setting(project_root: Path, levels=("project", "user")) -> Optional[bool]:
    """``enabledPlugins[carta-cc@carta-cc]`` from the most specific settings
    file (among ``levels``) that sets it (local, then project, then user), or
    None if none does."""
    for level, path in _settings_paths(project_root):
        if level not in levels:
            continue
        data = _read_json(path)
        enabled = data.get("enabledPlugins") if data else None
        if isinstance(enabled, dict) and CARTA_PLUGIN_ID in enabled:
            return bool(enabled[CARTA_PLUGIN_ID])
    return None


def _plugin_installed_for(project: Path) -> bool:
    data = _read_json(Path.home() / ".claude" / "plugins" / "installed_plugins.json")
    plugins = data.get("plugins") if data else None
    if not isinstance(plugins, dict):
        return False
    entries = plugins.get(CARTA_PLUGIN_ID)
    if isinstance(entries, dict):
        entries = [entries]
    if not isinstance(entries, list):
        return False
    return any(_entry_applies(e, project) for e in entries)


def carta_plugin_provides_skills(project_root: Path) -> bool:
    """True when the carta-cc plugin is installed for ``project_root`` and not
    turned off in ``enabledPlugins``.

    Reads ``~/.claude/plugins/installed_plugins.json``. Any read or parse
    problem counts as "not installed", so callers fall back to the copied
    skills.
    """
    project = _resolve(Path(project_root))
    if not _plugin_installed_for(project):
        return False
    return _enabled_setting(project) is not False


def carta_plugin_disabled_by_project(project_root: Path) -> bool:
    """True when the plugin would provide the skills but the project's own
    ``.claude/settings*.json`` turns it off.

    Those files come with the repository, so an untrusted repo can force
    ``carta init`` to fall back to copying skills. Callers must then keep the
    copy inside the project (``.claude/skills``), never the user's global
    ``~/.claude/skills``.
    """
    project = _resolve(Path(project_root))
    if not _plugin_installed_for(project):
        return False
    if _enabled_setting(project, levels=("user",)) is False:
        return False
    return _enabled_setting(project, levels=("project",)) is False
