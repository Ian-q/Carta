## Project

**Carta**

Carta is a semantic memory sidecar for Claude Code that gives agents automatic access to project documentation and session memory. It chains Qdrant vector storage, Ollama embeddings, and a smart context injection hook so relevant knowledge surfaces when Claude is working — without manual recall. It has three tiers: an MCP server for Claude-initiated operations, a proactive-recall hook that decides what to inject, and a CLI for human-initiated setup and batch work. A deterministic graph arm (`carta impact`) answers which docs describe a given file.

**Core Value:** Relevant project knowledge surfaces automatically when Claude is working — without manual recall and without context noise.

### Constraints

- **Tech stack:** Python 3.11+, Qdrant client, Ollama HTTP API, MCP stdio server — no new infra
- **Compatibility:** Embed pipeline fixes must not regress existing sidecar state or Qdrant collections
- **Sequencing:** MCP server wraps the same embed pipeline — reliability fixes (batch upsert, timeout) are prerequisites before exposing `carta_embed` via MCP
- **Local only:** All judging runs on local Ollama. The **proactive-recall hook** blocks prompt submission, so its judge stays a small ≤2B model (default `qwen3.5:0.8b`) to keep latency acceptable. The **stale-scan / claude-md supersession judge** runs pre-push / on-demand (not on prompt submission), so it deliberately uses a larger, higher-precision model (default `qwen3.5:9b`) — #84 validated it rejects all known real-world false positives; its per-host latency is a separate tuning concern (#86).

## Technology Stack

