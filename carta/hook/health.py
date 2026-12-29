"""Health checks for the proactive-recall hook and the stale-scan judge (#138, #83).

Every layer of the recall hook fails open: the wrapper script, the search, the
judge. That is right for a hook that blocks prompt submission, and wrong for the
person trying to find out why nothing ever gets injected. These checks are the
other half of that contract: each silent failure mode the hook can fall into has
a check here that names it, with the command that fixes it.

`carta doctor` turns these into preflight checks (status "fail" is an error and
fails doctor); `carta hook explain` prints them above its per-prompt decision.

Read-only by construction: HTTP GETs against Qdrant/Ollama, and — only with
`probe=True` — one judge call to measure its latency against the configured
timeout. Nothing is pulled, written or embedded.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from carta import backend
from carta.config import (ingest_ollama_url, is_loopback_url, is_split_ollama,
                          query_ollama_url, rerank_ollama_url, stale_judge_ollama_url)

WRAPPER_NAME = "carta-prompt-hook.sh"
# The pre-#138 wrapper treated "python3 could not read the config" as "disabled".
_LEGACY_GATE_MARKER = '|| echo "False")'


@dataclass
class HealthItem:
    name: str
    status: str                      # "pass" | "warn" | "fail" | "skip"
    message: str
    suggestion: Optional[str] = None
    details: dict = field(default_factory=dict)
    fix: Optional[Callable[[], bool]] = None


def packaged_wrapper() -> Path:
    return Path(__file__).resolve().parent.parent / "hooks" / WRAPPER_NAME


# ---------------------------------------------------------------------------
# Wrapper script
# ---------------------------------------------------------------------------

def _python3_has_yaml(python3: Optional[str] = None) -> bool:
    exe = python3 or shutil.which("python3")
    if not exe:
        return False
    try:
        r = subprocess.run([exe, "-c", "import yaml"], capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


def check_wrapper(repo_root: Path, *, python3_has_yaml: Optional[Callable[[], bool]] = None
                  ) -> HealthItem:
    """Is the installed wrapper one that can actually reach carta-hook?"""
    installed = repo_root / ".carta" / "hooks" / WRAPPER_NAME
    src = packaged_wrapper()

    def _refresh() -> bool:
        from carta.embed.containment import require_writable
        require_writable(repo_root, installed)
        installed.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, installed)
        installed.chmod(installed.stat().st_mode | 0o111)
        return True

    cp_cmd = f"cp {src} .carta/hooks/{WRAPPER_NAME}"
    fix_cmd = f"carta doctor --fix (or: {cp_cmd})"
    if not src.is_file():
        # This install shipped without the hook scripts, so there is nothing to
        # copy and --fix cannot help. Say that instead of pointing at a dead end.
        cp_cmd = fix_cmd = ("reinstall carta: this install has no packaged "
                            f"{WRAPPER_NAME} to copy (expected at {src})")
    if not installed.is_file():
        return HealthItem(
            "recall_hook_wrapper", "warn",
            f".carta/hooks/{WRAPPER_NAME} not installed (fine if the Carta plugin "
            "registers the hook; required if .claude/settings.json points at it)",
            suggestion=cp_cmd, fix=_refresh if src.is_file() else None,
        )
    try:
        text = installed.read_text()
    except OSError as e:
        return HealthItem("recall_hook_wrapper", "fail", f"cannot read wrapper: {e}")

    if _LEGACY_GATE_MARKER in text:
        has_yaml = (python3_has_yaml or _python3_has_yaml)()
        if not has_yaml:
            return HealthItem(
                "recall_hook_wrapper", "fail",
                "hook wrapper never runs carta-hook: it reads the config with the "
                "python3 on PATH, which has no PyYAML, and treats that as "
                "'proactive_recall disabled' — every prompt exits silently",
                suggestion=fix_cmd, fix=_refresh if src.is_file() else None,
                details={"wrapper": str(installed), "python3": shutil.which("python3")},
            )
        return HealthItem(
            "recall_hook_wrapper", "warn",
            "hook wrapper is the old version that silently disables recall whenever "
            "python3 on PATH loses PyYAML (works today)",
            suggestion=cp_cmd, fix=_refresh if src.is_file() else None,
        )
    return HealthItem("recall_hook_wrapper", "pass", "hook wrapper is current")


def check_hook_entry_point() -> HealthItem:
    path = shutil.which("carta-hook")
    if path:
        return HealthItem("recall_hook_entry_point", "pass", f"carta-hook on PATH ({path})")
    return HealthItem(
        "recall_hook_entry_point", "fail",
        "carta-hook is not on PATH — the hook wrapper cannot run it",
        suggestion="Reinstall Carta so its console scripts are on PATH (pipx install carta-cc)",
    )


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------

def check_qdrant(cfg: dict) -> HealthItem:
    url = cfg.get("qdrant_url", "http://localhost:6333")
    budget = cfg.get("proactive_recall", {}).get("search_timeout_s", 3)
    t0 = time.monotonic()
    try:
        r = backend.qdrant("get", url, "/healthz", timeout=max(budget, 3))
        ms = int((time.monotonic() - t0) * 1000)
        if r.status_code == 200:
            return HealthItem("recall_hook_qdrant", "pass",
                              f"Qdrant reachable at {url} ({ms} ms)", details={"ms": ms})
        msg = f"Qdrant at {url} answered HTTP {r.status_code}"
    except Exception as e:
        msg = f"Qdrant unreachable at {url} ({type(e).__name__}) — every recall search fails open"
    return HealthItem(
        "recall_hook_qdrant", "fail", msg,
        suggestion="Start Qdrant, or correct qdrant_url in .carta/config.yaml",
    )


def ollama_models(url: str, timeout: float = 5) -> list[str]:
    """Names of pulled models, from GET /api/tags. Raises on connection failure."""
    r = backend.ollama("get", url, "/api/tags", timeout=timeout)
    r.raise_for_status()
    return [m.get("name", "") for m in r.json().get("models", [])]


def model_present(name: str, pulled: list[str]) -> bool:
    if name in pulled:
        return True
    if ":" not in name:
        return f"{name}:latest" in pulled
    return False


def _check_ollama_model(check: str, url: str, model: str, role: str,
                        *, severity: str = "fail",
                        key: str = "embed.ollama_url") -> HealthItem:
    try:
        pulled = ollama_models(url)
    except Exception as e:
        return HealthItem(
            check, severity,
            f"Ollama unreachable at {url} ({type(e).__name__}) — the {role} cannot run",
            suggestion=f"Start Ollama (ollama serve), or correct {key}",
        )
    if model_present(model, pulled):
        return HealthItem(check, "pass", f"{role} model '{model}' is pulled")
    return HealthItem(
        check, severity,
        f"{role} model '{model}' is not pulled on {url} — every call fails",
        suggestion=f"ollama pull {model}",
        details={"pulled": pulled},
    )


def _timeout_verdict(check: str, role: str, timeout_key: str, timeout_s: float,
                     cold_s: float, warm_s: Optional[float]) -> HealthItem:
    details = {"cold_s": round(cold_s, 2), "timeout_s": timeout_s}
    if warm_s is not None:
        details["warm_s"] = round(warm_s, 2)
    if cold_s <= timeout_s:
        return HealthItem(check, "pass",
                          f"{role} answered in {cold_s:.1f}s (limit {timeout_s}s)",
                          details=details)
    if warm_s is not None and warm_s <= timeout_s:
        return HealthItem(
            check, "warn",
            f"{role} cold start took {cold_s:.1f}s > {timeout_key}={timeout_s}s "
            f"(warm: {warm_s:.1f}s) — the first call after the model unloads times out",
            suggestion=f"Raise {timeout_key}, or keep the model loaded (OLLAMA_KEEP_ALIVE)",
            details=details,
        )
    slow = warm_s if warm_s is not None else cold_s
    return HealthItem(
        check, "fail",
        f"{role} takes {slow:.1f}s but {timeout_key} is {timeout_s}s — every call "
        "times out and is silently treated as 'no answer'",
        suggestion=f"Set {timeout_key} to at least {int(slow * 1.5) + 1}, or use a "
                   "faster/smaller judge model",
        details=details,
    )


def _probe(fn: Callable[[], object], cap_s: float) -> tuple[float, bool]:
    """Time fn(); returns (seconds, answered). fn must itself honour cap_s."""
    t0 = time.monotonic()
    try:
        ok = fn() is not None
    except Exception:
        ok = False
    return time.monotonic() - t0, ok


# ---------------------------------------------------------------------------
# Recall hook
# ---------------------------------------------------------------------------

def check_recall_hook(cfg: dict, repo_root: Path, *, probe: bool = True,
                      python3_has_yaml: Optional[Callable[[], bool]] = None
                      ) -> list[HealthItem]:
    if not cfg.get("modules", {}).get("proactive_recall", False):
        return [HealthItem("recall_hook", "skip",
                           "proactive_recall is disabled in .carta/config.yaml")]

    from carta.hook.hook import _resolve_judge_backend

    items = [
        check_wrapper(repo_root, python3_has_yaml=python3_has_yaml),
        check_hook_entry_point(),
        check_qdrant(cfg),
    ]
    pr = cfg.get("proactive_recall", {})
    ollama_url = query_ollama_url(cfg)
    llm = pr.get("ollama_model", "qwen3.5:0.8b")
    timeout_s = pr.get("judge_timeout_s", 3)
    backend = _resolve_judge_backend(cfg)

    if backend == "ollama":
        present = _check_ollama_model("recall_judge_model", ollama_url, llm,
                                      "recall judge (judge_backend: ollama)")
        items.append(present)
        if probe and present.status == "pass":
            items.append(_probe_ollama_recall_judge(ollama_url, llm, timeout_s))
    else:
        items.extend(_check_crossenc_judge(pr, timeout_s, probe=probe))
        # The LLM is still used to compress prompts over 500 characters into a
        # query. Without it those prompts fall back to their last 500 characters
        # — degraded, not dead — so this is a warning.
        items.append(_check_ollama_model(
            "recall_query_model", ollama_url, llm,
            "long-prompt query extractor (prompts > 500 chars fall back to their tail)",
            severity="warn"))
    return items


def _probe_ollama_recall_judge(url: str, model: str, timeout_s: float) -> HealthItem:
    from carta.hook.judge import ollama_yesno

    cap = max(timeout_s * 5, 30)

    def call():
        return ollama_yesno(url, model, "Answer only 'yes' or 'no'.",
                            "Is this a test?", timeout_s=cap)

    cold, ok = _probe(call, cap)
    if not ok:
        return HealthItem("recall_judge_latency", "fail",
                          f"recall judge gave no answer within {cap:.0f}s",
                          suggestion=f"Check `ollama run {model}` works")
    warm = None
    if cold > timeout_s:
        warm, _ = _probe(call, cap)
    return _timeout_verdict("recall_judge_latency", "recall judge",
                            "proactive_recall.judge_timeout_s", timeout_s, cold, warm)


def _check_crossenc_judge(pr: dict, timeout_s: float, *, probe: bool) -> list[HealthItem]:
    import importlib.util

    model = pr.get("judge_model", "Xenova/ms-marco-MiniLM-L-6-v2")
    try:
        has_fastembed = importlib.util.find_spec("fastembed") is not None
    except Exception:
        has_fastembed = False
    if not has_fastembed:
        return [HealthItem(
            "recall_judge_model", "fail",
            "judge_backend is 'crossenc' but fastembed is not installed — the judge "
            "raises on every grey-zone prompt",
            suggestion="pip install 'carta-cc[hybrid]', or set "
                       "proactive_recall.judge_backend: ollama",
        )]
    from carta.search import rerank
    snapshot = rerank.model_cache_dir() / f"models--{model.replace('/', '--')}"

    def _fetch() -> bool:
        rerank.score_pairs("warmup", ["warmup passage"], model)
        return True

    if not snapshot.exists():
        return [HealthItem(
            "recall_judge_model", "fail",
            f"recall judge model '{model}' is not cached — the hook would download it "
            "while blocking a prompt, overrun the judge timeout and stay silent",
            suggestion="carta doctor --fix", fix=_fetch,
        )]
    items = [HealthItem("recall_judge_model", "pass",
                        f"recall judge (cross-encoder '{model}') cached")]
    if probe:
        # A fresh process per prompt is what the hook is, so the cold time is the
        # one that matters; this process may already have the model loaded, in
        # which case the number is optimistic.
        cold, ok = _probe(lambda: rerank.score_pairs("probe", ["probe passage"], model),
                          timeout_s)
        if not ok:
            items.append(HealthItem("recall_judge_latency", "fail",
                                    "cross-encoder judge raised when scoring a probe pair"))
        else:
            items.append(_timeout_verdict("recall_judge_latency", "recall judge",
                                          "proactive_recall.judge_timeout_s",
                                          timeout_s, cold, None))
    return items


# ---------------------------------------------------------------------------
# Stale-scan judge (#83)
# ---------------------------------------------------------------------------

def git_hook_installed(repo_root: Path) -> bool:
    """Is Carta's managed git hook (the stale-scan shim) installed in any stage?"""
    from carta.hook.git_hook import SENTINEL_START, VALID_STAGES, _hook_path
    for stage in VALID_STAGES:
        try:
            if SENTINEL_START in _hook_path(repo_root, stage).read_text():
                return True
        except (OSError, Exception):
            continue
    return False


