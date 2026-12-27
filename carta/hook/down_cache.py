"""A short memory of remote backends that did not answer (#192).

The recall hook probes its remote backends before each prompt (``carta.hook.reach``)
and gives up after ``connect_timeout_s``. While a VPN is down that is a second on
every prompt. So a failed probe is remembered here for a short time
(``proactive_recall.down_cache_s``, default 60, at most ``MAX_TTL_S``) and prompts in
that window skip recall at once.

One machine-local file, ``<carta home>/backend-down.json``, keyed by origin, so
projects that share a backend share the memory. Only failed connects are recorded,
never slow answers. Any answer from the origin clears it: a later probe, or any
other Carta command that reaches it. Each entry keeps the connect timeout that
failed, and a project that allows more time than that ignores it: the timeout comes
from repo config, so one project's tiny budget must not turn recall off in another.
Everything here is best-effort: an unreadable or unwritable file means "nothing
known", and the hook probes as before.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

from carta.sessions.consent import OLLAMA, QDRANT, origin  # noqa: F401 (services, for callers)

DEFAULT_TTL_S = 60.0
MAX_TTL_S = 300.0        # the setting comes from repo config: it cannot switch recall off for long
FILE = "backend-down.json"


def cache_path() -> Path:
    from carta.registry import carta_home
    return carta_home() / FILE


def ttl_s(cfg: dict) -> float:
    raw = (cfg.get("proactive_recall") or {}).get("down_cache_s", DEFAULT_TTL_S)
    try:
        return min(max(float(raw), 0.0), MAX_TTL_S)
    except (TypeError, ValueError):
        return DEFAULT_TTL_S


def _key(service: str, url) -> str | None:
    try:
        key = origin(str(url).strip(), service)
    except ValueError:
        return None
    return key if key.startswith(("http://", "https://")) and "://:" not in key else None


def _load() -> dict:
    try:
        entries = json.loads(cache_path().read_text(encoding="utf-8"))["origins"]
        return {k: v for k, v in entries.items()
                if isinstance(v, dict) and isinstance(v.get("at"), (int, float))}
    except Exception:
        return {}


def _save(entries: dict) -> None:
    path = cache_path()
    tmp = None
    try:
        if not entries:
            path.unlink(missing_ok=True)    # so `clear` stays one stat
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".backend-down.", dir=str(path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"origins": entries}, f)
        os.replace(tmp, path)
    except Exception:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def recent(service: str, url, ttl: float, timeout_s: float, *,
           now: float | None = None) -> str | None:
    """Why ``url`` is known to be down, when that was learned under ``ttl`` seconds
    ago by a probe that waited at least ``timeout_s``; else ``None``."""
    if ttl <= 0 or not cache_path().exists():
        return None
    key = _key(service, url)
    entry = _load().get(key) if key else None
    if entry is None:
        return None
    waited = entry.get("timeout_s")
    if not isinstance(waited, (int, float)) or not waited >= timeout_s:
        return None
    age = (time.time() if now is None else now) - entry["at"]
    if not 0 <= age < ttl:              # expired, or the clock moved back
        return None
    return f"{entry.get('reason') or 'no answer'}, {age:.0f}s ago; next try in {ttl - age:.0f}s"


def record(service: str, url, reason: str, timeout_s: float, *,
           now: float | None = None) -> None:
    """Remember that ``url`` did not answer a probe that allowed ``timeout_s``."""
    key = _key(service, url)
    if key is None:
        return
    now = time.time() if now is None else now
    entries = {k: v for k, v in _load().items() if 0 <= now - v["at"] < MAX_TTL_S}
    entries[key] = {"at": now, "reason": str(reason)[:200],
                    "timeout_s": timeout_s}
    _save(entries)


def clear(service: str, url) -> None:
    """Forget ``url``: it answered. Costs one ``stat`` when nothing is recorded."""
    try:
        if not cache_path().exists():
            return
        entries = _load()
        if entries.pop(_key(service, url), None) is not None:
            _save(entries)
    except Exception:
        pass
