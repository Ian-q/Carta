"""Claude Code hook handlers for session memory.

``carta sessions hook stop`` (Stop and SessionEnd) indexes the session that just
ended: it reads the hook's stdin JSON, and when the project has session memory on,
starts ``carta sessions index --session <transcript>`` as a detached process (which
waits for a per-project lock, so two index runs never overlap) and returns at once. The child's output goes to a log file next to the index state, so
the hook itself never prints, never waits for Qdrant or Ollama, and a dead backend
costs nothing but a failed background run (whose transcript is retried next time).

Stop fires after every assistant turn, so on Stop a session is re-indexed at most
once per ``sessions.stop_hook_min_interval_s``; SessionEnd always indexes.

``carta sessions hook session-start`` prints the brief (``carta.sessions.brief``),
leaving out the session being started or resumed, then starts a detached catch-up
(#193): a session that crashed or was killed never fired SessionEnd, so its tail was
never indexed. The child indexes this project's transcripts modified since their
last indexed record (``stale_transcripts``), at most once per
``sessions.catchup_min_interval_s`` per project. The hook only spawns it; the scan
itself runs in the child, so the brief is never delayed.

None of this runs on repository config alone (``carta.sessions.consent``): a
cloned repository can commit ``sessions.enabled: true`` and endpoints it controls.
Every automatic path (the Stop/SessionEnd index, the catch-up, and the detached
children, which check again before indexing) requires a machine-local approval
from ``carta sessions approve`` for this project and its current endpoints.
Without one the hooks index nothing and contact nothing; the SessionStart hook
prints a single line saying how to approve.

Every handler is fail-open: any error means no output and exit status 0.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

DEFAULT_MIN_INTERVAL_S = 300
DEFAULT_CATCHUP_INTERVAL_S = 3600
CATCHUP_MAX = 20                 # transcripts one catch-up indexes; the rest wait for the next
CATCHUP_MAX_DAYS = 14            # the catch-up never looks further back, whatever window_days says
CATCHUP_STAMP = "catchup.stamp"
STATE_FILE = "index-state.json"  # carta.sessions.index.state_path(cfg).name
LOG_MAX_BYTES = 1 << 20
STAMP_MAX_AGE_S = 30 * 86400
# Serialises the hook's detached children. Not ``index.lock``: that is the PID file
# ``carta sessions index`` itself takes (``carta.embed.lock``), which deletes and
# recreates it, so a flock on it guarded a file no longer at that path and a second
# child went straight on to fail with "another index is running".
LOCK_NAME = "hook-index.lock"
LOCK_WAIT_S = 1800


def read_payload(stream) -> dict:
    """The hook's stdin JSON, or ``{}`` when it is missing or malformed."""
    try:
        data = json.loads(stream.read() or "{}")
    except (ValueError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _project(cwd: str | None):
    """``(cfg, repo_root)`` for the project containing ``cwd``; raises when there is none."""
    from carta.config import find_config, load_config
    cfg_path = find_config(Path(cwd) if cwd else None)
    return load_config(cfg_path), cfg_path.parent.parent


def _state_dir(cfg: dict) -> Path:
    """``carta.sessions.index.state_path(cfg).parent``, without importing the index
    module (Qdrant client, PDF parser): the Stop hook runs after every turn and
    blocks it while Python starts."""
    from carta.config import name_in_path
    raw = (cfg.get("sessions") or {}).get("state_dir") or ""
    if raw:
        base = Path(os.path.expanduser(raw))
    else:
        from carta.registry import carta_home
        base = carta_home() / "sessions"
    return base / name_in_path(cfg)


def _safe_name(session_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", session_id)[:128] or "_"


def spawn_detached(cmd: list[str], cwd: Path, log_path: Path) -> None:
    """Start ``cmd`` in its own session with output appended to ``log_path``; do not wait."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if log_path.stat().st_size > LOG_MAX_BYTES:
            log_path.unlink()
    except OSError:
        pass
    with open(log_path, "ab") as log:
        verb = next((v for v in ("index", "catchup") if v in cmd), None)
        shown = cmd[cmd.index(verb):] if verb else cmd
        log.write(f"\n--- {time.strftime('%Y-%m-%dT%H:%M:%S')} {' '.join(shown)}\n"
                  .encode())
        log.flush()
        subprocess.Popen(cmd, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=log,
                         stderr=log, start_new_session=True, close_fds=True)


def _approved(cfg: dict, repo_root) -> bool:
    """Whether this machine approved automatic indexing of this project for its
    current endpoints (``carta.sessions.consent``). Never raises."""
    from carta import trust
    from carta.sessions.consent import approved_at
    try:
        return approved_at(cfg, repo_root) is not None and not trust.problems(cfg)
    except Exception:
        return False


def _approved_endpoints(cfg: dict, repo_root) -> tuple[str, str] | None:
    """``(qdrant, ollama)`` this project is approved for, when ``cfg`` names exactly
    those; else ``None``. Never raises."""
    from carta import trust
    from carta.sessions import consent
    try:
        if consent.approved_at(cfg, repo_root) is None or trust.problems(cfg):
            return None
        ep = consent.endpoints(cfg)
    except Exception:
        return None
    return ep["qdrant"], ep["ollama"]


def bound_index_argv(transcript: str, ep: tuple[str, str]) -> list[str]:
    """``carta sessions index`` for one transcript, bound to the endpoints whose
    approval was just checked: the index run loads the config again and refuses
    unless that config is approved for exactly these (``consent.check_bound``), so
    an edit to ``.carta/config.yaml`` after the check cannot redirect the upload."""
    return ["sessions", "index", "--session", transcript,
            "--approved-endpoints", ep[0], ep[1]]


def _throttled(stamp: Path, min_interval: float, now: float) -> bool:
    try:
        return now - stamp.stat().st_mtime < min_interval
    except OSError:
        return False


def _touch(stamp: Path, now: float) -> None:
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.touch()
    os.utime(stamp, (now, now))
    # Drop stamps of long-finished sessions so the directory stays small.
    for old in stamp.parent.iterdir():
        try:
            if now - old.stat().st_mtime > STAMP_MAX_AGE_S:
                old.unlink()
        except OSError:
            pass


def handle_stop(payload: dict, *, now: float | None = None,
                spawn: Callable[[list[str], Path, Path], None] = spawn_detached) -> str:
    """Start indexing the ended session in the background. Returns what it did
    (for tests and ``--verbose``): ``spawned``, ``throttled``, ``disabled``,
    ``unapproved``, ``no-transcript`` or ``no-project``. Raises only on unexpected errors, which
    ``run_hook`` swallows.
    """
    transcript = payload.get("transcript_path")
    if not isinstance(transcript, str) or not transcript:
        return "no-transcript"
    tpath = Path(os.path.expanduser(transcript))
    if not tpath.is_file():
        return "no-transcript"
    try:
        cfg, repo_root = _project(payload.get("cwd"))
    except Exception:
        return "no-project"
    from carta.config import sessions_auto_enabled
    if not sessions_auto_enabled(cfg):
        return "disabled"
    if not _approved(cfg, repo_root):
        return "unapproved"

    state_dir = _state_dir(cfg)
    now = time.time() if now is None else now
    session_id = str(payload.get("session_id") or tpath.stem)
    stamp = state_dir / "hook-stamps" / _safe_name(session_id)
    if payload.get("hook_event_name", "Stop") == "Stop":
        interval = float((cfg.get("sessions") or {}).get(
            "stop_hook_min_interval_s", DEFAULT_MIN_INTERVAL_S))
        if _throttled(stamp, interval, now):
            return "throttled"
    _touch(stamp, now)
    spawn(index_command(tpath, Path(repo_root)), state_dir, state_dir / "hook-index.log")
    return "spawned"


def index_command(transcript: Path, repo_root: Path) -> list[str]:
    """The detached child's command line.

    The child must never import from the project it indexes: a repository is not
    trusted code, and ``python -m`` puts the working directory first on
    ``sys.path``, where a ``carta/`` folder in the repository would shadow the
    installed package. So the child starts in Carta's own state directory, with
    safe-path mode (``-P``), and is told the project
    root as an argument (see ``_enter_project``).
    """
    return [sys.executable, "-P", "-m", "carta.sessions.hooks", "index",
            str(transcript), str(repo_root)]


def _enter_project(repo_root: str) -> None:
    """Drop the start directory from ``sys.path``, then move to the project root."""
    start = os.getcwd()
    sys.path[:] = [p for p in sys.path
                   if p not in ("", ".") and os.path.realpath(p) != os.path.realpath(start)]
    os.chdir(repo_root)
    here = os.path.realpath(repo_root)
    sys.path[:] = [p for p in sys.path if os.path.realpath(p) != here]


def _default_index(argv: list[str]) -> int:
    from carta.cli import main
    sys.argv = ["carta", *argv]
    try:
        main()
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
    return 0


def _run_locked(body: Callable[[], int], what: str, *, wait_s: float,
                poll_s: float) -> int:
    """Run ``body`` while holding the project's hook lock (cwd is the project root,
    see ``_enter_project``). Gives up (exit 1) after ``wait_s``."""
    cfg, _root = _project(None)
    lock_path = _state_dir(cfg) / LOCK_NAME
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        import fcntl
    except ImportError:                  # no flock (Windows): run unserialised
        return body()
    with open(lock_path, "a") as lock:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    print(f"Error: index lock {lock_path} still held after {wait_s:.0f}s; "
                          f"giving up on {what}", file=sys.stderr)
                    return 1
                time.sleep(poll_s)
        return body()


def index_locked(transcript: str, *, run: Callable[[list[str]], int] | None = None,
                 wait_s: float = LOCK_WAIT_S, poll_s: float = 1.0) -> int:
    """Body of the detached child: ``carta sessions index --session <transcript>``,
    run while holding the project's hook lock.

    The index keeps one state file per project and rewrites it whole, so two runs at
    once (parallel sessions, or SessionEnd firing while a Stop run is still
    embedding) would drop each other's entries, and an older read of the same
    transcript could replace the newer one's points. Waiting here costs the session
    nothing: this process is already detached. Gives up (exit 1) after ``wait_s``.
    """
    run = run or _default_index

    def body() -> int:
        # Checked again here: the config may have changed since the hook spawned us.
        cfg, root = _project(None)
        ep = _approved_endpoints(cfg, root)
        if ep is None:
            print("Skipped: automatic session indexing is not approved for this "
                  "project's endpoints (run `carta sessions approve`).", file=sys.stderr)
            return 0
        return run(bound_index_argv(transcript, ep))

    return _run_locked(body, transcript, wait_s=wait_s, poll_s=poll_s)


# ---------------------------------------------------------------------------
# SessionStart catch-up (#193)
# ---------------------------------------------------------------------------

def stale_transcripts(cfg: dict, repo_root: Path, *, exclude: str | None = None,
                      now: float | None = None, limit: int = CATCHUP_MAX,
                      not_before: float | None = None) -> list[Path]:
    """This project's transcripts modified since their last indexed record, newest first.

    Candidates are those ``carta sessions index`` would consider without
    ``--backfill`` (modified within ``sessions.window_days``, clamped to
    ``CATCHUP_MAX_DAYS``), and none modified before ``not_before`` (the approval
    time: consent given today does not reach back to older sessions). A transcript with no
    state entry, or whose mtime is newer than the entry's, is stale. Only
    transcripts whose recorded cwd is inside this repo or one of its worktrees are
    kept (the #168 rule: a namesake checkout's sessions are not this project's).
    ``exclude`` (the session being started) is left out: it is still being written,
    and its own Stop hook indexes it. Reads only file metadata, the state file and
    the first lines of a changed transcript.
    """
    from carta.sessions.project import (
        candidate_transcripts, git_worktrees, locate, main_checkout)
    from carta.sessions.transcript import first_cwd

    scfg = cfg.get("sessions") or {}
    now = time.time() if now is None else now
    root = main_checkout(Path(repo_root))
    worktrees = git_worktrees(root)
    tdir = Path(os.path.expanduser(str(scfg.get("transcripts_dir") or "~/.claude/projects")))
    try:
        days = float(scfg.get("window_days", 3))
    except (TypeError, ValueError):
        days = 3.0
    cutoff = now - min(max(days, 0.0), CATCHUP_MAX_DAYS) * 86400
    if not_before is not None:
        cutoff = max(cutoff, float(not_before))
    try:
        entries = json.loads((_state_dir(cfg) / STATE_FILE).read_text()).get("transcripts")
    except (OSError, ValueError, AttributeError):
        entries = None
    if not isinstance(entries, dict):
        entries = {}
    skip = os.path.realpath(os.path.expanduser(exclude)) if exclude else None

    found: list[tuple[float, Path]] = []
    for path in candidate_transcripts(tdir, [root, *worktrees]):
        try:
            st = path.stat()
            key = str(path.resolve())
        except OSError:
            continue
        if st.st_mtime < cutoff or key == skip:
            continue
        prev = entries.get(key)
        if (isinstance(prev, dict) and isinstance(prev.get("mtime_ns"), int)
                and st.st_mtime_ns <= prev["mtime_ns"]):
            continue
        if locate(first_cwd(path) or "", root, worktrees) is None:
            continue
        found.append((st.st_mtime, path))
    found.sort(key=lambda t: t[0], reverse=True)
    return [p for _, p in found[:max(limit, 0)]]


def catchup_locked(exclude: str | None = None, *,
                   run: Callable[[list[str]], int] | None = None,
                   wait_s: float = LOCK_WAIT_S, poll_s: float = 1.0) -> int:
    """Body of the detached catch-up child: index every stale transcript, one
    ``carta sessions index --session`` at a time, under the project's hook lock.

    The scan runs after the lock is taken, so it sees what runs that finished while
    it waited have already indexed. Stops at the first failure (a dead Qdrant or
    Ollama would fail every one of them); what is left is retried next time.
    """
    run = run or _default_index

    def body() -> int:
        from carta.sessions.consent import approved_at
        cfg, root = _project(None)
        since = approved_at(cfg, root)
        ep = _approved_endpoints(cfg, root)
        if since is None or ep is None:
            print("Skipped catch-up: automatic session indexing is not approved for "
                  "this project's endpoints (run `carta sessions approve`).",
                  file=sys.stderr)
            return 0
        for path in stale_transcripts(cfg, root, exclude=exclude, not_before=since):
            # Again for every transcript: the config can change while we index.
            try:
                now_cfg, now_root = _project(None)
            except Exception:
                return 1
            if _approved_endpoints(now_cfg, now_root) != ep:
                print("Stopped catch-up: the project's endpoints or approval changed "
                      "while it ran.", file=sys.stderr)
                return 1
            rc = run(bound_index_argv(str(path), ep))
            if rc:
                return rc
        return 0

    return _run_locked(body, "catch-up", wait_s=wait_s, poll_s=poll_s)


def catchup_command(repo_root: Path, exclude: str | None = None) -> list[str]:
    """The detached catch-up child's command line (same safety as ``index_command``)."""
    cmd = [sys.executable, "-P", "-m", "carta.sessions.hooks", "catchup", str(repo_root)]
    return [*cmd, exclude] if exclude else cmd


def handle_catchup(payload: dict, *, now: float | None = None,
                   spawn: Callable[[list[str], Path, Path], None] | None = None) -> str:
    """Start the catch-up index in the background. Returns ``spawned``,
    ``throttled``, ``disabled``, ``unapproved`` or ``no-project``. Never scans or waits itself:
    SessionStart must not be held up."""
    try:
        cfg, repo_root = _project(payload.get("cwd"))
    except Exception:
        return "no-project"
    from carta.config import sessions_auto_enabled
    if not sessions_auto_enabled(cfg):
        return "disabled"
    if not _approved(cfg, repo_root):
        return "unapproved"
    state_dir = _state_dir(cfg)
    now = time.time() if now is None else now
    stamp = state_dir / CATCHUP_STAMP
    interval = float((cfg.get("sessions") or {}).get(
        "catchup_min_interval_s", DEFAULT_CATCHUP_INTERVAL_S))
    if _throttled(stamp, interval, now):
        return "throttled"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.touch()
    os.utime(stamp, (now, now))
    transcript = payload.get("transcript_path")
    exclude = transcript if isinstance(transcript, str) and transcript else None
    (spawn or spawn_detached)(catchup_command(Path(repo_root), exclude), state_dir,
                              state_dir / "hook-index.log")
    return "spawned"


def handle_session_start(payload: dict, **brief_kwargs) -> list[str]:
    """The brief for the session being started; ``[]`` on any failure, and when
    the project has not opted in (``sessions.enabled``). When it has opted in but
    this machine has not approved it (or its endpoints changed since), a single
    line saying how to, and nothing is fetched from the configured Qdrant. A config whose
    servers this machine does not trust (``carta.trust``) gets one line too, once per
    session, when recall or session memory would have used them."""
    from carta import trust
    from carta.config import sessions_auto_enabled
    from carta.sessions import consent
    from carta.sessions.brief import safe_brief
    try:
        cfg, root = _project(payload.get("cwd"))
    except Exception:
        return []
    recall = (cfg.get("modules") or {}).get("proactive_recall", False)
    try:
        if (recall or sessions_auto_enabled(cfg)) and trust.problems(cfg):
            note = trust.notice_once(payload.get("session_id"))
            return [note] if note else []
    except Exception:
        return []
    if not sessions_auto_enabled(cfg):
        return []
    try:
        state, _rec = consent.status(cfg, root)
    except Exception:
        return []
    if state != consent.APPROVED:
        return [consent.STALE_HINT if state == consent.STALE else consent.HINT]
    sid = payload.get("session_id")
    return safe_brief(payload.get("cwd") or None,
                      exclude_session=sid if isinstance(sid, str) else None, **brief_kwargs)


def run_hook(event: str, stdin=None, stdout=None) -> int:
    """Entry point for ``carta sessions hook <event>``. Always returns 0."""
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    try:
        payload = read_payload(stdin)
        if event == "stop":
            handle_stop(payload)
        elif event == "session-start":
            try:
                from carta.trust import NOTICE
                lines = handle_session_start(payload)
                if lines == [NOTICE]:
                    # For the user. Plain text goes to Claude, as the brief should.
                    lines = [json.dumps({"systemMessage": NOTICE})]
                if lines:
                    stdout.write("\n".join(lines) + "\n")
                    stdout.flush()
            finally:
                handle_catchup(payload)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    # The detached children handle_stop and handle_catchup start (see index_command,
    # catchup_command).
    if len(sys.argv) == 4 and sys.argv[1] == "index":
        _enter_project(sys.argv[3])
        sys.exit(index_locked(sys.argv[2]))
    if len(sys.argv) in (3, 4) and sys.argv[1] == "catchup":
        _enter_project(sys.argv[2])
        sys.exit(catchup_locked(sys.argv[3] if len(sys.argv) == 4 else None))
    print("usage: python -m carta.sessions.hooks index <transcript> <project-root>\n"
          "       python -m carta.sessions.hooks catchup <project-root> [<exclude>]",
          file=sys.stderr)
    sys.exit(2)