def check_stale_scan_judge(cfg: dict, repo_root: Optional[Path] = None, *,
                           probe: bool = True) -> list[HealthItem]:
    """The stale-scan judge only runs from the managed git hook (or `carta claude-md
    check`). A missing model is an error when that hook is installed and a warning
    otherwise, so a project that never installed it is not told it is broken."""
    sc = cfg.get("hooks", {}).get("stale_scan", {})
    if not sc.get("enabled", True):
        return [HealthItem("stale_scan_judge", "skip", "hooks.stale_scan is disabled")]
    url = stale_judge_ollama_url(cfg)
    model = sc.get("ollama_model", "qwen3.5:9b")
    timeout_s = sc.get("judge_timeout_s", 60)
    installed = repo_root is not None and git_hook_installed(repo_root)
    present = _check_ollama_model("stale_scan_judge_model", url, model, "stale-scan judge",
                                  severity="fail" if installed else "warn",
                                  key="hooks.stale_scan.ollama_url or embed.ollama_url")
    if present.status != "pass":
        present.message += (" (the git-hook scan reports every candidate as a judge error)"
                            if installed else " (git hook not installed)")
    items = [present]
    if probe and present.status == "pass":
        from carta.hook.judge import ollama_json

        def call():
            return ollama_json(url, model, "Respond with a JSON object only.",
                               'Return {"ok": true}.', timeout_s=timeout_s)

        cold, ok = _probe(call, timeout_s)
        if not ok:
            items.append(HealthItem(
                "stale_scan_judge_latency", "fail",
                f"stale-scan judge gave no answer within hooks.stale_scan.judge_timeout_s="
                f"{timeout_s}s — every supersession check would count as a judge error",
                suggestion="Raise hooks.stale_scan.judge_timeout_s or use a faster model",
                details={"elapsed_s": round(cold, 2)},
            ))
        else:
            items.append(_timeout_verdict("stale_scan_judge_latency", "stale-scan judge",
                                          "hooks.stale_scan.judge_timeout_s",
                                          timeout_s, cold, None))
    return items