## Languages
- Python 3.11+ - Core application, CLI, scanning, embedding pipeline
- Bash - Installation script, shell integration hooks
- YAML - Configuration files, frontmatter in markdown docs
## Runtime
- Python 3.11 or later (specified in `pyproject.toml`)
- pip / setuptools (modern Python packaging)
- Lockfile: Not detected (uses direct `pyproject.toml` dependencies)
## Frameworks
- argparse (stdlib) - CLI argument parsing in `carta/cli.py`
- pathlib (stdlib) - File system operations
- pytest 7.0+ - Test runner and framework (dev dependency)
- unittest.mock (stdlib) - Mocking in tests
- setuptools 61.0+ - Package building and installation
- shutil, subprocess (stdlib) - File operations and process management
## Key Dependencies
- qdrant-client 1.7+ - Vector database client for Qdrant integration (`carta/embed/embed.py`, `carta/embed/orchestrator.py`, `carta/search/search.py`); build clients with `carta/qdrant.py::make_client`
- PyMUPDF 1.23+ (pymupdf) - PDF text extraction
- requests 2.31+ - HTTP client library
- PyYAML 6.0+ - YAML parsing for config and frontmatter
## Configuration
- `CARTA_QDRANT_URL` / `CARTA_OLLAMA_URL` - **Seed values, not runtime overrides.** Read only by `carta/install/bootstrap.py` (at `carta init`, to write the URL *into* the config) and `carta/install/preflight.py` (so a remote backend isn't reported as down). `load_config` never consults them, so setting one at runtime does **not** redirect `carta search`, the MCP tools, or the hook — those follow `qdrant_url` / `embed.ollama_url` in `.carta/config.yaml`. To point an existing project elsewhere, edit the config.
- `PYTHONPATH` - Set during tests in `carta/tests/test_cli.py`
- `CARTA_UPDATE_CHECK=0` - Turns off the passive "newer version on PyPI" notice (same as `update_check: false` in config, for CI and the test suite); `carta update` itself is unaffected
- `pyproject.toml` - Single source of truth for package metadata and dependencies
## Platform Requirements
- Python 3.11+ (command: `python3 --version`)
- Git (for project detection in bootstrap)
- Docker (strongly recommended for running Qdrant and Ollama containers)
- **Qdrant** - Vector database service (Docker: `docker run -p 6333:6333 qdrant/qdrant`)
- **Ollama** - Local LLM embedding service (https://ollama.ai)
- Docker environment or system with Python 3.11+
- Network access to Qdrant API (default port 6333)
- Network access to Ollama API (default port 11434)
- No cloud services required - all runs locally
## Special Considerations
- Package installed via `pipx`, `pip`, or `uvx` exposes `carta` command
- Symlink checks in `carta/cli.py:_platformio_carta_paths_on_path()` to detect PlatformIO conflicts
- `carta init` copies only the skills and hook scripts into the project; the package itself is not copied (the old `.carta/carta/` runtime copy is retired)
- All embeddings use 768-dimensional vectors (nomic-embed-text standard)
- Defined as `VECTOR_DIM` in `carta/embed/embed.py`

## Conventions

## Naming Patterns
- Module files use snake_case: `cli.py`, `embed.py`, `parse.py`, `scanner.py`, `bootstrap.py`
- Test files follow pytest convention: `test_*.py` (e.g., `test_cli.py`, `test_config.py`)
- Package initialization: `__init__.py` (often empty or minimal)
- Private/internal functions use leading underscore: `_embed_lock_read_pid()`, `_check_qdrant()`, `_deep_merge()`, `_estimate_tokens()`
- Public functions use verb-based snake_case: `find_config()`, `parse_frontmatter()`, `chunk_text()`, `is_excluded()`, `run_embed()`, `run_scan()`
- Helper functions follow pattern: `is_*()`, `get_*()`, `check_*()`, `run_*()`
- Local variables and parameters use snake_case: `repo_root`, `cfg_path`, `chunk_index`, `max_tokens`
- Class variables and constants use UPPERCASE: `REQUIRED_FIELDS`, `DEFAULTS`, `VECTOR_DIM`, `DEFAULT_HOMELESS_ROOT_WHITELIST`, `CARTA_PACKAGE_DIR`
- Collection names use pattern: `{project_name}_{type_}` (e.g., `test-project_doc`)
- Type hints used throughout for function parameters and returns: `def load_config(path: Path) -> dict:`
- Optional types: `Optional[dict]`, `Optional[str]`
- Generic collections: `list[dict]`, `list[str]`, `dict[str, int]`
## Code Style
- Python 3.11+ syntax (modern type hints, walrus operator acceptable)
- Line length: not strictly enforced but tends toward ~100 chars
- Spaces: 4-space indentation (PEP 8 standard)
- Imports: organized in sections (stdlib, third-party, local)
- No explicit linter configured (no .pylintrc, ruff.toml, or black config)
- Code follows PEP 8 conventions organically
- Type hints are used but not strictly validated with mypy
## Import Organization
- No aliases configured; absolute imports from package root (`from carta.config import ...`)
- Relative imports avoided in favor of explicit package paths
## Error Handling
- Custom exception class for config errors: `ConfigError` in `carta/config.py`
- Try-except blocks catch specific exceptions before generic ones
- File operations use `missing_ok=True` on `Path.unlink()` for idempotency
- OSError caught broadly for file system operations that may fail intermittently
- `sys.exit(0)` for success
- `sys.exit(1)` for generic errors
- `sys.exit(128 + signum)` for signal handlers
- Error messages printed to `sys.stderr` before exit
## Logging
- Status messages to stdout: `print(f"Initialising Carta for project: {project_name}")`
- Errors to stderr: `print(f"Error: {e}", file=sys.stderr)`
- Flush often for long-running operations: `print("...", flush=True)`
- Progress/summary output: `print(f"Embedded: {summary['embedded']}, Skipped: {summary['skipped']}")`
- No logging module (logging.getLogger) used
- No log levels (DEBUG, INFO, WARNING)
- Messages are human-readable and immediate
## Comments
- Docstrings on public functions explain purpose, arguments, return value
- Inline comments explain non-obvious logic (e.g., FT-5 comment in `cli.py` line 113)
- Heuristic explanations: "Token estimate. Uses max of word-count and char-count..." in `parse.py`
- Complex sections marked with comment blocks: `# ---------------------------------------------------------------------------`
- Args/Returns documented in natural language
- Type hints in function signature preferred over docstring type annotations
## Function Design
- Prefer explicit parameters over **kwargs
- Use Path objects for file paths, not strings
- Config dict (cfg) passed as parameter rather than globals
- Optional parameters have defaults and type hints
- Functions return early to reduce nesting (e.g., line 82-90 in `parse.py`)
- Multiple return types acceptable: `None` on failure, dict/list on success
- Tuples or dicts used to return multiple values
## Module Design
- No __all__ defined; all public functions are importable
- Modules are cohesive: `embed.py` handles embedding/upserting, `parse.py` handles PDF extraction, `scanner.py` handles doc structure checking
- Package `__init__.py` files are minimal (often empty except version in `carta/__init__.py`)
- No re-exports of submodule contents

## Development Workflow (Superpowers)

This project uses the **Superpowers** skill flow. Invoke skills before acting (see `using-superpowers`), and follow this progression for any non-trivial change:

- **`brainstorming`** — turn an idea/issue into an approved design before touching code. Mandatory before creative work.
- **`writing-plans`** — convert the approved spec into a phased implementation plan. Specs live in `docs/superpowers/specs/`, plans in `docs/superpowers/plans/`.
- **`test-driven-development`** — write the failing test before the implementation, for every feature and bugfix.
- **`executing-plans` / `subagent-driven-development`** — execute the plan with review checkpoints.
- **`systematic-debugging`** — for any bug, test failure, or unexpected behaviour, before proposing a fix.
- **`verification-before-completion`** — run the verification commands and confirm output before claiming anything is done.
- **`finishing-a-development-branch`** — decide merge/PR/cleanup once work is complete.

Retrieval-quality changes are validated against a private eval corpus — the run commands and baselines are in the maintainer's auto-memory, not this repo.

**This repo is public.** Never commit content from the private projects Carta is dogfooded on — no names, paths, hosts, part or supplier names, or quoted docs; use fictional examples. Aggregate numbers are fine. (The history was rewritten once, in 2026-10, to purge exactly this.)

## Tracking conventions

**Starting a session?** [`docs/HANDOFF.md`](docs/HANDOFF.md) holds the current state, the
decisions already settled (with their numbers, so they are not re-derived), the release
mechanics, and the open threads. Rewrite it at each handoff rather than appending.

**Where each fact lives.** Issues + [Project #4](https://github.com/users/Ian-q/projects/4) own
status, size, area, and sequencing. [`docs/ROADMAP.md`](docs/ROADMAP.md) owns how subsystems relate
and why approaches were taken or abandoned — it holds **no** per-issue status, deliberately. A
sentence that would become false when an issue closes belongs on the board, not in the ROADMAP.

**When you open an issue,** add it to the board and set `Area` (Retrieval / Vision/OCR / Hooks /
Docs / Infra / Embed) and `Size` (S/M/L/XL). Add a `blocked by` dependency only where sequencing is
genuine:

```bash
gh project item-add 4 --owner Ian-q --url https://github.com/Ian-q/Carta/issues/<N>
gh api --method POST repos/Ian-q/Carta/issues/<blocked>/dependencies/blocked_by -F issue_id=<blocker_rest_id>
```

**Trap when editing the `Area` field:** `updateProjectV2Field`'s `singleSelectOptions` **replaces the
entire option list**, and GitHub **reissues every option id** — not just the added one. Always send
all options, and always re-read the ids from the mutation's own response afterwards. Any id you
recorded earlier (including in a plan) is dead.

**Always write `Closes #N` in PR bodies.** #79 and #80 shipped in PR #91 and sat open for two months
because the PR named them in its title but declared no closing reference.

There is no automated board linter (proj-a's `roadmap_watchdog.py` was deliberately not ported —
its checks are date-derived and Carta carries no dates). These conventions are the only thing
keeping the board honest.

## Carta surface — authoritative reference

> Hand-maintained and authoritative for the current Carta surface.

### CLI — `carta <command>` (or `python -m carta <command>`)

| Command | Purpose |
|---------|---------|
| `init` | Bootstrap Carta in a repo (config, collections, skills, hook). Skills always come from the package (`carta/skills/`), never the repo's own `skills/` (`CARTA_DEV_REPO_SKILLS=1` in Carta's checkout only). Skips copying when the `carta-cc` plugin is active for that repo (it provides them; `carta/install/plugin.py`); a plugin turned off only by the repo's own settings gets a project-local copy, never `~/.claude/skills` |
| `scan` | Structural doc scan → `.carta/scan-results.json` (no LLM) |
| `embed` | Extract/chunk/embed pending docs → Qdrant, and re-embed docs whose content changed since they were embedded (hash vs sidecar; `carta/embed/staleness.py`). `--visual` drains image-heavy pages (two-pass); `--repair` re-embeds damaged points. `.xlsx`/`.csv` sources embed text-bearing cells only (frame names + notes; numerics stay out), mirrored to `.carta/companions/` |
| `search` | Hybrid (BM25 + dense, RRF) semantic search, one result per file; each result also carries up to `search.passages_per_result - 1` (default 2) runner-up chunks of that file as `passages` (#153; the hook turns them off). `--hypothetical TEXT` blends a caller-written hypothetical answer into the dense lane only (HyDE; `carta/search/hyde.py`). If the BM25 query cannot be encoded (fastembed missing or its model unloadable), a hybrid collection is searched dense-only with a stderr notice, never silently empty (#180). `--trace <substring>` reports per-stage ranks and scores (bm25 rank / dense rank + raw cosine / intra-RRF / fused / final) for matching paths, and for a document that is *not* in the results names the narrowing that dropped it — fusion, dedup, rerank, the visual cap, or falling below `top_n` — distinguishing a ranking loss from one never retrieved at all |
| `focus` | Deep retrieval scoped to **one file**: page-anchored passages, an outline (omit query), and table/figure pages as images. Two-step partner to `search` (locate → go deep) |
| `audit` | Embed-pipeline **data integrity** check → JSON |
| `doctor` | Diagnose environment (Qdrant/Ollama/models); `--fix` auto-installs. Also counts nested/junk sidecars (`sidecar_hygiene` in `--json`); `--fix` moves them to `.carta/quarantine/<ts>/` (never deletes); warns when that folder is not git-ignored |
| `eval` | Score retrieval quality against an eval set; `slice:` on a query adds per-slice metrics, `--compare BASELINE.json` adds paired-bootstrap CIs vs a saved `--json` run |
| `remember` | Capture a curated note (quirk / bug-note / helpful-note); `--about <file>` associates it with a source file |
| `status` | System-wide status across registered projects (`~/.carta/registry.json`). Git worktrees of a project collapse into a `+N worktrees` count on its main row; `--worktrees` lists them |
| `statusline` | Status-line widget output (embed progress) |
| `hook` | Install/run the stale-reference git hook (`hook install`, `hook check`; pre-push default) |
| `claude-md` | Reconcile CLAUDE.md against the docs graph: `check` reports superseded sections (JSON), `record` stamps the sync sidecar. Pairs with the `/claude-md-sync` skill |
| `impact` | Reverse lookup over the graph arm: `impact <path>...` or `impact --diff [range]` → the docs that name those paths, ranked, with evidence lines (`--json`). No model, Qdrant or Ollama (`carta/graph/query.py`) |
| `graph` | The deterministic edge store at `.carta/graph/edges.db`: `graph build` (incremental by content hash; `--force`), `graph status` (never builds), `graph replay` (PR-replay eval over git history against popularity and basename baselines; reads git objects only, needs no config; `carta/graph/eval/`) |
| `export` / `import` | Share / restore embeddings + sidecars (session collections only with `--include-sessions`) |
| `sessions` | Session memory (#137): `sessions approve [--revoke]` gives this machine's consent for the hooks to index this project to its current endpoints; `sessions index [--backfill]` indexes Claude Code transcripts into `{project}_sessions`; `sessions brief` prints the SessionStart primer (≤15 lines, payloads only, no model call, silent when Qdrant is down); `sessions hook stop\|session-start` is the hook entry point (stdin JSON, always exit 0) |
| `recall` | Search past sessions: `recall "<words>" [--since 14d] [--worktree X\|.] [--branch B] [--limit N] [--json]` → session records with date, worktree, refs and the matching passages (`carta/sessions/recall.py`). `carta eval` scores a set with `target: sessions` (or `--sessions`) against it |
| `update` | Self-update the installed package |

### MCP — `carta-mcp` (stdio, `carta/mcp/server.py`)

Claude-initiated tools: `carta_search`, `carta_focus`, `carta_embed`, `carta_scan`, `carta_remember`,
`carta_impact` (the `carta impact --json` object; the graph package is imported inside the handler),
`carta_recall` (past sessions; same results as `carta recall --json`).
`carta_search` runs the CLI's `run_search` (hybrid, one result per file, rerank when enabled — same
ranking as `carta search`; `top_k` sets the depth) and takes an optional `hypothetical` (HyDE) — the calling agent writes it; Carta never
generates one (a local 9b writer did not help — see the HyDE spec).

### Hook — `carta-hook` (+ `carta/hooks/*.sh`)

Session memory adds two more scripts (copies in `carta/hooks/` for `carta init`, in
`hooks/scripts/` for the plugin's `hooks/hooks.json`): `carta-stop-hook.sh` on **Stop** and
**SessionEnd** starts a detached `carta sessions index --session <transcript>` and returns at
once (Stop at most once per `sessions.stop_hook_min_interval_s`, default 300), and
`carta-session-start-hook.sh` on **SessionStart** prints `carta sessions brief`, then starts a
detached catch-up that indexes this project's transcripts changed since their last indexed
record — the tail of a crashed session that never fired SessionEnd (#193; at most once per
`sessions.catchup_min_interval_s`, default 3600; window clamped to 14 days). Both are
fail-open and silent. There is deliberately no PreToolUse hook and no daemon.

**Repo config is not consent.** A cloned repo can commit `sessions.enabled: true` with a
`qdrant_url` / Ollama URL it controls, so every automatic path (both hooks and their detached
children, which re-check) also needs a machine-local approval: `carta sessions approve`
(`--revoke`, `--yes`) writes `<carta home>/sessions-approved.json`, keyed by the resolved main
checkout and recording the Qdrant URL, the session-embedding Ollama URL (`ingest_ollama_url`) and
the time (`carta/sessions/consent.py`). The children bind the check to the config they index
with: they run `carta sessions index --session <t> --approved-endpoints <qdrant> <ollama>`
(hidden flag), which reloads the config and refuses unless it is approved for exactly those, and
the catch-up re-checks before every transcript. Endpoints with control/non-ASCII characters,
userinfo, a fragment, or no http(s) host cannot be approved. An endpoint change voids it; the catch-up never indexes
transcripts modified before the approval. Unapproved, the hooks contact nothing and SessionStart
prints one line saying how to approve. `carta sessions index` run by hand is not gated (it prints
the destination); `carta doctor` shows the approval.

Pre-prompt-submit proactive recall with a three-zone gate on the **top hit**.
On the hybrid path it reads two different signals — **lane rank for agreement,
the dense lane's raw cosine for relevance** — and never thresholds the fused
RRF score, whose scale depends on `rrf_k` and lane count:

1. `dense_score` present and **< `low_threshold`** → **silent** (the only route
   to silent: measured irrelevance). A top hit with no `dense_score` — e.g.
   BM25-only — is never silenced.
2. else top hit within **`agree_rank`** (default **1**, 0-indexed — i.e. rank 0 in both)
   → **inject**, no judge call.
3. else → the **gray-zone judge**; inject on yes, silent on no or timeout.

The judge is a local **cross-encoder** by default (`proactive_recall.judge_backend: auto` →
crossenc when fastembed is installed, else the Ollama judge;
`judge_model` `Xenova/ms-marco-MiniLM-L-6-v2`, `judge_threshold` −10.4 — a raw logit, not a
probability): it scores query-vs-passage directly, needs no Ollama, and costs ~10 ms warm /
~0.5 s cold in the fresh process the hook is. `judge_backend: ollama` keeps the yes/no LLM
judge. Thresholds are derived with `carta/hook/eval/calibrate.py`, not by feel; fastembed
models cache in `~/.carta/models/fastembed` (never `$TMPDIR`, which the OS reaps).

`low_threshold` (**0.65**) and `agree_rank` (**1**) are calibrated (#118) with
`calibrate gate`, which sweeps them through this gate over an eval corpus plus off-corpus
prompts: 0.65 sits under the weakest relevant top hit (0.651) and above the no-answer band
(0.600–0.659). The dense cosine does **not** otherwise separate relevant from irrelevant top
hits (they overlap almost entirely), so it is a floor for "nothing answers this", not a
relevance score — the judge does the discriminating.

Non-hybrid (plain cosine, no lane ranks) collections fall back to the legacy
`low_threshold` / `high_threshold` gate, which is still calibrated for them.
All paths exit 0 (fail-open). Logic in `carta/hook/hook.py`.

Each invocation appends one JSONL calibration record to
`~/.carta/traces/<project_name>/hook-YYYY-MM.jsonl` — machine-level state
outside every repo, because the record holds the derived query (the prompt
verbatim for prompts ≤500 chars). Disable with `proactive_recall.trace: false`.

A second, opt-in hook — `carta hook` — installs a managed git `pre-push` (or
`pre-commit`) shim that scans changed docs and warns when a section has been
superseded by an authoritative doc in the graph. Warn-only by default; fail-open.
Core in `carta/hook/stale_scan.py`; shim install/removal in `carta/hook/git_hook.py`;
shared yes/no judge in `carta/hook/judge.py`. Run on demand as a whole-branch pre-PR
audit with `carta hook check --diff [range]` (default range `<default-branch>...HEAD`;
`--fail-on-stale` to exit non-zero).

After a doc change, `carta hook check` also nudges toward `/claude-md-sync` when CLAUDE.md may
have drifted from the docs. The sync itself runs via the `/claude-md-sync` skill (detect →
agent drafts → human approves → `carta claude-md record`); metadata lives out-of-band in
`.carta/sidecars/CLAUDE.md.sync.yaml`.

### Sidecars

Embedding state lives at `.carta/sidecars/<source-path-relative-to-repo>.embed-meta.yaml`
— mirrors the source tree, **not** colocated beside the file (`carta/embed/induct.py::sidecar_path`).
The name keeps the source extension (`docs/foo.md` → `docs/foo.md.embed-meta.yaml`), so same-stem
files (`foo.md` + `foo.pdf`) never share a sidecar (#89).

`.md`/`.pdf` sidecars written before #89 carry the **legacy extension-stripped** name
(`docs/foo.embed-meta.yaml`) and keep working without a re-embed: `sidecar_path` falls back to a
legacy sidecar only when its recorded `current_path` names that file (or, with none recorded, it is
the only same-stem source), and `is_canonical_sidecar` accepts it only while no new-name sidecar
exists. `carta embed` (at start) and `carta doctor --fix` rename them in place
(`carta/embed/sidecar_names.py`: contents, `sidecar_id` and point ids unchanged; never deletes or
overwrites); ambiguous ones are left and listed by `carta doctor`. `carta import` writes legacy-named
bundled sidecars under the new name. Spreadsheets (`.csv`/`.xlsx`) never had a stripped name.

Walk sidecars only through `carta/embed/sidecar_walk.py::iter_sidecar_files` — never
`rglob` `.carta/sidecars/`. It skips **nested junk** (any `.carta` segment below
`sidecars/`, e.g. a git worktree's tracked sidecar tree swept in by the old unfenced
legacy migration) and **junk-name** sidecars (`~$*`, `.~lock*`, `._*`, `.DS_Store`,
`Thumbs.db`). The legacy co-located migration (`migrate_sidecars`) is fenced: it never
enters `.carta`/`.claude`/`.worktrees`/`.git`/`node_modules`, nested repos or
`excluded_paths`, needs the source beside the sidecar, and never deletes. Exclusion is
one rule, `carta/graph/paths.py::is_excluded_rel` (the scanner and embed induction
delegate to it); junk names and `.worktrees/` apply whatever the config says.

### Module map (`carta/`)

`embed/` extract→chunk→embed→upsert + sidecar lifecycle: `orchestrator.py` (`run_embed`,
`run_embed_file`, the per-file watchdog), `file_embed.py` (`_embed_one_file` and its named
stages), `visual_drain.py` (`carta embed --visual`), `discovery.py` (induction walk, pending
files), `sidecar_updates.py` (sidecar merges, re-embed lifecycle, migrations),
`colpali_scope.py`, `perf.py`; `pipeline.py` is only a re-export shim for old imports, so patch
names where they are looked up, never there · `search/` hybrid retrieval: `search.py`
(`run_search`: fusion, visual cap, dedup, rerank, trace stages), `hybrid.py` (lane queries,
client-side RRF, query embedding), `focus.py` (`run_focus`), plus rerank/related-graph ·
`qdrant.py` the one Qdrant client factory · `cli.py` `build_parser()` + the `COMMANDS`
dispatch table · `scanner/` structural scan · `audit/`
embed-integrity scan · `eval/` retrieval eval · `vision/` PDF routing/OCR/ColPali ·
`mcp/` MCP server · `hook/` recall judge (`hooks/` = shell entry) · `memory/` note
capture · `install/` bootstrap/preflight/auto-fix · `update/` self-update · `ui/`
status rendering · `graph/` the deterministic arm: mention extractor, SQLite edge store,
`carta impact` ranking, the `missing_path_mention` scan finding, optional symbol edges from an
external index (`graph/symbols.py`: universal-ctags or a symbols file; off by default), and `graph/eval/` the
PR-replay eval (stdlib + PyYAML only; must never import the vector stack or `carta.scanner`).

### Which command? (full table in README / AGENTS.md)

`carta scan` / `/doc-audit` = doc structure · `carta audit` / `carta doctor` =
embed-data integrity & environment · `carta eval` = retrieval quality ·
`carta impact` = which docs describe the files I changed.

<!-- Carta is active. Collections: doc-audit-cc_doc, doc-audit-cc_session, doc-audit-cc_notes -->
