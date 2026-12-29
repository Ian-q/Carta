## Project

**Carta**

Carta is a semantic memory sidecar for Claude Code that gives agents automatic access to project documentation and session memory. It chains Qdrant vector storage, Ollama embeddings, and a smart context injection hook so relevant knowledge surfaces when Claude is working — without manual recall. It has three tiers: an MCP server for Claude-initiated operations, a proactive-recall hook that decides what to inject, and a CLI for human-initiated setup and batch work. A deterministic graph arm (`carta impact`) answers which docs describe a given file.

**Core Value:** Relevant project knowledge surfaces automatically when Claude is working — without manual recall and without context noise.

### Constraints

- **Tech stack:** Python 3.11+, Qdrant client, Ollama HTTP API, MCP stdio server — no new infra
- **Compatibility:** Embed pipeline fixes must not regress existing sidecar state or Qdrant collections
- **Sequencing:** MCP server wraps the same embed pipeline — reliability fixes (batch upsert, timeout) are prerequisites before exposing `carta_embed` via MCP
- **Local only:** All judging runs locally. The **proactive-recall hook** blocks prompt submission, so its judge is a local cross-encoder by default (`Xenova/ms-marco-MiniLM-L-6-v2` via fastembed, ~10 ms warm); the Ollama fallback (`judge_backend: ollama`) stays a small ≤2B model (default `qwen3.5:0.8b`) to keep latency acceptable. The **stale-scan / claude-md supersession judge** runs pre-push / on-demand (not on prompt submission), so it deliberately uses a larger, higher-precision model (default `qwen3.5:9b`) — #84 validated it rejects all known real-world false positives; its per-host latency is a separate tuning concern (#86).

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
- mcp >=1.7.1,<2 - MCP stdio server (`carta/mcp/server.py`); capped because mcp 2.0 removed `mcp.server.fastmcp`
- fastembed 0.4+ - BM25 lane and the recall hook's cross-encoder judge; a core dependency since #180 (the `hybrid` extra is a no-op alias)
- Extras: `visual` (torch/transformers/accelerate/pillow/numpy/psutil for ColPali), `spreadsheet` (openpyxl), `dev` (pytest, pytest-timeout, openpyxl)
## Configuration
- `CARTA_QDRANT_URL` / `CARTA_OLLAMA_URL` - **Seed values, not runtime overrides.** Read only by `carta/install/bootstrap.py` (at `carta init`, to write the URL *into* the config) and `carta/install/preflight.py` (so a remote backend isn't reported as down). `load_config` never consults them, so setting one at runtime does **not** redirect `carta search`, the MCP tools, or the hook — those follow `qdrant_url` / `embed.ollama_url` in `.carta/config.yaml`. To point an existing project elsewhere, edit the config.
- `CARTA_QDRANT_AUTH` / `CARTA_OLLAMA_AUTH` - `"scheme://host:port KEY"` (optionally ` allow-http`): a credential bound to that origin; overrides the file `carta auth set` writes
- `PYTHONPATH` - Set during tests in `carta/tests/test_cli.py`
- `CARTA_TRUSTED_ORIGINS` - Servers (`scheme://host:port`, comma or space separated, no wildcard) a typed command may use without asking, for CI and scripts. Hooks, MCP tools and `--if-due` ignore it (`carta/trust.py`)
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
- Private/internal functions use leading underscore: `_check_qdrant_running()`, `_deep_merge()`, `_estimate_tokens()`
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
- No logging module in CLI code; the MCP server is the exception (`_logger` in `carta/mcp/server.py`), because its stdout is the protocol stream
- Messages are human-readable and immediate
## Comments
- Docstrings on public functions explain purpose, arguments, return value
- Inline comments explain non-obvious logic, citing the issue number that motivated it (e.g. `# (#180)`)
- Heuristic explanations: "Token estimate. Uses max of word-count and char-count..." in `parse.py`
- Complex sections marked with comment blocks: `# ---------------------------------------------------------------------------`
- Args/Returns documented in natural language
- Type hints in function signature preferred over docstring type annotations
## Function Design
- Prefer explicit parameters over **kwargs
- Use Path objects for file paths, not strings
- Config dict (cfg) passed as parameter rather than globals
- Optional parameters have defaults and type hints
- Functions return early to reduce nesting
- Multiple return types acceptable: `None` on failure, dict/list on success
- Tuples or dicts used to return multiple values
## Module Design
- No __all__ defined; all public functions are importable
- Modules are cohesive: `embed.py` handles embedding/upserting, `parse.py` handles PDF extraction, `scanner.py` handles doc structure checking
- Package `__init__.py` files are minimal (often empty except version in `carta/__init__.py`)
- No re-exports of submodule contents, except the compat shim `carta/embed/pipeline.py` (re-exports for old imports; patch names where they are looked up, never there)

## Development Workflow (Superpowers)

This project uses the **Superpowers** skill flow. Invoke skills before acting (see `using-superpowers`), and follow this progression for any non-trivial change:

- **`brainstorming`** — turn an idea/issue into an approved design before touching code. Mandatory before creative work.
- **`writing-plans`** — convert the approved spec into a phased implementation plan. Specs live in `docs/superpowers/specs/`, plans in `docs/superpowers/plans/`; once shipped or abandoned they move to `docs/archive/superpowers/{specs,plans}/` (excluded from this repo's own index).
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

Every subcommand of `carta/cli.py::build_parser()` has a row here; `carta/tests/test_docs_surface.py`
fails when one is missing. Run `carta <command> --help` for the full flag list.

| Command | Purpose |
|---------|---------|
| `init` | Bootstrap Carta in a repo (config, collections, skills, hook scripts copied to `.carta/hooks/`; it never writes `.claude/settings.json` — the plugin's `hooks/hooks.json` registers the hooks). `--skip-skills`. Skills always come from the package (`carta/skills/`), never the repo's own `skills/` (`CARTA_DEV_REPO_SKILLS=1` in Carta's checkout only). Skips copying when the `carta-cc` plugin is active for that repo (it provides them; `carta/install/plugin.py`); a plugin turned off only by the repo's own settings gets a project-local copy, never `~/.claude/skills` |
| `scan` | Structural doc scan → `.carta/scan-results.json` (no LLM) |
| `embed` | Extract/chunk/embed pending docs → Qdrant, and re-embed docs whose content changed since they were embedded (hash vs sidecar; `carta/embed/staleness.py`). `carta embed <file>...` embeds (or re-embeds) just those files. `--visual` drains image-heavy pages (two-pass; with `colpali_enabled: false` or no `visual` extra it does OCR and descriptions only, and a later run with ColPali on adds the page vectors (`visual_text_only`, #226); it works in batches of `embed.visual_batch_calls` calls so each model loads once per batch (the router keeps a batch's answers and each page is replayed from them), and `--ocr-only` leaves pages that need the figure model pending (#238); `--retry-failed` re-queues pages whose OCR/description calls failed or never finished; `--redo-repeated` re-queues pages whose stored OCR text is a runaway repetition or Carta's own OCR instructions (`carta/vision/prompt_echo.py`, #240), keeping the old text until the new text is stored, #229); `--repair` re-embeds damaged points; `--purge-orphans` (`--yes`) lists, then deletes, text points of deleted docs (no source, no sidecar, no other checkout has them, and in a git repo HEAD's history deleted them; `carta/embed/orphans.py` decides, for `--repair`'s `_visual` purge too), `--include-unverified` adds files git has no record of; `--timeout`, `--no-tune`. `--if-due` is the scheduler form (`carta/embed/schedule.py`, recipes in `docs/scheduled-embed.md`): silent exit 0 when the last run is newer than `embed.if_due_interval_hours` (20), nothing changed, or an embed is running. `.xlsx`/`.csv` sources embed text-bearing cells only (frame names + notes; numerics stay out), mirrored to `.carta/companions/` |
| `flag` | Mark a document for the demand-driven deep visual scan: `flag <path> --reason R`, `flag <path> --clear`, bare `flag` lists flags (`carta/embed/flags.py`) |
| `search` | Hybrid (BM25 + dense, RRF) semantic search, one result per file; each result also carries up to `search.passages_per_result - 1` (default 2) runner-up chunks of that file as `passages` (#153; the hook turns them off). `--hops N` adds docs linked by `related:` within N hops. `--hypothetical TEXT` blends a caller-written hypothetical answer into the dense lane (HyDE; `carta/search/hyde.py`); `--hyde-sparse` / `search.hyde.sparse: true` (off by default, #162; the config key also covers MCP `carta_search`) adds it to the BM25 query too, the query counted `search.hyde.sparse_query_repeat` (1) times. If the BM25 query cannot be encoded (fastembed missing or its model unloadable), a hybrid collection is searched dense-only with a stderr notice, never silently empty (#180). `--trace <substring>` reports per-stage ranks and scores (bm25 rank / dense rank + raw cosine / intra-RRF / fused / final) for matching paths, and for a document that is *not* in the results names the narrowing that dropped it — fusion, dedup, rerank, the visual cap, or falling below `top_n` — distinguishing a ranking loss from one never retrieved at all |
| `focus` | Deep retrieval scoped to **one file**: page-anchored passages, an outline (omit query), and table/figure pages as images. `--source PATH` (required), `--limit` (default 15). Two-step partner to `search` (locate → go deep) |
| `audit` | Embed-pipeline **data integrity** check (including pages whose stored OCR text repeats itself) → JSON (`--output`, default `audit-report.json`) |
| `doctor` | Diagnose environment (Qdrant/Ollama/models); `--fix` auto-installs (`--yes`, `--verbose`, `--json`, `--no-probe`). Also counts nested/junk sidecars (`sidecar_hygiene` in `--json`); `--fix` moves them to `.carta/quarantine/<ts>/` (never deletes); warns when that folder is not git-ignored |
| `eval` | Score retrieval quality against an eval set (`carta eval <set.yaml>`: recall@k, MRR); `slice:` on a query adds per-slice metrics, `--compare BASELINE.json` adds paired-bootstrap CIs vs a saved `--json` run, `--sessions` (or `target: sessions`) scores against past sessions, `abstain: true` marks a query with no answer (right when it comes back empty; scored apart from recall/MRR) and a set-level `asked_on: YYYY-MM-DD` fixes what "last week" means. `carta eval recall <queries.yaml>` scores named sources per query (hit@1/hit@5/MRR@k, rank of each expected source); `--min-hit5 F` exits 3 below the floor, `--hook` searches with the recall hook's config |
| `remember` | Capture a curated note (quirk / bug-note / helpful-note); `--about <file>` associates it with a source file |
| `status` | System-wide status across registered projects (`~/.carta/registry.json`). Git worktrees of a project collapse into a `+N worktrees` count on its main row; `--worktrees` lists them. `--check` adds live Qdrant/Ollama counts, `--scan [ROOT]` finds unregistered configs, `--json`. Flags a project whose last embed is older than `embed.index_stale_days` (14; the brief does too) |
| `statusline` | Status-line widget output (embed progress); `--install` / `--uninstall` wire it into the Claude Code status-line script |
| `hook` | `hook explain "<prompt>"` shows the recall hook's decision for a prompt (scores, thresholds, zone; `--probe` times a judge call, `--json`). `hook install` / `hook check` manage and run the stale-reference git hook (pre-push default; `--stage`, `--diff [range]`, `--fail-on-stale`) |
| `claude-md` | Reconcile CLAUDE.md against the docs graph: `claude-md check` reports superseded sections (JSON), `claude-md record` stamps the sync sidecar. Pairs with the `/claude-md-sync` skill |
| `impact` | Reverse lookup over the graph arm: `impact <path>...` or `impact --diff [range]` → the docs that name those paths, ranked, with evidence lines (`--json`, `--top`, `--kinds`, `--include-docs`, `--min-score`, `--no-build`). No model, Qdrant or Ollama (`carta/graph/query.py`) |
| `graph` | The deterministic edge store at `.carta/graph/edges.db`: `graph build` (incremental by content hash; `--force`, `--no-cochange`, `--json`), `graph status` (never builds), `graph replay` (PR-replay eval over git history against popularity and basename baselines), `graph holdout` (temporal holdout for co-change edges: train before a cut, predict each later commit's files from one seed). Both evals read git objects only and need no config (`carta/graph/eval/`) |
| `export` / `import` | Share / restore embeddings + sidecars (`export -o PATH`, `--no-visual`; session collections only with `--include-sessions`; `import <bundle> [--project NAME] [--qdrant-url URL] [--force] [--replace-project NAME]`). Import treats the bundle as untrusted: the whole manifest is checked before any request, and the target is `--qdrant-url`, else the local config, else the bundle's URL, which must be loopback or confirmed at a prompt (refused when non-interactive); a new config takes only `_PORTABLE_CONFIG` settings (embedding model, chunking, hybrid) from the bundle and lists the rest; `--force` replaces only the local project's collections, another project's need a prompt or `--replace-project`, and so does any import under a name that belongs to another checkout on this machine, whatever `--qdrant-url` says (`trust.name_taken`) |
| `sessions` | Session memory (#137): `sessions approve [--revoke] [--yes]` gives this machine's consent for the hooks to index this project to its current endpoints; `sessions index [--backfill]` indexes Claude Code transcripts into `{project}_sessions` (`--session`, `--force`, `--dry-run`, `--json`); `sessions brief` prints the SessionStart primer (≤15 lines, payloads only, no model call, silent when Qdrant is down); `sessions hook stop\|session-start` is the hook entry point (stdin JSON, always exit 0); `sessions import-claude-mem` imports a claude-mem store read-only as unverified session records (`--db`, `--with-narratives`, `--include-other-checkouts`, `--purge`, `--dry-run`) |
| `recall` | Search past sessions: `recall "<words>" [--since 14d] [--worktree X\|.] [--branch B] [--limit N] [--json]` → session records with date, worktree, refs and the matching passages (`carta/sessions/recall.py`). A time phrase in the words ("in early March", "two weeks ago", "the week before Christmas"; `carta/sessions/dates.py`) ranks sessions active then first, never dropping the rest; `--since` is the hard bound and turns it off. `carta eval` scores a set with `target: sessions` (or `--sessions`) against it |
| `auth` | Keys for a remote Qdrant (`api-key`) or Ollama (bearer), machine-local in `<carta home>/credentials.json` (0600): `auth set {qdrant,ollama} --url ORIGIN [--allow-http]` (prompt or stdin), `auth list` (never the keys), `auth remove` (`carta/auth.py`) |
| `trust` | Which servers on other machines Carta may use, machine-local in `<carta home>/trust.json` (0600): `trust` reviews this project, `trust URL...` trusts servers (the port is required), `--list`, `--revoke [URL...]` (no URL: this project's approval), `--yes` (`carta/trust.py`) |
| `update` | Self-update the installed package (`--check` only reports, `--yes`) |

### MCP — `carta-mcp` (stdio, `carta/mcp/server.py`)

Claude-initiated tools. Every registered tool and parameter is listed here (checked by
`carta/tests/test_docs_surface.py`); errors come back as `{"error", "detail"}` dicts. A config whose servers this machine has not
approved gives `not_trusted` from every tool that needs one (`carta/trust.py`).

| Tool | Parameters | Purpose |
|------|------------|---------|
| `carta_search` | `query`, `top_k`=5, `scope` (`repo` \| `shared`; `global` returns an error), `hypothetical` | Runs the CLI's `run_search` (hybrid, one result per file, rerank when enabled — same ranking as `carta search`); visual hits keep a one-slot floor and their page image. `hypothetical` is HyDE: the calling agent writes it; Carta never generates one (a local 9b writer did not help — see the HyDE spec in `docs/archive/superpowers/specs/`) |
| `carta_focus` | `source`, `query`="", `top_k`=15 | `carta focus` for one file: passages, or an outline with no query |
| `carta_embed` | `scope` (`all` \| `file` \| `stale`), `path`, `force` | Embed pending + changed files, one file, or only changed ones; holds the embed lock; stdout never reaches the protocol stream |
| `carta_scan` | — | Files pending embed or drifted since last embed |
| `carta_remember` | `text`, `note_type`, `title`, `tags`, `about` | `carta remember`: write a note under `docs/quirks/` or `docs/notes/` and embed it |
| `carta_impact` | `paths`, `diff`, `top_k`=10, `kinds`, `include_docs` | The `carta impact --json` object; the graph package is imported inside the handler |
| `carta_recall` | `query`, `since`, `worktree`, `branch`, `limit`=5 | Past sessions; same results as `carta recall --json`, time phrases in `query` included |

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
the catch-up re-checks before every transcript. Session endpoints must be bare origins
(`scheme://host[:port]`; no path, query, fragment, userinfo, backslash or `%`; strict host;
urllib3 must parse it the same), stored canonically with the port each client uses (Qdrant 6333,
Ollama the scheme's), and the hook-started index run connects to the **stored** origins, only
comparing the config with them. An endpoint change voids it; the catch-up never indexes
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
3. else → the **gray-zone judge**; inject on yes, silent on no. When the judge gives no
   verdict (timeout, missing model, error), the top hit still injects if its cosine clears
   `high_threshold` (0.85); below that it stays silent (#141). `carta hook explain "<prompt>"`
   prints the whole chain for one prompt.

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

Before the gate, a rule-based pre-gate (#166, `proactive_recall.skip_non_questions`, default
**true**; `carta/hook/prefilter.py`) skips recall, before any embedding, for prompts that ask
nothing: Claude Code's own `<task-notification>` for a background command that completed or was
stopped, bare slash commands, and confirmations ("yes", "go ahead", "api error, please
continue"). Each rule must match the whole prompt. Slash commands with arguments, pasted
logs/diffs, and notifications of a failure, a monitor event or a subagent's report are searched
as usual. The trace record gains `"skip": <reason>` and `carta hook explain` shows it. Rule
errors fail open into normal recall.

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

A remote backend that fails the hook's connect probe is remembered for
`proactive_recall.down_cache_s` (60; max 300) in `<carta home>/backend-down.json`, keyed by origin
with the timeout that failed (a project allowing more time ignores it), so later prompts skip
recall without probing; any answer from it clears the entry (`carta/hook/down_cache.py`).

### Requests to Qdrant and Ollama

Send them only through `carta/backend.py` (`backend.ollama` / `backend.qdrant`) and
`carta/qdrant.py` (`make_client`, or `client_kwargs` where a caller must build its own client);
`carta/tests/test_backend_auth.py` fails on a direct call. They attach a saved key only when the
URL's strict canonical origin (`consent.canonical_origin`) equals the one it was saved for, never
over plain http to another host without the per-origin opt-in. No request follows a redirect.
Repo config never holds or redirects a key. Ollama endpoints per component: `query_ollama_url`,
`ingest_ollama_url`, `rerank_ollama_url`, `stale_judge_ollama_url` in `carta/config.py`.

**Repo config is not trust** (`carta/trust.py`). Both modules call `trust.check` first, which raises
`UntrustedServer` before any connection unless: every server the config names is on this machine
(exactly `localhost` or a loopback IP, no DNS) or in `trust.json`; and the project itself is
approved when its `project_name` belongs to another checkout (letter case and Unicode form are
ignored), when a saved key would be sent, or when
`cross_project_recall` is on. All servers must pass before any is used, so text read from the
user's Qdrant cannot reach a server they did not approve.
`load_config` returns server URLs as `Endpoint`, a `str` that carries its config, so the check
sees the config in use; do not rebuild such a URL with an f-string (it then gets no key), wrap one
a person typed in `trust.typed`, and add a new server setting to `config.SERVER_KEYS`.
`config.name_problem` is the one rule for project names (trust, import; `load_config` accepts
any, so commands that contact nothing keep working).
Whose name it is comes from `names` in `trust.json`, never from `registry.json` (a status list that
refused projects are in too). It is filled from the registry once, then written only by
`trust.claim` where a permitted project first uses a server (typed commands that need one, the
prompt hook, MCP tools, `--if-due`, init, import) or by an approval. A name whose owner's
folder is gone is asked about, never passed on. A damaged registry or `trust.json` refuses; a deleted one leaves unrecorded names asked about.
Automatic paths (hooks, MCP, `--if-due`, git hook) call `trust.problems(cfg)` first and stay
quiet; the SessionStart or prompt hook says so once per session (`trust.notice_once`). Only
`trust.gate`, called by `carta/cli.py::_trust_gate` for typed commands, asks or reads
`CARTA_TRUSTED_ORIGINS`. `carta sessions approve`, `carta auth set`, `carta import` and
`carta init` (`CARTA_*_URL`) also record trust; session indexing still needs its own approval.
Tests treat every made-up server as trusted unless marked `real_trust`.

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

Never use a sidecar's `current_path`, `slug`, `doc_type` or `status` directly: sidecars are often
committed, so read them through `carta/embed/induct.py::checked_sidecar` (`iter_canonical_sidecars`
and `discover_pending_files` already do) or check the path with
`carta/embed/containment.py::SourceGuard`. A source must resolve inside the repo or inside the folder
`docs_root` resolves to (a symlinked `docs/` works, unless it leads to the home directory or a folder
containing it or the repo); it and a link's target must be sources (not in `.git`/`.carta`, not
excluded, an embeddable type; only `carta embed <file>` on the command line may name an excluded one).
Folders are compared by device and inode, never by path text. Anything else is skipped with one warning. A file named after a sidecar
field or source path is written or deleted only after `inside_carta_dir`.

Before writing a file whose path comes from the config or lies under `.carta/`, call
`containment.py::require_writable` (or `write_problem`): it must resolve inside the repo or its docs
folder, and a `.carta/` file inside the project's `.carta` (which may itself be a symlink; nothing
below it may lead out). `write_yaml_atomic` does this for sidecars. Page images named by the index are
read only through `read_page_png`.

Walk sidecars only through `carta/embed/sidecar_walk.py::iter_sidecar_files` — never
`rglob` `.carta/sidecars/`. It skips **nested junk** (any `.carta` segment below
`sidecars/` except a root-level `.carta/companions/`, which holds the sidecars of Carta's own
companion notes (#220); e.g. a git worktree's tracked sidecar tree swept in by the old unfenced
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
`qdrant.py` the one Qdrant client factory · `backend.py` direct HTTP to Ollama/Qdrant · `auth.py` machine-local keys · `trust.py` which servers and projects this machine approved · `cli.py` `build_parser()` + the `COMMANDS`
dispatch table · `scanner/` structural scan · `audit/`
embed-integrity scan · `eval/` retrieval eval · `vision/` PDF routing/OCR/ColPali (`stream_guard.py` decides whether a call really finished, `repetition.py` is the one repetition check for fresh and stored text) ·
`mcp/` MCP server · `hook/` recall judge (`hooks/` = shell entry) · `memory/` note
capture · `install/` bootstrap/preflight/auto-fix · `update/` self-update · `ui/`
status rendering · `graph/` the deterministic arm: mention extractor, SQLite edge store,
`carta impact` ranking, the `missing_path_mention` scan finding, optional symbol edges from an
external index (`graph/symbols.py`: universal-ctags or a symbols file; off by default), and `graph/eval/` the
PR-replay eval (stdlib + PyYAML only; must never import the vector stack or `carta.scanner`).

### Which command? (full table in README)

`carta scan` / `/doc-audit` = doc structure · `carta audit` / `carta doctor` =
embed-data integrity & environment · `carta eval` = retrieval quality ·
`carta impact` = which docs describe the files I changed.

<!-- Carta is active. Collections: doc-audit-cc_doc, doc-audit-cc_session, doc-audit-cc_notes -->