# ---------------------------------------------------------------------------
# Endpoints: remote Qdrant/Ollama and the query/ingest split (#106, #116)
# ---------------------------------------------------------------------------

def _where(url: str) -> str:
    return "local" if is_loopback_url(url) else "remote"


def ollama_tags(url: str, timeout: float = 5) -> dict[str, str]:
    """{model name: digest} from GET /api/tags. Raises on connection failure."""
    r = backend.ollama("get", url, "/api/tags", timeout=timeout)
    r.raise_for_status()
    return {m.get("name", ""): m.get("digest", "") for m in r.json().get("models", [])}


def _resolve_tag(name: str, tags: dict[str, str]) -> Optional[str]:
    """The pulled name `name` refers to (`foo` means `foo:latest`), or None."""
    if name in tags:
        return name
    if ":" not in name and f"{name}:latest" in tags:
        return f"{name}:latest"
    return None


# glm-ocr needs this metadata to stop under Ollama 0.30+ (its llama.cpp runner).
_EOT_KEY = "tokenizer.ggml.eot_token_id"
_LLAMACPP_RUNNER_SINCE = (0, 30)


def check_ocr_build(url: str, model: str, timeout: float = 5) -> Optional[HealthItem]:
    """Warn about a glm-ocr build that never stops on this Ollama (#229).

    Builds pulled before the model was republished (October 2026) do not name
    their end-of-turn token. Ollama 0.30+ then runs past the end of every page:
    the call is aborted, or the page is repeated until the output cap. None when
    the model is not a glm-ocr one, or the host does not answer these requests.
    """
    try:
        shown = backend.ollama("post", url, "/api/show", json={"model": model}, timeout=timeout)
        shown.raise_for_status()
        info = shown.json()
        version = backend.ollama("get", url, "/api/version", timeout=timeout).json()["version"]
        numbers = tuple(int(n) for n in re.findall(r"\d+", version)[:2])
        is_glm = ("glm-ocr" in model or info.get("renderer") == "glm-ocr"
                  or (info.get("details") or {}).get("family") == "glmocr")
        has_eot = _EOT_KEY in (info.get("model_info") or {})
    except Exception:
        return None
    if not is_glm:
        return None
    name = "endpoint_ingest_ocr_build"
    details = {"url": url, "model": model, "ollama": version}
    if has_eot or numbers < _LLAMACPP_RUNNER_SINCE:
        return HealthItem(name, "pass", f"'{model}' can end a page on Ollama {version}",
                          details=details)
    return HealthItem(
        name, "warn",
        f"this '{model}' build does not tell Ollama {version} where a page ends: OCR calls "
        "are aborted or repeat themselves, and Carta marks those pages for a retry",
        suggestion=f"ollama pull {model} (on the host at {url}; the current build needs "
                   "Ollama 0.30+), then carta embed --visual --retry-failed; for pages "
                   "stored earlier, carta embed --visual --redo-repeated",
        details=details)


