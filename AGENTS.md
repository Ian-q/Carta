# Agent Guidelines for Carta

**[`CLAUDE.md`](CLAUDE.md) is the single source of truth** for this repo: the CLI and MCP tables
("Carta surface — authoritative reference"), the recall-hook gate, sidecar rules, the module map,
code conventions and the development workflow. Read it first; this file only adds what agents
that read `AGENTS.md` (Codex, opencode, …) need on top. Session state and open threads are in
[`docs/HANDOFF.md`](docs/HANDOFF.md).

## Build / Test

```bash
# Dev install (Python 3.11+)
uv venv -p 3.12 .venv && uv pip install -p .venv/bin/python -e '.[dev]'
# or: pip install -e ".[dev]"

pytest                                     # full suite (CI: 3.11–3.14 + wheel smoke)
pytest carta/tests/test_config.py          # one file
pytest carta/tests/test_config.py::test_load_valid_config   # one test
python -m build                            # sdist + wheel
```

No linter is configured; follow PEP 8 and the conventions in CLAUDE.md. Tests live in
`carta/tests/` and `carta/*/tests/`; shared fixtures are in the root `conftest.py`.

Drift tests that fail when docs and code disagree: `carta/tests/test_docs_surface.py` (every
CLI subcommand and MCP tool/parameter is in CLAUDE.md's tables),
`carta/tests/test_skill_sets_in_sync.py` (`skills/` = `carta/skills/`), and the hook-script
sync test (`hooks/scripts/` = `carta/hooks/`). When you add a subcommand, MCP tool or
parameter, add it to CLAUDE.md in the same change.

## Test isolation

The root `conftest.py` (#186) applies these to every test:

Every test runs with:

- **No network.** Connections to any non-loopback host, and to loopback on the
  Qdrant (6333/6334) and Ollama (11434) ports, are refused at once with a
  `ConnectionRefusedError` naming the "test netguard" — in the pytest process and in
  Python subprocesses (`testsupport/netguard/sitecustomize.py` via `PYTHONPATH`).
  Mock the client; a test that needs a socket binds its own loopback port.
- **A throwaway HOME**: `HOME`, the `XDG_*` dirs and `CARTA_HOME` point under
  `tmp`, and `GIT_CONFIG_GLOBAL` is a temp file with an identity and signing off.
- **No update check**: `CARTA_UPDATE_CHECK=0`.
- **A per-test timeout** (`pytest-timeout`, 300 s; `@pytest.mark.timeout(N)` to
  tighten). Give every `subprocess.run` in a test a `timeout=`. Do not assert
  wall-clock durations: block the slow side on an event, use a fake clock, or bound
  the test with a timeout marker.

Never let a test reach a real model: patch `carta.search.rerank.score_pairs` for judge tests;
the BM25 encoder is faked by `offline_bm25` (`CARTA_REAL_MODEL_TESTS=1` runs the real one).
`carta/embed/pipeline.py` only re-exports: patch names where they are looked up.

## Visual Embedding (ColPali) — Agent Guidance

ColPali/ColQwen2 visual embedding (`colpali_enabled: true`) loads a ~5–8 GB model and
runs on every PDF in the corpus. This is expensive and almost never appropriate corpus-wide.

**Always scope ColPali to the directories that actually contain visual-rich content:**

```yaml
embed:
  colpali_enabled: true
  colpali_scoped_paths:
    - "docs/reference/datasheets/"   # trailing slash = directory prefix
    - "docs/diagrams/**/*.pdf"       # ** glob = recursive match
```

An empty `colpali_scoped_paths: []` (the default) means no restriction — all PDFs
are processed. Only leave it empty if you have confirmed that the entire corpus is
visual-rich enough to justify the cost.

For the OCR/VLM text-extraction pipeline (separate from ColPali), use `vision_routing`
to override the per-page routing heuristic: `auto` (default) | `ocr` | `vision` | `off`.
Set `vision_call_timeout_s` if Ollama calls time out on dense pages (default: 300 s).
`vision_num_ctx` (default 16384) is sent as Ollama's `num_ctx` on every OCR/vision call;
a "request exceeds the available context size" warning means raise it, then re-run the
failed pages with `carta embed --visual --retry-failed`.

See the "Scoping heavy visual models" section in README.md for full config reference.

**Two-pass visual embedding:** image-heavy PDF pages are processed in two passes — run `carta embed` first (fast text; queues visual pages), then `carta embed --visual` (slow, resumable: OCR text + ColPali). Scope visual work with `colpali_scoped_paths`. The `--visual` pass requires the `[visual]` extra (`pip install 'carta-cc[visual]'`); if absent it exits cleanly with install guidance.