def _latency_note(ms: int, url: str, budget_s: float, key: str) -> Optional[str]:
    """A warning when a remote round trip eats a large share of the hook's budget."""
    if is_loopback_url(url) or not budget_s:
        return None
    if ms > budget_s * 1000 / 3:
        return (f"round trip {ms} ms is over a third of {key}={budget_s}s — the recall "
                "hook will often run out of budget")
    return None


def _auth_items(check: str, service: str, url: str, probe_path: str) -> list[HealthItem]:
    """What this machine's saved key for ``url`` does, and whether the server takes it
    (#192). Never contains the key. Nothing when no key is saved and none is needed."""
    from carta import auth
    from carta.sessions.consent import canonical_origin, safe_text
    cred = auth.saved_for(service, url)
    if cred is not None and not cred.sendable:
        return [HealthItem(
            check, "warn",
            f"the saved {service} key for {cred.origin} is not sent: plain http to another host",
            suggestion=f"Use https, or opt in: carta auth set {service} --url {cred.origin} "
                       "--allow-http")]
    try:
        # Qdrant answers /healthz without a key, so ask something that needs one.
        status = backend.request(service, "get", url, probe_path, timeout=5).status_code
    except Exception:
        return []                       # unreachable is reported by its own check
    if status in (401, 403):
        # The URL is repo config: name only its canonical origin in a line meant to be
        # pasted, and say where it came from before asking anyone for a key.
        target = canonical_origin(url, service)
        return [HealthItem(
            check, "fail",
            f"{service} at {target or safe_text(url)} refused this machine (HTTP {status}): "
            + ("the saved key is not accepted" if cred else "it needs a key and none is saved"),
            suggestion=(
                f"This address comes from this repo's config. If you trust it with a key: "
                f"carta auth set {service} --url {target}" if target else
                "No key can be sent to this address: the URL in this repo's config must be "
                "a bare scheme://host[:port]"))]
    if cred is None:
        return []
    if 200 <= status < 300:
        return [HealthItem(check, "pass", f"{service} key for {cred.origin} is sent and accepted")]
    return [HealthItem(
        check, "warn",
        f"{service} key for {cred.origin} is sent, but the server answered HTTP {status}, "
        "so whether it is accepted is unknown")]


def check_server_trust(cfg: dict) -> list[HealthItem]:
    """Whether this machine approved the servers (and project) the config names
    (``carta.trust``). Files only."""
    from carta import trust
    found = trust.problems(cfg)
    problem = trust._load()[1]
    items = [HealthItem("trust_file", "warn", problem)] if problem else []
    if not found:
        return [HealthItem("server_trust", "pass",
                           "this machine trusts every server this project uses"), *items]
    return [HealthItem(
        "server_trust", "fail",
        "not approved on this machine, so nothing is sent and recall is off: "
        + "; ".join(p.text for p in found),
        suggestion="Correct .carta/config.yaml" if all(p.kind == "invalid" for p in found)
                   else "Fix the file named above" if any(p.kind == "store" for p in found)
                   else "Run `carta trust` in this project to review and decide"), *items]


def check_endpoints(cfg: dict) -> list[HealthItem]:
    """Reachability, round-trip time and models for every backend the config names.

    Runs whether or not the recall hook is enabled: `carta search` and `carta embed`
    need these too. In a split-host setup (embed.ingest_ollama_url set), both Ollama
    hosts are checked for the models THEIR path uses, and the embedding model is
    compared across them: documents embedded by one build and queries by another
    land in different vector spaces, which looks like bad recall, not an error.
    """
    items: list[HealthItem] = []
    pr = cfg.get("proactive_recall", {}) or {}
    embed = cfg.get("embed", {}) or {}
    budget = float(pr.get("search_timeout_s", 3) or 0)
    embed_model = embed.get("ollama_model", "nomic-embed-text:latest")

    # Qdrant -------------------------------------------------------------
    q_url = str(cfg.get("qdrant_url", "http://localhost:6333")).rstrip("/")
    t0 = time.monotonic()
    try:
        r = backend.qdrant("get", q_url, "/healthz", timeout=5)
        ms = int((time.monotonic() - t0) * 1000)
        if r.status_code == 200:
            note = _latency_note(ms, q_url, budget, "proactive_recall.search_timeout_s")
            items.append(HealthItem(
                "endpoint_qdrant", "warn" if note else "pass",
                f"Qdrant ({_where(q_url)}) reachable at {q_url}, {ms} ms" + (f" — {note}" if note else ""),
                details={"url": q_url, "ms": ms, "remote": not is_loopback_url(q_url)}))
        else:
            items.append(HealthItem("endpoint_qdrant", "fail",
                                    f"Qdrant at {q_url} answered HTTP {r.status_code}",
                                    details={"url": q_url}))
    except Exception as e:
        items.append(HealthItem(
            "endpoint_qdrant", "fail",
            f"Qdrant ({_where(q_url)}) unreachable at {q_url} ({type(e).__name__})",
            suggestion=("Check the network path to the Qdrant host (VPN/tailnet up?), "
                        "or correct qdrant_url" if not is_loopback_url(q_url)
                        else "Start Qdrant, or correct qdrant_url in .carta/config.yaml"),
            details={"url": q_url}))
    if items[-1].status != "fail":
        items += _auth_items("endpoint_qdrant_auth", backend.QDRANT, q_url, "/collections")
    from carta import auth
    problem = auth.file_problem()
    if problem:
        items.append(HealthItem("credentials_file", "warn", problem))

    # Ollama: query, then ingest when split -------------------------------
    q_ollama = query_ollama_url(cfg)
    i_ollama = ingest_ollama_url(cfg)
    split = is_split_ollama(cfg)

    def _ollama(check: str, url: str, role: str, key: str, *, down_status: str,
                note_budget: bool) -> Optional[dict]:
        t0 = time.monotonic()
        try:
            tags = ollama_tags(url)
        except Exception as e:
            refused = getattr(getattr(e, "response", None), "status_code", None) in (401, 403)
            if refused:
                items.extend(_auth_items(f"{check}_auth", backend.OLLAMA, url, "/api/tags"))
                return None
            items.append(HealthItem(
                check, down_status,
                f"{role} Ollama ({_where(url)}) unreachable at {url} ({type(e).__name__})",
                suggestion=(f"Check the network path to that host, or correct {key}"
                            if not is_loopback_url(url)
                            else f"Start Ollama (ollama serve), or correct {key}"),
                details={"url": url}))
            return None
        ms = int((time.monotonic() - t0) * 1000)
        note = _latency_note(ms, url, budget, "proactive_recall.search_timeout_s") \
            if note_budget else None
        items.append(HealthItem(
            check, "warn" if note else "pass",
            f"{role} Ollama ({_where(url)}) reachable at {url}, {ms} ms"
            + (f" — {note}" if note else ""),
            details={"url": url, "ms": ms, "remote": not is_loopback_url(url)}))
        if auth.saved_for(backend.OLLAMA, url) is not None:
            items.extend(_auth_items(f"{check}_auth", backend.OLLAMA, url, "/api/tags"))
        return tags

    def _need(check: str, url: str, tags: dict, model: str, role: str, status: str):
        if _resolve_tag(model, tags):
            items.append(HealthItem(check, "pass", f"'{model}' pulled on {url} ({role})"))
        else:
            items.append(HealthItem(
                check, status, f"'{model}' is not pulled on {url} — {role} fails",
                suggestion=f"ollama pull {model} (on the host at {url})",
                details={"url": url, "pulled": sorted(tags)}))

    q_role = "query" if split else "query + ingest"
    q_tags = _ollama("endpoint_ollama_query", q_ollama, q_role.capitalize(),
                     "embed.ollama_url", down_status="fail", note_budget=True)
    if q_tags is not None:
        _need("endpoint_query_embed_model", q_ollama, q_tags, embed_model,
              "query embedding", "fail")

    if split:
        # A laptop away from the GPU host can still search; only `carta embed`
        # needs the ingest host, so it being down is a warning.
        i_tags = _ollama("endpoint_ollama_ingest", i_ollama, "Ingest",
                         "embed.ingest_ollama_url", down_status="warn", note_budget=False)
        if i_tags is not None:
            _need("endpoint_ingest_embed_model", i_ollama, i_tags, embed_model,
                  "document embedding", "fail")
    else:
        i_tags = q_tags  # one host serves both paths; its embed model is checked above

    # OCR + vision live on the ingest host — the only host when not split. Checked
    # here in both cases: doctor-in-project skips phase 3's fixed model list.
    if i_tags is not None:
        for key, default, role in (
            ("ocr_model", "glm-ocr:latest", "OCR of image-heavy pages"),
            ("ollama_vision_model", "qwen3-vl:8b-instruct", "vision descriptions"),
        ):
            _need(f"endpoint_ingest_{key}", i_ollama, i_tags,
                  embed.get(key, default), role, "warn")
        ocr_tag = _resolve_tag(embed.get("ocr_model", "glm-ocr:latest"), i_tags)
        if ocr_tag:
            build = check_ocr_build(i_ollama, ocr_tag)
            if build is not None:
                items.append(build)

    # The LLM reranker on its own host (#192). It fails open, so this is a warning.
    # The stale-scan judge's host is checked by check_stale_scan_judge.
    rr = (cfg.get("search") or {}).get("rerank") or {}
    r_ollama = rerank_ollama_url(cfg)
    if rr.get("enabled") and rr.get("backend") == "llm" and r_ollama != q_ollama:
        r_tags = _ollama("endpoint_ollama_rerank", r_ollama, "Rerank",
                         "search.rerank.llm_ollama_url", down_status="warn", note_budget=False)
        if r_tags is not None:
            _need("endpoint_rerank_model", r_ollama, r_tags,
                  rr.get("llm_model", "qwen3.5:0.8b"), "LLM reranking", "warn")

    if split:
        if q_tags is not None and i_tags is not None:
            q_name, i_name = _resolve_tag(embed_model, q_tags), _resolve_tag(embed_model, i_tags)
            if q_name and i_name:
                qd, idg = q_tags.get(q_name, ""), i_tags.get(i_name, "")
                if qd and idg and qd != idg:
                    items.append(HealthItem(
                        "endpoint_embed_model_match", "fail",
                        f"'{embed_model}' differs between the query host ({qd[:12]}) and the "
                        f"ingest host ({idg[:12]}) — documents and queries are embedded by "
                        "different builds, so search quality silently degrades",
                        suggestion=f"Pull the same '{embed_model}' on both hosts "
                                   "(ollama pull on each), then re-embed if the ingest one changed",
                        details={"query_digest": qd, "ingest_digest": idg}))
                elif qd and idg:
                    items.append(HealthItem(
                        "endpoint_embed_model_match", "pass",
                        f"'{embed_model}' is the same build on both hosts ({qd[:12]})"))
    return items
