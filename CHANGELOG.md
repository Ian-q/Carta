# Changelog

All notable changes to **carta-cc** are documented here. The format is loosely based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.23.0] — 2026-12-30

**Image-heavy PDFs index several times faster, and Carta's own OCR instructions no longer end up in the text.** On a GPU that cannot hold the OCR and figure models together, the visual drain now loads each model once per batch, and the new default figure model answers about five times faster.

**Upgrading.** The default figure model is now `qwen3-vl:8b-instruct`: run `ollama pull qwen3-vl:8b-instruct` on the machine that does your OCR. If your `.carta/config.yaml` sets `embed.ollama_vision_model: qwen3-vl:8b`, change it to get the faster model. To clean pages stored by earlier versions, run `carta doctor`, then `carta embed --visual --redo-repeated` if it reports any.

### Added

- **`carta embed --visual --ocr-only`** does the pages that need no figure model and leaves drawings and pages with images pending (#238).
- **The visual drain says how much work is ahead**: the number of pages and model calls before it starts, and the time left, from its own measured speed, after each batch (#238).

### Changed

- **The default figure model is `qwen3-vl:8b-instruct`.** The plain `qwen3-vl:8b` tag always writes hidden reasoning first, which Carta threw away. On 9 drawings and 12 images from PDFs the instruct build took 8.9 s instead of 42.7 s a drawing and 1.6 s instead of 10.7 s an image. OCR plus the description found 98.0% of the drawings' labels, against 98.6% before (#240).
- **An image repeated across pages is described once** in each run, and the description is stored for every page that shows it. Images of 32 pixels or less on the short side, such as rule lines and number badges, are no longer described (#240).
- **The visual drain loads each model once per batch.** On a GPU that cannot hold the OCR and figure models together, it used to reload both for every tile of a drawing, and the embedding model for every page. It now runs one model at a time over a batch of pages, sized by `embed.visual_batch_calls` (default 120), and does OCR-only pages first. An interrupted run repeats at most one batch (#238).
- **A line drawing is described once, from the whole page**, instead of once per tile; OCR still reads it tile by tile. On 9 drawings with a text layer to check against, OCR plus the one description found every label on 7, and on the other 2 missed exactly the labels the per-tile method missed, at 39 and 65 s instead of 479 and 230 s for the descriptions. Files marked with `carta flag` are still described tile by tile (#238).

### Fixed

- **Carta's own OCR instructions are no longer stored as page text.** Given an image without readable text, `glm-ocr` can answer with the instructions it was sent. They are now removed from every answer, and empty parts of a drawing are not sent to the model. `carta doctor` and `carta audit` count affected pages with the pages that repeat themselves; `carta embed --visual --redo-repeated` redoes them (#240).

## [0.22.0] — 2026-12-27

**Carta now asks before it uses a server on another machine, and stays inside the repository it runs in.** A cloned repository can commit a `.carta/` folder, and earlier versions trusted it: it could choose where your prompts went, and make Carta read or change files elsewhere on your machine. Anyone who runs Carta in repositories written by other people should upgrade.

**Upgrading.** If a project uses a Qdrant or Ollama on another machine, recall and the MCP tools pause there until you answer one question. Run `carta status` in a terminal once. For CI and scripts, see "Trusted servers" in `docs/split-host.md`. If you use `glm-ocr` with Ollama 0.30 or newer, run `carta doctor`: older copies of the model cannot end a page.

### Security

- **Servers need your approval.** Carta asks once before using a Qdrant or Ollama on another machine. Hooks and MCP tools never contact a server you have not approved (#223).
- **Project names have an owner.** A name belongs to the first checkout allowed to use it. Another checkout with that name, or a project that uses a saved key or `cross_project_recall`, needs its own approval. A moved checkout is asked about once. `carta import` refuses to write under another checkout's name without a yes or `--replace-project` (#223).
- **Carta reads only this repository's own sources.** Sidecars and symlinks could make `carta embed` and `carta scan` read files elsewhere and send their text to the configured server. Every source must now resolve inside the repository or its `docs_root` folder, and must not be excluded, internal to git or Carta, or of an unsupported type. The related-docs graph and `carta focus` follow the same rule. A `docs/` folder that is a symlink still works, unless it leads to the home directory, a folder containing it, or one containing the repository (#230, #232).
- **Carta writes only inside the repository.** Sidecar fields, settings, symlinks and a `project_name` such as `../x` can no longer make it create, overwrite or delete files elsewhere. `embed.colpali_sidecar_path` outside the repository falls back to `.carta/visual_cache/` with a warning, and `carta remember` refuses such a notes folder (#223, #230, #232).
- **Page images named by the index are read only from Carta's own image folder**, and only if they are PNG files (#232).
- **`carta claude-md check` follows a `CLAUDE.md` symlink only to another document in the repository**, such as `AGENTS.md` (#232).
- **`carta export` leaves symlinks out of the bundle**, with a warning (#232).

### Added

- **`carta trust`** reviews, lists and revokes approvals. `CARTA_TRUSTED_ORIGINS` names trusted servers for CI (#223).
- **`carta auth`** stores keys for a remote Qdrant or Ollama, each tied to one exact server (#192).
- **Separate Ollama hosts** for the stale-scan judge (`hooks.stale_scan.ollama_url`) and the reranker (`search.rerank.llm_ollama_url`) (#192).
- **Scheduled indexing.** `carta embed --if-due` runs only when the last full run is old enough, with launchd, systemd and cron recipes in the docs. `carta status` and the session brief say when an index is old (#194).
- **Opt-in: a hypothetical answer can now feed the keyword lane too.** `search.hyde.sparse: true`, or `--hyde-sparse` on one `carta search`, also adds the caller's hypothetical to the BM25 query; the config key covers MCP `carta_search` as well. On the 84-query set, with reranking off, it raised MRR from 0.636 to 0.787 (paired 95% CI on the gain +0.095 to +0.210) and recall@5 from 0.798 to 0.905 over the semantic-only blend, with no recall@5 change on exact-lookup queries. With passages from a local 9b model the effect was within noise, and every cross-encoder reranker tried on top of it lowered MRR by 0.15 to 0.17. `search.hyde.sparse_query_repeat` (default 1, the best of the repeats >= 1 measured) weights the query's own terms. Off by default; searches without a hypothetical are unchanged. (#162)
- **`carta recall` and `carta_recall` understand time phrases.** "in early March", "two weeks ago" or "the week before Christmas" in the query ranks the sessions active then first. "since October" runs from then to now, and "past week" or "in the last month" ends today. It is a preference, never a filter, and an explicit `--since` turns it off. The parser is rule-based with no model call (`carta/sessions/dates.py`); each hit says which phrase it matched in `date_match`. On a private 50-query session set MRR rose from 0.635 to 0.705 (paired difference +0.070, 95% CI +0.018 to +0.133), all of it on the 14 temporal queries; none of those uses "since" or "past" wording (#137).
- **`carta eval` can score questions that have no answer.** `abstain: true` marks a query whose right result is an empty one. These are reported on their own `abstention` line, stay out of recall, MRR, tags and slices, and are paired separately by `--compare` (#137).
- **Session eval sets can fix the day their questions were asked.** A top-level `asked_on: YYYY-MM-DD` makes "last week" mean the same thing on every later run. The fictional `sessions-example.yaml` shows this and `abstain` (#137).
- **Stored pages with repeating OCR text can be found and redone.** `carta doctor` counts them, `carta audit` lists them, and `carta embed --visual --redo-repeated` redoes them, keeping the old text until the new text is stored (#229).
- **`carta doctor` warns about `glm-ocr` copies that cannot end a page** on Ollama 0.30 or newer. The suggested fix is `ollama pull glm-ocr:latest` (#229).
- **Limits on every OCR and description call:** `embed.vision_max_tokens` (8192) and `embed.vision_call_max_s` (600) (#229).

### Changed

- **The recall hook skips prompts that ask for nothing, before any embedding.** A rule-based pre-gate (`carta/hook/prefilter.py`) stays silent for Claude Code's own notice that a background command completed or was stopped, bare slash commands, and confirmations ("yes", "go ahead", "api error, please continue"). The whole prompt has to fit one of those shapes; slash commands with text arguments, pasted logs and diffs, and notices of a failure, a monitor event or a subagent's report are searched as before. On 402 traced prompts it skipped 10.4%, avoiding about 1.2 s of recall each, and dropped 39 injections, none of them useful on reading. On by default; `proactive_recall.skip_non_questions: false` searches every prompt. A rule error falls through to normal recall (#166).
- **`carta hook explain` and the hook trace show a skip and its reason.** `explain` prints the pre-gate's reason first, then what recall would have done; `--json` and trace records gain `skip` (`task_notification`, `slash_command` or `confirmation`) (#166).
- **The recall hook skips a server for 60 seconds after a failed connection** (`proactive_recall.down_cache_s`) (#223).
- **Redirects from Qdrant or Ollama are not followed.** Put the final address in the config (#223).
- **Project names Qdrant cannot use, such as `org/repo`, are refused by commands that need a server**, with the fix. Other commands still work (#223).
- **Files in `excluded_paths` are embedded only when a person names them** with `carta embed <file>`. MCP `carta_embed` and `carta remember` no longer embed them (#230).

### Fixed

- **An unfinished OCR or description call is no longer stored as a finished page.** The usable text is kept, a repeated end is trimmed, and the page is listed for `--retry-failed` (#229).
- **`carta embed --visual` honours `embed.colpali_enabled: false`** and runs without the `visual` extra, doing OCR and descriptions only. Turning ColPali on later adds just the missing page vectors (#226).
- **Parallel Carta runs could damage or lose entries in `registry.json`** (#223).
- **The hook's connection check used port 80 instead of 6333** for a Qdrant URL without a port (#223).

## [0.21.1] — 2026-12-27

**A security fix for `carta import`, and repairs for index states that nothing could clear.** Anyone who imports bundles made by someone else should upgrade.

### Security
- **`carta import` no longer trusts the bundle.** A crafted bundle could make import upload a file from your machine to a server the bundle chose (affects 0.7.0 to 0.21.0). Import now checks the whole manifest before any request or write, uploads only regular files from the bundle's `snapshots/`, and refuses links and paths that lead outside it. It restores into the new `--qdrant-url`, else the project's own config; a bundle's server on another machine needs your confirmation and is refused without a terminal. A new `config.yaml` takes only the settings that must match the imported vectors (embedding models, chunking, hybrid search) and lists what it left out. `--force` replaces another project's collections only after you confirm or pass `--replace-project NAME`. `carta embed` also refuses a `docs_root` outside the repository. (#224)

### Fixed
- **`carta audit` matches sidecars and points by source path (#219).** It keyed on a `sidecar_id` nothing writes, so it ignored every sidecar and reported healthy files. It now also covers notes, ignores files that were only touched, and reports a failed Qdrant scan as an error. Issues carry `file_path` instead of `sidecar_id`. The previous-generation stale flag, disabled by the same guard, works again.
- **Companion notes keep their sidecars (#220).** Sidecars under `.carta/sidecars/.carta/companions/` were treated as nested junk, ignored by every reader and quarantined by `carta doctor --fix`. They are now read, exported and imported; sidecar trees copied from worktrees are still junk.
- **Embed states that nothing could clear (#221).** `carta embed` picks up `pending_embed`, and `carta status` counts all unfinished files as pending. `carta embed --repair` clears mismatches for missing files and for visual points with no recorded pages. `carta doctor` and `carta audit` report deleted documents that are still searchable, and the new `carta embed --purge-orphans` (`--yes`) deletes them after asking. In a git repository a file counts as deleted only if the current branch's history deleted it. Files that another worktree, registered checkout or branch still has are kept, as is everything while a git worktree is not on disk or git cannot search the history; `--repair` now follows the same rule. `--include-unverified` also deletes files git has no record of.

## [0.21.0] — 2026-12-24

**A hardening release from a whole-repo audit: safer hooks and init, a sturdier embed pipeline, and tag-driven releases.** `carta embed` no longer reaches into git worktrees, honours `excluded_paths` when inducting, writes sidecars atomically and stops writing when it times out; `carta doctor` finds and quarantines junk and orphan sidecars; MCP search now ranks like `carta search`; and `carta init`, the prompt hook and session memory no longer trust content or endpoints from the repository being worked in.

**Upgrading.** Python 3.11 or newer is required, and fastembed is now a core dependency. Projects with `sessions.enabled: true` stop indexing sessions automatically until you run `carta sessions approve` once per project on each machine. A project that set a non-default `search.hybrid.bm25_model` was indexed with the default model and should be re-embedded. If `carta init` ever removed your Carta plugin, reinstall it with `/plugin install carta-cc@carta-cc`.

### Added

- **Eval slices and paired bootstrap CIs.** Eval queries in either format take an optional `slice:` (a name or a list), and metrics are also reported per slice (`by_slice`). `carta eval ... --compare BASELINE.json` pairs the run with a saved `--json` result query by query. For each metric it reports a bootstrap CI on both runs' means, the paired-bootstrap 95% CI on the per-query difference, and how many queries moved each way (`+8/-5`), overall and per slice. It uses the standard library only, with 10,000 resamples and seed 0 (#157).
- **SessionStart catches up sessions that never reached SessionEnd (#193).** A crashed or killed session used to stay unindexed until a manual `--backfill`. A detached, rate-limited run (`sessions.catchup_min_interval_s`, default 3600) now indexes this project's transcripts that changed since they were last indexed — at most 20 per run, looking back at most 14 days. The hook-lock race that could make a queued run fail instead of waiting is also fixed.

### Security

- **The prompt hook no longer runs Python from the project directory.** Its recall-enabled check ran plain `python3 -c` with the project as working directory, so a `yaml.py` in an untrusted cloned repository ran on every prompt, and the config path was pasted into the Python source, where a quote could break or inject code. The check now runs as `python3 -I` with the path passed as an argument. A python3 without PyYAML still leaves the decision to `carta-hook`, and the missing-`carta-hook` check now runs first. (#184)
- **`carta init` installs skills only from the Carta package (#176).** It no longer installs from a `skills/` folder in the repo being initialised, which let an untrusted repo plant SKILL.md files in the global `~/.claude/skills`. Carta's own developers can set `CARTA_DEV_REPO_SKILLS=1` inside the Carta checkout to install its `skills/`.
- **A repo cannot redirect skill copies into `~/.claude/skills` (#176).** When only the repo's own `.claude/settings*.json` turns the `carta-cc` plugin off, init copies skills into that repo's `.claude/skills` at most.
- **The "remove earlier copies" hint only names genuine Carta copies (#176).** It prints `rm -r` only for skills Carta ships whose installed SKILL.md matches the packaged one; a same-named skill with other content is listed for you to check, never offered for removal.
- **Automatic session indexing needs a per-machine approval.** A cloned repo could set `sessions.enabled: true` and point `qdrant_url` or Ollama at its own server, and the hooks would upload your transcripts there. Hook-driven indexing (Stop/SessionEnd, the SessionStart catch-up) now also needs `carta sessions approve`, stored in `~/.carta/sessions-approved.json`. Only bare `http(s)://host[:port]` addresses can be approved, any address change cancels the approval, hook runs connect to the stored approved address rather than the repo's string, and the catch-up never reaches transcripts from before the approval.

### Changed

- **Python 3.11 or newer is required.** Python 3.10 is end of life. `requires-python` is now `>=3.11`, CI tests 3.11, 3.12, 3.13 and 3.14, doctor's Python check requires 3.11, and the session hook always starts its child with `-P` (#188)
- **fastembed is now a core dependency.** A plain `pipx install carta-cc` used to leave out fastembed, so new collections were built dense-only for good, even though the README says search is hybrid by default. fastembed is about 40 MB of wheels, mostly onnxruntime, and has binary wheels for every supported OS and Python. The `[hybrid]` extra is kept as a no-op alias so existing install commands still work (#180)
- **Carta no longer creates a collection dense-only without being told to.** When fastembed cannot be imported, `ensure_collection` refuses with a message that gives the fix. The only exception is when `search.hybrid.enabled: false` is set. `carta embed` reports the refusal in its summary instead of raising a traceback, and `carta init` reports it for each collection. Existing collections are not touched (#180)
- **Hybrid search falls back to dense-only and says so, instead of returning 0 hits.** If the BM25 query cannot be encoded (fastembed missing, or its `Qdrant/bm25` model fails to load, for example on an offline first run), `carta search`, `focus` and `recall` search the dense lane alone and print one stderr notice per collection. Before, the error was caught per collection and the search silently returned nothing (#180)
- **MCP `carta_search` now runs the same hybrid `run_search` as `carta search`.** It used to have its own dense-only search, so agents got a different and usually worse ranking than the CLI and the eval measure: no BM25 lane, no one-result-per-file, no rerank. Now `top_k` sets the depth, `scope` and `hypothetical` are passed through, visual hits keep a one-slot floor and their page image, and errors still come back as error dicts. The result shape is unchanged, but `score` is now the fused rank score. `run_search` gains `scope=` and `visual_floor=` arguments and a typed `QueryEmbeddingError` (a `RuntimeError` subclass). A parity test checks that the MCP tool and `run_search` rank results the same way on a fake hybrid Qdrant. (#179)
- **`carta status` collapses git worktrees under their main project.** A project's linked worktrees share its collections, and their committed sidecars lag behind it. Instead of a `[worktree]` row each, they now show as a `+N worktrees` count on the main row (or on the current-project block), with a footer that points to `carta status --worktrees`, which lists them after their main project. This also covers worktrees that are in the registry or found by `--scan`. JSON rows carry `worktrees: N`. Worktree rows, and the `current` block when you run the command inside a worktree, carry `worktree_of`. Worktrees of a bare repository have no main checkout, so they are still listed as their own rows (#175).
- **`carta init` git-ignores `.carta/quarantine/`.** `carta doctor --fix` moves junk sidecars there. A project that commits `.carta/sidecars/` saw them all as untracked. `carta doctor` now warns when the folder exists but git does not ignore it, and reports it in `--json` as `sidecar_hygiene.quarantine_ignored` (#174).
- **`carta init` no longer copies skills when the carta-cc plugin is active for the repo.** The plugin already provides them as `carta-cc:<name>`, so the copies made every skill appear twice. The plugin counts when it is installed at user scope, or at project/local scope for that repo, and is not turned off in `enabledPlugins`. Init prints an `rm -r` line for each copy an earlier init left and deletes nothing itself. `carta doctor` reports the skills as provided by the plugin instead of missing (#176).
- **`CARTA_UPDATE_CHECK=0` turns off the passive PyPI update notice.** It works like `update_check: false` but needs no config, for CI and the test suite. `carta update` itself is unaffected (#186)
- **Releases are cut from a tag (#187).** Pushing `vX.Y.Z` runs `release.yml`: it checks that the version files and the CHANGELOG section match the tag, builds the sdist and wheel in an isolated job that installs only hash-pinned `build`/`setuptools` and records each file's sha256, runs the test suite and a wheel smoke test in separate jobs, publishes to PyPI by trusted publishing (OIDC, `release` environment, no token), and creates the GitHub Release from the CHANGELOG section (a prerelease for a/b/rc versions). Publish downloads artifacts by ID and checks their hashes; every action is pinned to a commit SHA and Dependabot keeps them current. A deleted tag can no longer trigger a publish, `workflow_dispatch` is a dry run that never publishes, and nothing in the workflow writes to `main`.
- **Dead code and never-read config keys removed.** Removed: `carta/vision/chunking.py` (only its own tests used it), about 15 functions that nothing called or only tests called, and the leftovers of the retired `.carta/carta/` runtime copy. The config keys `embed.classification.*`, `embed.chunking.preserve_tables` and the unused `cross_project_recall` keys (`scope`, `require_ollama_judge`, `default_search_scope`, `global_pool`) are gone from the defaults and the example config. Old configs that still contain them load as before, and `carta doctor` names any that remain in one line. (#190)
- **Config keys Carta already read now appear in the defaults and docs.** `embed.max_generations` (2), `embed.stale_alert_threshold` (0.30) and `anchor_docs` ([]) are now in DEFAULTS, the README and the example config, with the values Carta already used. (#190)
- **Search scope `global` removed.** Nothing ever wrote the `carta_global_*` collections it searched, so it always returned nothing. MCP `carta_search(scope="global")` now returns an `invalid_request` error that explains why and points to `repo` or `shared`. (#190)
- **The embed pipeline is split into modules named for what they do.** `carta/embed/pipeline.py` (3,545 lines) is now `orchestrator.py` (`run_embed`, `run_embed_file`), `file_embed.py` (the per-file embed, its 500-line function broken into named stages), `visual_drain.py` (`carta embed --visual`), `discovery.py`, `sidecar_updates.py`, `colpali_scope.py` and `perf.py`. Search and focus move to `carta/search/` (`search.py`, `hybrid.py`, `focus.py`). `carta.embed.pipeline` still re-exports the old public names, so existing imports keep working, but a `mock.patch` on it no longer reaches anything: patch the module that looks the name up. Behaviour is unchanged. (#191)
- **Qdrant clients come from one factory.** `carta/qdrant.py::make_client(url=..., timeout=...)` replaces 21 direct `QdrantClient(...)` constructions, with the same URL and timeout at every site. `sessions/brief.py` (no version probe) and `scanner/scanner.py` (qdrant-client is optional there) keep their own constructions, with a comment saying why, and a test fails if any other module builds a client directly. (#191)
- **`carta` CLI: the parser and the dispatch are separate.** `build_parser()` defines every subcommand, and `main()` dispatches through a module-level `COMMANDS` table. Every command's `--help` output and exit code is unchanged. (#191)
- **Docs match the code again, and a test keeps CLAUDE.md complete (#189).** CLAUDE.md's tables now cover every `carta` subcommand and all 7 MCP tools with their parameters, and `test_docs_surface.py` fails when one is missing. AGENTS.md points to CLAUDE.md. `config.yaml.example` matches the defaults, and the carta-init skill no longer claims init writes `.claude/settings.json`. Shipped and abandoned specs and plans moved to `docs/archive/superpowers/`, and HANDOFF and ROADMAP are current.

### Fixed

- **The plugin's prompt hook no longer puts a warning into every prompt when `carta-hook` is missing.** The plugin copy (`hooks/scripts/carta-prompt-hook.sh`) had drifted from the packaged one and echoed a JSON warning to stdout, which Claude Code adds to the model's context on each prompt, even in repos without Carta. It is now byte-identical to `carta/hooks/carta-prompt-hook.sh`: it checks for the binary only after the config and `proactive_recall` early-outs and writes one line to stderr. A test now fails if any script in both `carta/hooks/` and `hooks/scripts/` differs, and allowlists the plugin-only `carta-check-deps.sh` (#184).
- **The wheel now ships every data file the tool loads.** `carta/hook/eval/supersession_cases.yaml` (read by the supersession eval), the `carta eval` example sets in `carta/eval/datasets/`, `install/config.yaml.example` and `install/install.sh` were missing from the wheel, so they worked from a checkout but not from an install. A packaging test now fails when a tracked runtime file is left out, and a new CI job, `wheel-smoke`, builds the wheel, installs it in a clean venv and runs `carta --help`, `carta doctor --no-probe --json` and the MCP server import offline. `psutil`, which doctor's memory check already treated as optional, is declared in the `visual` extra (#185)
- **`carta doctor --json` prints only JSON on stdout.** When doctor had something it could auto-fix, such as Qdrant being down, the fixer's progress messages went to stdout ahead of the JSON document, so the output did not parse. In JSON mode they now go to stderr (#185)
- **`carta embed --visual` skips sidecars whose source file is gone.** It prints one line per file, lists the file in `files_missing`, and does not count its pages as failures. `carta doctor` reports these orphan sidecars. `carta doctor --fix` moves them to `.carta/quarantine/<ts>/` and deletes nothing; doctor explains how to restore one whose source is only absent on the current branch (#173)
- **`visual_done` is compared with the `_visual` collection page by page.** Integrity and doctor report a done page with no point (`missing_pages`), a point for a page that is neither done nor pending (`extra_pages`), and surplus points (`duplicate_points`). A pending page that still has its old point is no longer called drift, because the re-drain overwrites it in place (#93)
- **`embed.visual_timeout_s` now works: the visual drain cancels a page after 900 s with no progress.** Before this the setting was documented but never read, so a hung vision model stalled `--visual` with no end. Each finished model call or step counts as progress, so deep-tier pages with dozens of tiles are not cut off. A cancelled page stops at its next streamed line or step, writes nothing, and stays pending (`pages_timed_out`). If it has not stopped within `vision_call_timeout_s` + 60 s, the drain ends early (`stopped_early`) so two pages never run at once (#183)
- **`carta_embed(scope="file")` no longer writes to the MCP protocol stream.** Only the `stale` and `all` scopes sent stdout to stderr. The pipeline prints some warnings to stdout even when not verbose (for example "0 extractable characters"), so a single-file embed could corrupt the client's JSON-RPC stream. The redirect now covers every scope in one place, and a test per scope checks that stdout stays empty. (#177)
- **`carta scan` related-doc suggestions now work on hybrid collections.** The suggestion query left out `using="dense"`, which Qdrant requires on named-vector collections, so every query failed with a 400 and a blanket `except` returned no suggestions. The query now goes through a new shared helper, `carta.embed.embed.query_dense`, which passes `using=` only on hybrid collections (#178).
- **`carta scan` reports a related-suggestion failure instead of hiding it.** An unreachable Ollama or Qdrant, or a doc collection that does not exist yet, still means no suggestions, and the scan now stops asking after the first doc. Any other error prints a warning to stderr and sets `stats.related_suggest_check` to `failed` (otherwise `ok` or `unavailable`). The scan still does not crash (#178).
- **A timed-out embed stops writing (#181).** Each file's worker now checks a cancel flag between stages and before every write — Qdrant upserts, every delete retry, collection creation, sidecars, the enrichment stamp, the vision checkpoint and the ColPali page-image cache — so a worker abandoned on timeout stops instead of racing a later embed. Each worker writes only to its own result, so a late finisher can no longer report its result or error as the next file's. `run_embed` waits for timed-out workers for a bounded grace period (60 s by default, never less than 35 s; `embed.cancel_grace_s`); workers still running after that are listed in `still_running` instead of hanging the run.
- **Sidecar writes are atomic, and an unreadable sidecar is no longer wiped (#182).** Every sidecar write goes through a temp file and `os.replace`. A sidecar that exists but cannot be parsed is reported as an error and left untouched, instead of being rewritten from nothing.
- **The test suite no longer touches the network, a real Qdrant/Ollama, or your HOME.** A root `conftest.py` network guard refuses non-loopback hosts and loopback ports 6333/6334/11434 in the pytest process and in Python subprocesses (via `testsupport/netguard/sitecustomize.py`). An autouse fixture points `HOME`, the XDG dirs and `GIT_CONFIG_GLOBAL` at tmp, with a test identity and commit/tag signing off. The `suggest_related` and `cmd_doctor` tests that reached real Ollama or Qdrant now mock them, and the module-level `mcp` mock that made `test_mcp_recall_is_registered` order-dependent is gone (#186)
- **Tests are bounded and wall-clock-free.** `pytest-timeout` is in `.[dev]` with a 300 s default, the CI test job has `timeout-minutes: 30`, and every test `subprocess.run` has a `timeout=`. Duration asserts are replaced by gated judges and children, a fake probe clock, or `@pytest.mark.timeout` markers. CI now installs `.[dev]`, so the `.xlsx` tests run (#186)
- **`carta doctor` and `carta init` check that fastembed imports.** The new `fastembed` check fails when the package cannot be imported (an import test, not `find_spec`, so a broken onnxruntime is also caught). It tells you how to install it or how to turn hybrid off on purpose (#180)
- **The BM25 lane now indexes with the configured `bm25_model` (#159).** Indexing ignored `search.hybrid.bm25_model` and always encoded documents with `Qdrant/bm25`, while `carta search`, `carta focus` and `carta recall` encoded queries with the configured model. A project that set another model therefore indexed with one model and queried with another, and its BM25 lane matched noise. Both sides now read the setting in one place (`carta.embed.sparse.bm25_model_for`). Projects on the default model are unaffected and need no re-embed. **A project that already set a non-default `bm25_model` must re-embed** for its BM25 lane to work: name the files with `carta embed <file>...`, which always re-embeds named files. For session memory, move `<carta home>/sessions/<project>/index-state.json` aside and run `carta sessions index --backfill`. Do not drop the sessions collection, because sessions whose transcripts have been pruned exist only there.
- **Same-stem sources no longer share a sidecar.** Every new sidecar keeps the source extension (`docs/foo.md.embed-meta.yaml`, `docs/foo.pdf.embed-meta.yaml`), as spreadsheets already did. Before, `foo.md` and `foo.pdf` mapped to one `foo.embed-meta.yaml` and auto-induction skipped the second file (#89).
- **Existing sidecars keep working without a re-embed.** A legacy extension-stripped sidecar is still read when its recorded `current_path` names the file, or, if it records none, when that file is the only same-stem source. `carta embed` (at start) and `carta doctor --fix` rename these sidecars in place. The rename is idempotent, never deletes or overwrites, and leaves contents, `sidecar_id` and Qdrant point ids unchanged. Ambiguous sidecars, and ones whose new name is already taken, are left in place and listed by `carta doctor` (`sidecar_hygiene.legacy_names` in `--json`). `carta import` writes legacy-named bundled sidecars under the new name and never shadows a local one (#89).
- **Sidecar heal no longer guesses an owner.** A legacy sidecar with no `current_path` gets one only when exactly one same-stem source exists. Before, it was bound to the `.pdf` of a `foo.md` + `foo.pdf` pair (#89).

## [0.20.1] — 2026-12-23

**A fix release: `carta embed` no longer empties git worktrees, and `carta init` no longer deletes the installed plugin.** If a project commits its sidecars and keeps worktrees inside the repo, earlier releases moved each worktree's sidecars into the main `.carta/sidecars/` on every embed. After upgrading, run `carta doctor` to see the stray copies and `carta doctor --fix` to move them to `.carta/quarantine/`, then `git restore -- .carta/sidecars` in each worktree. If `carta init` removed your plugin, reinstall it with `/plugin install carta-cc@carta-cc`.

### Fixed

- **`carta init` no longer deletes the installed Carta plugin.** Init removed `~/.claude/plugins/cache/carta-cc/`, a cleanup meant for v0.1.x, which hand-wrote its skills there. That directory is now where Claude Code installs the `carta-cc` plugin, so installing the plugin and then running `/carta-init` deleted its hooks, skills and MCP config, and init aborted when it could not. Init now removes only the v0.1.x `~/.claude/plugins/carta/` and leaves the plugin cache to Claude Code. If init removed your plugin, reinstall it with `/plugin install carta-cc@carta-cc`.
- **`carta embed` no longer raids git worktrees' sidecars.** The legacy co-located sidecar migration, run at the start of every `carta embed`, walked the whole repo and moved every `*.embed-meta.yaml` outside the top-level `.carta/` into `.carta/sidecars/` (deleting it when the target existed). In a project that commits its sidecars and keeps worktrees under `.worktrees/` or `.claude/worktrees/`, each embed moved every worktree's tracked `.carta/sidecars/**` into the main tree as `.carta/sidecars/.worktrees/<wt>/.carta/sidecars/...` and deleted them from the worktree (they show as unstaged deletions there; `git restore -- .carta/sidecars` in the worktree brings them back). One project accumulated about 31k such copies. The migration now never enters `.carta`, `.claude`, `.worktrees`, `.git`, `node_modules`, any directory holding a `.git` file or dir, or anything `excluded_paths` excludes; it moves a sidecar only when its source sits beside it; and it never deletes.
- **Readers ignore nested junk sidecars.** Pending discovery, the `--visual` drain and its queue line, `carta status`, `carta audit`, the scanner, `carta export`/`import` and the CLAUDE.md-sync embed time now walk `.carta/sidecars/` through one iterator that skips any sidecar with a `.carta` segment below `sidecars/`. Before, status and the visual queue counted the copies (a 40-page queue read as 95,700 pages), and a visual drain would have re-processed stale copies, some under an older generation. `carta embed` prints a one-line warning while such copies exist.
- **`carta doctor` reports and quarantines junk sidecars.** A new "Sidecar hygiene" section (`sidecar_hygiene` in `--json`; runs without Qdrant) counts nested junk and junk-name sidecars with sample paths. It is dry by default; `carta doctor --fix` moves them to `.carta/quarantine/<timestamp>/`, keeping their paths under `.carta/`, and lists what it moved. Nothing is deleted.
- **Embed induction honours `excluded_paths`.** Auto-induction ignored the config's exclusions, so an excluded Office lock file (`~$book.xlsx`) was inducted and failed with "File is not a zip file". Induction now uses the scanner's exclusion rule, and junk names — `~$*`, `.~lock*`, `._*`, `.DS_Store`, `Thumbs.db` — plus `.worktrees/` are always excluded, even when a config's `excluded_paths` (which replaces the defaults) omits them. This applies to `carta scan` and the graph too.
- **One exclusion rule.** `scanner.is_excluded` now delegates to `graph.paths.is_excluded_rel` instead of keeping a second copy with its own always-excluded list.

### Changed

- **Docs and tests: private examples replaced with fictional ones.** Some design notes, plans and test fixtures still used names from the private corpora Carta is tested on; they now use invented names. No behaviour change.

## [0.20.0] — 2026-12-22

**`carta embed` keeps the index current, and search shows the passage that answers.** Plain `carta embed` now re-embeds files whose content changed since they were embedded; before, only the MCP tool did, and sidecars written by the batch path had no hash, so their changes were never seen. Search results now carry the runner-up chunks of each file as passages, which lifted hit@5 from 0.40 to 0.55 on a 20-query recall set with hit@1 unchanged. Session memory can import claude-mem history that predates the transcripts.

**On upgrade, the first `carta embed` does extra work once.** Sidecars with no `file_hash` either get the hash stamped (when the file's mtime still matches the one recorded at embed time) or are re-embedded once. On one real corpus of 672 sidecars that meant 133 hashes stamped, 120 one-time re-embeds and 7 genuinely changed files.

### Added

- **`carta sessions import-claude-mem` keeps history that predates the transcripts (#137).** Reads a claude-mem SQLite store read-only (`--db`, default `~/.claude-mem/claude-mem.db`) and writes one session record per claude-mem session of this project (its `<name>/<worktree>` projects and rows merged into it included) into `<project>_sessions`, in the transcript indexer's record shape: summaries, observation titles (narratives with `--with-narratives`), the user's prompts, files edited, issue and PR refs. The text is model-written and has no transcript behind it, so every chunk carries `source: claude-mem`, `verified: false` and a `source_citation` (the store row, Claude Code and claude-mem session ids, start and end time); the brief skips such records. `carta recall` / `carta_recall` hits gain `source`, `verified` and `source_citation` next to the existing `citation` dict; the text output prints an import's `source_citation` on an UNVERIFIED line and leaves out the `cite:` line and turn ranges, which an import does not have. As with transcript records, a bare `#123` counts as an issue ref only in the user's prompts, and an import run from a linked worktree places sessions relative to the main checkout. Imports use the session id `claude-mem:<id>`, so they never share points with a transcript record. A session already indexed from its transcript, or whose transcript is still on disk, is skipped. Point IDs are stable and chunk 0 holds a hash of the text, so a second run embeds nothing; `--dry-run` counts by month without writing, `--json` prints the summary, `--purge` deletes every import. Observations claude-mem types `sensitive` stay out unless `--include-sensitive`.

### Changed

- **Search results carry more than one passage per file (#153).** `search.dedupe_results` keeps one result per file, but the chunk that ranked best in a file is often a loose match while another chunk holds the answer. Each result now also carries up to `search.passages_per_result - 1` more chunks of its file, in rank order, as `passages` (`{excerpt, page, section_heading}`); `carta search` prints them indented under the result. Default **3** chunks per result; `1` restores the old output. The files and their order are unchanged, so doc-level recall cannot move. `carta eval recall` checks `contains` against the excerpt and the passages. The recall hook injects one excerpt per hit, so `hook_search_cfg` sets `passages_per_result: 1` (and `eval recall --hook` measures exactly that). On a private 20-query passage-level set: hit@5 **0.40 → 0.55**, hit@1 unchanged at 0.15, MRR 0.25 → 0.30; an 84-query doc-level set is identical (r@5 0.619, MRR 0.529).
- **With a reranker on, chunks are reranked before they are collapsed to one per file (#153).** New `search.rerank.before_dedupe`, default **true**: the reranker scores chunks and each file is shown with the chunk it scored best, instead of scoring only each file's fusion-best chunk. `candidate_pool` now counts chunks; when one long file floods it, the pool grows past `candidate_pool` until it holds `top_n` distinct files, so results still fill `top_n`. `false` restores the old order. `carta search --trace` follows the order that actually ran. With the cross-encoder on the same sets: passage set hit@1 0.30 → 0.45, hit@5 0.40 → 0.60; doc-level set r@5 0.571 → 0.655, MRR 0.435 → 0.492. Measured with the cross-encoder only; the `llm` backend now ranks chunks too and is unmeasured in this order. The reranker stays off by default.

### Fixed

- **`carta sessions import-claude-mem` no longer imports another checkout's history.** claude-mem sessions are selected by project *name*, and a session recorded in a different checkout with the same name (or pulled in by one stray observation) was filed under this repo, prompts included. A session whose recorded cwd is outside this repo and its worktrees is now skipped and counted as `skipped_other_checkout`; `--include-other-checkouts` opts back in, for a repo that has moved on disk. Sessions with no recorded cwd are still placed by name. If you imported before this fix, `--purge` then re-import removes any such records.
- **`carta embed` re-embeds files whose content changed (#152).** Plain `carta embed` used to embed only pending sidecars and merely count changed files. It now also re-embeds every file whose content hash differs from its sidecar, as a new generation with the previous one stale-flagged — the same lifecycle as `carta embed --files` and MCP `carta_embed(scope='stale')`, which now runs through `run_embed` too. The summary says how many were re-embedded.
- **Sidecars with no `file_hash` are no longer invisible (#152).** The batch embed path never stamped `file_hash`, so every file it embedded could never be seen as changed. It now stamps the hash it read before extraction. For existing hashless sidecars: if the file's mtime still equals the `file_mtime` recorded at embed time (or, with none, predates `indexed_at`), `carta embed` backfills the hash without re-embedding; otherwise the content is unknown and the file is re-embedded once. Only sidecars in an indexed status (`embedded`, `extraction_failed`, `no_text_content`, legacy `stale`/`done`) are considered.
- **`carta doctor` and `carta status` report changed files (#152).** Doctor's corpus-integrity section lists files changed since they were embedded and counts hashless sidecars (`changed_since_embed`, `unhashed_sidecars` in `--json`); `carta status` shows an "N changed" count. Status trusts an unchanged mtime rather than hashing, to stay cheap across projects.
- MCP `carta_embed` (`scope='all'` and `'stale'`) keeps the pipeline's progress lines off stdout, which is the MCP transport.

## [0.19.0] — 2026-12-06

**Carta remembers your sessions.** Every Claude Code transcript in a project is indexed into `<project>_sessions` as a deterministic record (prompts, files edited, issues, PRs, commits, outcome) with no model call. `carta recall` and the `carta_recall` MCP tool search those records, and a session-start brief lists recent work in the current worktree. Every derived statement in a record cites the transcript turns it came from, and a claimed outcome is kept only if its quote is found in those turns. Ollama can now be split between an ingest host and a query host, and a recall hook that had died silently now shows up in `carta doctor`.

**After upgrading, run `carta sessions index --backfill` once per project.** Records indexed before this release swapped repo and worktree names for sessions that ended in a linked worktree, and they carry no turn citations. `RECORD_VERSION` is now 2, so every transcript still on disk is rebuilt; transcripts already pruned keep their old records.

### Added

- **Session memory (#137, #142, #143, #151).** New `carta/sessions/` package and `carta sessions index [--backfill]`, which builds one record per transcript and skips subagent files, system/meta lines and (by default) Agent-SDK-driven sessions (`sessions.include_sdk_sessions: true` indexes them). `carta recall "<query>" [--since 14d] [--worktree X|.] [--branch B] [--limit N] [--json]` searches the sessions collection with the same hybrid lanes as `carta search` and groups hits by session; the MCP server gains `carta_recall`. `carta sessions brief` lists recent sessions, current worktree first. Stop and session-start hooks keep the index and the brief current.
- **Citations and quote-checked outcomes (#151).** Records carry turn numbers for prompts, edited files, commits and the final message, and every chunk carries `turn_start`/`turn_end`. Each recall hit returns a `citation` (`transcript_path`, `session_id`, turn range, `transcript_exists`, `resolves_to`); brief lines end with `[<session> t<turns>]`. An outcome is stored as verified only if its quote matches the cited turns (whitespace-normalized, no model); otherwise it is marked `unverified` and kept out of the brief.
- **Split-host Ollama (#116, #144).** Optional `embed.ingest_ollama_url` sends embeds, OCR and vision to one host while search, HyDE, reranking, the hook and the stale-scan judge use `embed.ollama_url`. Unset, behaviour is unchanged. Recall against a remote backend fails open.
- **`carta eval recall <queries.yaml>` (#150).** Scores each query against the sources that answer it and reports hit@1, hit@5, hit@k and MRR@k overall and per collection (docs or sessions), with the rank of every expected source. `--json` with no path prints only JSON; `--min-hit5` exits 3 below the floor; `--hook` searches with the recall hook's config. Format: README "Retrieval quality", `carta/eval/datasets/recall-example.yaml`.
- `carta eval <set> --json` with no path prints the metrics JSON to stdout (the text report moves to stderr).
- **`carta status` finds more projects (#117).** Each git worktree with its own config gets a `[worktree]` row; `--scan [ROOT]` finds configs the registry does not know (`[unregistered]`); each row shows the Qdrant URL from the project's current config.
- **`carta doctor` checks this project's hooks** (phase 5, #138). A wrapper that cannot run `carta-hook` is a failure and makes doctor exit 1.

### Changed

- **The recall hook injects a strong top hit when its judge is unavailable (#141).** On a judge timeout or error, a hit whose dense cosine is above `high_threshold` still injects; gray-zone hits stay silent and a real "no" is respected. The judge now reports why it returned no verdict (model missing, timeout, error) instead of reading as a "no".
- The hook's search-config override (no reranker, no ColPali) is now `carta.hook.hook.hook_search_cfg`, shared with `carta eval recall --hook`.
- **OCR and image-description requests set Ollama's context size (#148).** New `embed.vision_num_ctx`, default **16384**, sent as `options.num_ctx` on every OCR/vision call. This can raise VRAM use and cause a model reload on the Ollama host; `0` restores the old behaviour (no `num_ctx` sent). A description that still fails is recorded on the sidecar (`visual_failed`, per page, with the model and error), counted in the `--visual` summary and in `carta doctor`, and re-queued by the new `carta embed --visual --retry-failed`. Before this, a full-page image ran at the server's default context (often 4096 tokens) and failed with HTTP 400.

### Fixed

- **The recall hook no longer goes silent when the first `python3` on PATH lacks PyYAML (#138, #83).** The wrapper read the failed import as "proactive recall disabled" and exited 0 on every prompt. It now exits early only when python3 prints exactly `False`.
- **Hook scripts ship in the wheel (#146).** A PyPI/pipx install had no `carta/hooks/*.sh`, so `carta init` had nothing to copy and `carta doctor` gave advice that could not work.
- **Session records name the repo and worktree correctly (#151).** Indexing from inside a linked worktree swapped the two names in both the brief and the stored records. Headlines skip slash commands and continuation boilerplate; issue refs no longer pick up `[Image #N]` markers or stray `#N` in tool output.
- **Recall embeds its query through the query host (#145).**
- **A drained PDF no longer reads as a count mismatch, so `--repair` no longer loops on it (#147).** The `--visual` drain now records the OCR chunks it stores per page (`visual_text_chunks`), and the integrity scan checks the text pass and the drain separately. Sidecars written before this leave drain points out of the comparison, so the false mismatches disappear on upgrade; `carta embed --repair` fills the map from Qdrant without re-embedding.
- **Embed pipeline (#139).** A failed re-embed no longer flags the file's old points stale (#96); a pending, failed or partial file is re-embedded instead of reported "already embedded". A chunk over the token limit is halved by characters until it fits, so one bad chunk no longer leaves a doc permanently `partial` (#103). Uppercase `.PDF` passes the vision gates (#98). The supported-extension sets have one source (#97).
- **`carta export` bundles `.carta/companions/` (#99, #140)**, and import restores it without overwriting local copies. The plugin's `skills/` are resynced with `carta/skills/`, with a test that fails on drift (#136).

## [0.18.0] — 2026-10-17

**Carta gets a second arm, and its recall hook stops guessing.** Search answers "which passage is about this question?"; nothing answered "which docs describe the file I just changed?", which is the question a stale doc actually poses. A deterministic graph arm now does: mention, co-change and symbol edges in a local SQLite store, queried by `carta impact` with no model, Qdrant or Ollama involved.

The proactive-recall hook's judgement moves from constants picked by feel to measurement. Its gray-zone judge is a local cross-encoder (AUC 0.915, about 10 ms warm), its thresholds come from `carta/hook/eval/calibrate.py`, and the old Ollama judge, which turned out never to answer inside its budget because it was thinking, is fixed for anyone who keeps it. `carta_search` also takes a caller-written hypothetical answer (HyDE), which lifted MCP search MRR from 0.46 to 0.70 on the private eval set.

### Changed

- **The PyPI page has a description, a licence and project links.** The package declared none of them; the repository also gains the MIT `LICENSE` file that the README and plugin manifest already referred to.

- **The recall gate's thresholds are calibrated instead of guessed (#118).** `low_threshold` 0.60 → **0.65** and `agree_rank` 3 → **1**, derived with the new `calibrate gate` mode, which sweeps both through the hook's own gate over an 84-query eval corpus plus 15 off-corpus prompts — prompts nothing in the corpus answers, which is the case `low_threshold` exists for and the one an eval set cannot supply. Measured top-hit dense cosines: relevant 0.651–0.815, plausible-but-wrong 0.714–0.795, unrelated 0.616–0.784, **no-answer 0.600–0.659**. So 0.65 silences 9 of the 10 no-answer prompts carrying a cosine at a cost of **zero** relevant hits (0.68 costs 3, 0.70 costs 9), while the old 0.60 silenced none of them. `agree_rank: 1` — rank 0 in both lanes — cuts unvetted injections of unrelated top hits from 6 to **0** and plausible-but-wrong from 4 to 1, sending the rest to a judge that now costs ~10 ms rather than an LLM call that always timed out. **The headline negative result:** outside the no-answer band the dense cosine barely separates relevant from irrelevant top hits (71% of unrelated top hits score above the *weakest relevant* one, and plausible-but-wrong hits score *higher* than relevant ones on median), so `low_threshold` is a floor for "nothing answers this", not a relevance score. The judge does the discriminating.

- **The proactive-recall hook's gray-zone judge is now a local cross-encoder, and its threshold comes from data.** The judge's question — "does any of this answer the prompt" — is exactly what a cross-encoder scores, so it no longer goes through an LLM at all. The new default (`proactive_recall.judge_backend: auto`, `judge_model: Xenova/ms-marco-MiniLM-L-6-v2`) resolves to the cross-encoder when fastembed is installed and falls back to the Ollama judge when it is not — fastembed ships in the optional `carta-cc[hybrid]` extra, and hard-defaulting to a backend a plain install cannot run would leave the gray zone silent for good. It uses the fastembed dependency Carta already ships for reranking: no Ollama, no model to pull, no reasoning model that can decide to think, ~10 ms warm and ~0.5 s cold in the fresh process the hook actually is. Measured on 229 labelled passages built from an 84-query eval corpus, at 400-char excerpts: **AUC 0.915** against unrelated chunks versus **0.78** for the binary `qwen3.5:2b` judge, and at the shipped `judge_threshold: -10.4` it admits **4.8%** of unrelated chunks while passing **80%** of genuinely relevant ones (the previous 0.8b judge admitted 59%). Excerpts grew from 200 to 400 chars for this backend, worth +0.038 AUC for ~4 ms. `judge_backend: ollama` keeps the old yes/no LLM judge unchanged. The threshold is a **raw model-specific logit, not a probability**, and is re-derivable with the new `python -m carta.hook.eval.calibrate` (it also dumps the labelled corpus it needs) — re-run it if you change `judge_model`.
- **fastembed models now cache in `~/.carta/models/fastembed`.** fastembed defaults to `$TMPDIR/fastembed_cache`, which the OS reaps — so the reranker silently re-downloaded ~80 MB after a cleanup, and the hook judge would have done it *while blocking a prompt*. `carta doctor` now reports whether the judge model is cached and `--fix` fetches it up front; absent fastembed is a skip with the `judge_backend: ollama` alternative named, not a failure.
- Hook trace records gain `judge_backend` and `judge_score`. A bare verdict cannot be recalibrated, and the threshold is the thing calibration tunes (#118).

### Added

- **A second arm: a deterministic graph that answers "which docs describe this file?" (#129).** Search finds the passage that is about a question; nothing told an agent editing `src/parser/frame.py` which docs describe it. Carta now extracts every repo path a doc names (inline code, markdown links, fenced blocks, frontmatter; directories and simple globs included) as a typed edge with its line and the line's text as evidence, and stores them in one SQLite file at `.carta/graph/edges.db`. `carta impact <path>...` and `carta impact --diff [range]` return the docs that name the changed paths, ranked, each with the lines to re-read; `--json` and the new `carta_impact` MCP tool return the same object. Ranking weights rarer targets higher (`ln(1 + N/df)`: a path named by 2 docs is more telling than one named by 60), for any one changed path an exact mention scores above a directory mention (half weight per level), and a directory or glob mention is counted once per target, growing as `1 + ln(n)` with the changed files it covers. A change that **deletes or renames** the paths a doc names still finds that doc: for a range that deletes paths, or a queried path that is no longer on disk, the docs are read once more against the path set as it was before, so partial paths, bare filenames, globs and links still resolve. `carta graph build` is incremental by content hash (`--force` re-extracts) and `carta graph status` reports counts, digest and staleness without building or writing (a damaged store is reported as `unreadable` and left as found). `carta scan` gains a `missing_path_mention` finding for a doc that names a path which no longer exists; it fires only with positive evidence the path was real (git history deleted or renamed it, and the finding names the new path, or it is a markdown link into the repository), so planned files, URLs, placeholders, fenced blocks and paths git ignores (a build output that was tracked once) stay silent. **No model, no embeddings, no Qdrant, no Ollama on this path**: extraction is a pure function, the same tree always gives the same edges, the package imports only the stdlib and PyYAML, and a test asserts the vector stack is never loaded. Backticked identifiers and project-defined regex patterns (`graph.patterns`) are stored too, unresolved, as the input for symbol edges (#131); the store's schema already holds co-change (#130) and symbol edges without migration. Config lives in a new top-level `graph:` section, separate from `search.graph`. The acceptance measure is a PR replay over git history (`carta graph replay`) against popularity and basename-grep baselines. **Measured on this repository's own history, the arm does not yet pass that test.** The run is `carta graph replay --range origin/main --no-cache --no-config` at `792b6690` (built-in defaults: `**/*.md` are docs, default `excluded_paths`; the command otherwise reads `.carta/config.yaml` from the work tree, so every report now records where its settings came from and lists the exclusions). Over 403 mainline commits (54 eligible, 13.4%) `graph[mention]` scores MRR 0.191 against 0.731 for popularity, 0.226 for basename grep and 0.215 for basename grep with the same weighting. That first table mostly measures who predicts the hub docs: `CHANGELOG.md`, `README.md` and `CLAUDE.md` are gold in a quarter to a half of the eligible commits, so always answering with them scores well without reading anything. Without them 21 commits remain, which the report labels inconclusive (fewer than 30), and there the arm is level with basename grep (0.276 against 0.287 and 0.273) and behind popularity (0.564). So this repository's public history gives no conclusive hub-free comparison, and later arms (#130) have to be judged on the no-hub table of a larger history. Two causes, read off the commits: the docs edited with code here (README, changelog) describe behaviour and do not name files, and the docs that do name files are dated plans and specs that are never edited again and crowd the ranking. With the planning archive excluded (`--exclude docs/superpowers/`, 53 eligible), MRR is 0.453 and the arm beats weighted basename grep (paired difference +0.091, 95% interval +0.003 to +0.166) but still not popularity; that run was chosen after seeing the first, so it is a diagnosis, not a result. MRR here reads the whole ranking, so it does not move with the `--k` cutoffs. `carta impact` is useful today for "which docs name this file, and where"; it is not yet shown to predict which docs a change should touch. Spec: `docs/superpowers/specs/2026-10-09-graph-arm-edge-store-design.md`.
- **Co-change edges: `carta impact` also knows what git history says moves together (#130).** A doc that describes behaviour without naming a file was invisible to the mention edges. `carta graph build` now also walks the first-parent history and stores, for each pair of files, how often they changed in one commit, as `cochange` edges in the same store. A commit touching more than 30 paths is a bulk change and adds nothing; the score is confidence (the share of the changed file's commits that also changed the other), so two files that each change constantly but separately get no edge; a deleted file loses its history and a file moved without edits keeps it; the build is incremental from the last commit seen and re-mines after a rebase; an empty history gives no edges and no error, a shallow clone is mined as far as it goes and flagged `shallow: true`, and a history git cannot read is a failure that keeps the stored edges (`cochange_git_failed`), never an empty history. A commit over the limit is counted while git's output is read and its paths are never collected, a build with no new commit does not read the stored counts, and a file name that is not plain printable text is never counted, stored or printed. `carta impact` reads both kinds by default (`graph.impact.kinds`) and labels every reason `[named]` or `[history]`, with the count ("changed together in 9 of 14 commits"); in JSON a history match has `kind: "cochange"`. With `--diff`, a pair whose only shared commits are inside the range is left out. New: `graph.cochange.*`, `graph.impact.combine` (`norm`, `rrf`, `sum`, `max`), `carta graph build --no-cochange`, `--arm both=mention+cochange[@MODE]` in `carta graph replay`, and `carta graph holdout`, a temporal holdout that builds edges before a cut and predicts the files of later commits from one seed file, against popularity and same-directory baselines and against any external file-to-file graph given as `--graph NAME=PATH`. On this repository's history (54 eligible commits) co-change alone has replay MRR 0.615 against 0.191 for mentions; the union is 0.489 and does not beat co-change alone here. On a second, larger history (306 eligible) both co-change and the union beat every baseline with intervals clear of zero, and the union beats co-change alone on recall@5. Holdout here (63 commits, 397 queries): MRR 0.724 against 0.401 and 0.365. All of these are in-sample: the defaults were chosen on the same populations, and the union's recall edge is the best of several fusion settings tried there. `graph.impact.weights.cochange` goes from 0.5 to 1.0 and the kinds are fused after normalising each (adding raw scores was no better than mentions alone). Details in the [spec](docs/superpowers/specs/2026-10-09-graph-arm-edge-store-design.md#co-change-edges-130).
- **The history pass has bounds where the memory is spent (#130).** A record of git's streamed answer longer than 64 KiB (a tree entry with an enormous name) fails the pass while it is being read instead of being held whole; the pair table stops starting new pairs at 2,000,000; stored pair state that is not what Carta wrote is mined again instead of raising; `carta graph holdout --graph` counts every row of the file against its limit; and `carta graph replay` refuses a history that changes more than 5,000,000 paths in all.
- **Symbol edges: a doc that names `parse_frame()` is linked to the file that defines it (#131).** Carta does not parse code; it reads a symbol index another tool wrote, as rows of `(name, kind, file, line)`, and joins it to the backticked identifiers the graph arm already stores. Two providers behind one interface (`carta/graph/symbols.py`): `graph.symbols.provider: ctags` runs universal-ctags if it is installed, recognised by capability (`--list-features` lists `json`) and never by name, so the BSD `ctags` macOS ships is passed over; `provider: file` reads a symbols file in the repository as JSON lines, TSV or saved ctags JSON, so any code-graph tool's index can be exported and used. **Off by default** (`provider: none`): running a third-party binary over every source file is something a project turns on, and the same tree must give the same edges whether or not a tool happens to be installed. No provider, no binary or no file means no symbol edges and a status line saying why, never a failure; an index that fails to load (a file with lines and not one readable row included) keeps the stored edges and marks the store stale (`symbols_failed`), and `carta impact` says so when it reads them. With `provider: file` the edges also follow the tree: a code file that is added or deleted is picked up without the symbols file changing. Resolved identifiers become `symbol` edges (doc, defining file, the identifier as `key`, the doc line as evidence), written by their own extractor with their own version and digest, so the mention digest and fingerprint do not move. **Ambiguity:** a name defined in more than `graph.symbols.max_definitions` files (default 1) makes no edge unless the doc qualifies it (`Store.put`, `table.init`) or mentions one of its defining files or a directory above it. A qualifier that matches nothing in the repository makes no edge (`subprocess.check_output` is not the local `check_output`; taking a distinctive name on its own was hand-checked at 4 right of 11 and dropped, except behind `self`, `this` and `cls`), and a key in a data file or a heading is not a definition (ctags reports JSON keys; before they were excluded, 92 of 2,514 edges on this repository pointed at JSON files). On this repository 3,439 of 3,564 indexed names (96.5%) are defined in a single file, 1,284 of 2,418 (doc, identifier) pairs resolve, 35 are ambiguous and 1,099 are not in the index; limits of 2, 3 and 5 moved the replay MRR by less than 0.001. `carta impact` reads symbol edges once a provider is configured and labels them; `carta graph build` and `status` report the arm in one line. `carta scan` gains `dangling_symbol` and `ambiguous_symbol`, **both off by default**. A dangling identifier must be gone from the code as a word **and** git must show the code had it at a commit that changed that mention, so a library name or a shell command, which was never in the code, stays silent; without git there is no finding. Hand-checked on this repository: 10 findings from 103 candidates, 8 of them symbols defined here and later removed, 2 names the code once used but never defined, 6 of the 8 in dated plans. That sample is too small to switch the finding on. `carta graph replay` gains a symbol arm that sees only what each commit's parent had: `--symbols ctags` re-indexes each parent from git objects (cached per file content; this repository's 403 commits take about 8 s), `--symbols tracked:PATH` reads a tracked symbols file as of each parent, and `--symbols file:PATH`, which uses today's index for every commit, is refused without `--accept-symbol-leak` and prints a warning in the report. **Measured on this repository's history** (`--range 792b6690 --no-config`, 403 commits, 54 eligible, the two kinds scored in one pool, `--arm both=mention+symbol@max`): mention plus symbol scores MRR 0.201 against 0.191 for mention alone (paired +0.010, 95% interval -0.000 to +0.021; 25 commits better, 4 worse, 25 tied), recall@10 0.315 against 0.262, and symbol edges alone 0.147. Without the three hub docs (21 commits, inconclusive) they are level, 0.273 against 0.276. Symbol edges add reach at depth (142 of the 482 doc-to-file pairs they make are not already mentions) and do not change the verdict of #129: the arm still does not beat the baselines here. The paired interval sits on zero and is range-sensitive: the same clean run over a range ending four commits later (58 eligible) reads +0.018 (+0.001 to +0.041), so this history cannot say whether the gain is real. The leak is small here: with today's index instead of each parent's the combined arm scores 0.003 higher (paired over the 54 commits: 3 better, 0 worse, 51 tied), and the per-parent index is used because that number is not knowable in advance, not because it flipped a verdict. `--symbols tracked:PATH` refuses a path that gave no symbol rows at any parent instead of reporting zeros. Together with co-change edges (#130) one build writes all three kinds into the one store, each pass leaving the other two alone, and with a provider configured `carta impact` reads all three by default, fused by `graph.impact.combine`. Measured on the same 54 commits under that default (`norm`): mention plus symbol scores 0.185, not distinguishable from mention alone (-0.006, -0.020 to +0.006), and all three kinds (`--arm all=mention+cochange+symbol`) score 0.407 against 0.489 for mention plus co-change (paired -0.082, -0.135 to -0.031; 5 better, 20 worse, 29 tied; without hubs 0.355 against 0.381 on 21 commits, inconclusive). So on this history symbol edges do not improve the default pair; no weight was tuned in response. Tests use recorded ctags JSON and a stand-in binary; none needs universal-ctags. Spec: the *Symbol edges* section of `docs/superpowers/specs/2026-10-09-graph-arm-edge-store-design.md`.
- **The symbol pass does not trust its stored state, and a failed index load is not repeated (#131).** Stored symbol state that is not what Carta wrote is rewritten instead of raising; a load that failed (a ctags run that timed out, a file that is not an index) is not tried again on the next `carta impact` until its input changes or `carta graph build --force` is run; a ctags process that closes its output and lingers is stopped at the time limit; and the symbol detail line is printed with control characters written out.
- **The graph arm treats the repository as untrusted input (#129).** Before release, a security review of the new arm found that doc text, file names and `.carta/` entries could stall or misdirect it. Globs are now matched by a state machine instead of a backtracking regex (bounded time, and a malformed class such as `[z-a]` matches nothing instead of aborting the build); stage 1 is linear in line length; doc size, line length, candidates per doc and globs per doc are bounded before any work (`carta/graph/limits.py`). Docs, the edge store, the replay report, its cache and its config are never read or written through a symbolic link, and a FIFO named like a doc no longer hangs a build. Git output is parsed as a strict NUL-delimited grammar, so a file name containing control bytes can no longer forge or hide a change, and an unexpected token raises instead of being skipped. A doc that fails to read keeps its edges and marks the store stale (`docs_unreadable`) instead of being dropped from a store that then claimed to be fresh. `carta scan` records `missing_path_check: failed` when the graph check could not run. `carta graph replay` ignores a repository's `graph.patterns` unless `--trust-config` is given. Needs git 2.30+. Replay numbers on this repository are unchanged.
- **A shipped edge store is not believed, and `carta impact` says nothing about what lies beyond a link (#129).** `.carta/graph/edges.db` is checked when opened: the schema must be exactly Carta's and every row one Carta could have written, or a build replaces it and `graph status` reports `unreadable`; a store over 1 GiB is not opened. `carta impact` no longer answers differently depending on what a symbolic link in the repository points at, no longer passes on git's error text for a bad `--diff` range, and writes control characters in file names out as escapes (`\x1b`) in its text output, as does `carta graph replay`. `graph.replay.max_files` must now be between 1 and 5,000. Every other number under `graph:` has a range too (`impact.top` 1..1,000, `scan.history_limit` 0..100,000, `replay.hub_share` 0..1, weights 0..1,000); a value outside it is a config error.
- **`carta eval` can measure what a saturated eval set can't.** At recall@5 ≈ 0.98 the metric no longer moves for a regression or an improvement, so the harness now also reports **recall@1 and recall@3** and accepts two optional per-query fields. `reject:` names plausible-but-wrong docs — a sibling part's datasheet, a superseded plan — and a reject ranked above the first gold hit (or in the top-k when no gold is) counts as a **hard-negative violation**; a path that matches `expect` is never counted as a reject. `tags:` break recall and MRR down per label. `--json PATH` writes the full metrics, per-query ranks included. Existing eval sets load unchanged and the summary line is byte-identical (one recall@1/@3 line now follows it); `--json` is written only after the reranker fail-open check and records the rerank state; blank `reject` entries are dropped for the same reason blank `expect` entries are (CA-26).
- **Search with a hypothetical answer (HyDE).** `carta_search` (MCP) takes an optional `hypothetical`, and `carta search` a `--hypothetical TEXT` flag: a short passage phrased the way the docs would state the answer, which does not need to be correct. It is blended into the **dense** query vector only (`unit(unit(query) + unit(hypothetical))`, the hypothetical embedded with the `search_document:` prefix); BM25 and the ColPali lane keep the raw query, and without a hypothetical nothing changes. Measured on the new 84-query proj-a set with Claude-written hypotheticals: MCP MRR **0.463 → 0.698** (95% CI of the gain +0.16 to +0.32; 36 queries better, 3 worse), recall@5 0.54 → 0.77; CLI hybrid MRR 0.554 → 0.650. The `/doc-search` skill now writes one. Carta deliberately does **not** generate hypotheticals: a local `qwen3.5:9b` writer did not help (its CI crosses zero), and the caller that benefits is already a frontier model — no new latency, nothing new running locally. Also measured and rejected: searching against a deliberately *wrong* answer (subtracting it is neutral-to-harmful; its "opposite" vector finds nothing). Spec: `docs/superpowers/specs/2026-09-21-hyde-hypothetical-query-design.md`.

### Fixed

- **The proactive-recall judge could never answer inside its budget — it was thinking.** The default `proactive_recall.ollama_model`, `qwen3.5:0.8b`, is a reasoning model, and Ollama lets a reasoning model emit a hidden chain of thought before it answers unless the request says `"think": false`. `ollama_yesno` never did. Measured on an M3 Max: one hook judge call produced **~3,100 thinking tokens and took ~55 s**, against `judge_timeout_s: 3` — so every prompt that reached the judge zone timed out and failed open to **silence**, and the calls that did finish were no more accurate for it (it answered "no" to a plainly relevant pair). With thinking off the same call returns in **~80 ms p50** (0 of 234 labelled calls over 3 s). This is the bug class `llm_rerank.py` fixed in 0.9.0 with an explicit comment; the fix never reached the judge. The hook's long-prompt condenser (`_extract_query`, 4 s budget, same model) had the same defect and always fell back to `prompt[-500:]`; it is fixed too. The stale-scan supersession judge (`ollama_json`, `qwen3.5:9b`) **keeps** thinking on purpose: turning it off is ~15x faster but admitted a false positive on 2 of 3 runs of the #84 corpus, and it runs pre-push where the latency is affordable. **Worth knowing for #86:** with a format constraint, Ollama does not count thinking in `eval_count`, so it surfaces only as wall-clock time that looks like model-management overhead.

### Notes

- **The repository's git history was rewritten on 2026-10-17** to remove content from a private project that had been quoted in a test fixture. Every commit and tag SHA changed; clones and forks made before then should be re-cloned rather than pulled. Released packages are unaffected.

## [0.17.0] — 2026-08-30

**Retrieval is trustworthy again.** Five silent failures across every consumer of the search path, plus the instrumentation whose absence let them survive.

The through-line is one mistake in five places: **a number that looks like a similarity usually isn't.** Carta ranks with four incomparable scales — dense cosine (0–1), BM25, *two* RRF layers (intra-collection at `rrf_k`, then cross-collection fusion), and ColPali MaxSim, a sum over query tokens an order of magnitude larger. Every defect here is a comparison between two of them: a cosine threshold applied to RRF output in the recall hook and again in the stale scan; a merge sorting MaxSim against cosine in the MCP server.

They compounded. `carta_search` returned `[]` on every hybrid collection, which hid the fact that it also buried text under page images — so fixing the first exposed the second, and until both landed the repair was not observably delivered on any corpus with visual pages. The recall gate and the stale-scan gate were the same bug in two consumers; only one was found first. And `--trace`, the tool built to make exactly this class of failure visible, could not see the intermediate pools it claimed to report on, so it blamed ingestion for ranking losses.

Where a number's scale is now load-bearing, the code says which scale it is on and why — see the design rationale in `docs/ROADMAP.md`.

### Fixed

- **The stale-scan gate thresholded a score that was never a similarity — the same defect as the recall hook, in the other consumer.** `stale_scan` gated `hits[0]["score"] < 0.65`, but its search config leaves hybrid on, so `run_search` returns **RRF** output — `sum of 1/(k+rank)` with k=2. A candidate ranked **first in the dense lane** but absent from sparse fuses to exactly `1/2 = 0.5` and was dropped before the judge ever saw it. For this feature that is a **missed warning**, and a missed supersession is invisible: it looks exactly like no supersession. PR #123 fixed one `run_search` hook consumer; this is the other. The gate now reads the dense lane's **raw cosine** against a new `hooks.stale_scan.candidate_dense_threshold` (0.55), and a hit with no cosine — BM25-only on a hybrid collection — is **judged, never silenced**, since it cannot be measurably irrelevant and supersession often turns on an identifier only the sparse lane matches. `candidate_threshold` is now **accepted but ignored**, so existing configs do not silently keep a mis-scaled value. Deliberately *not* ported from the recall hook: its lane-agreement clause. Agreement is evidence of topicality, which is what proactive recall wants; supersession wants the **contradicting** document, which frequently agrees in one lane only.
- **The scan could not have worked at any threshold, because it only ever saw 5 candidates.** It called `run_search` with no depth override and so inherited `search.top_n` (5) — a superseding document fused at rank 6–29 was retrieved, embedded and ranked, then truncated away *before* the gate. The relevance floor could have been tuned perfectly and still recovered nothing. The scan now searches to `hooks.stale_scan.candidate_depth` (30); judge cost is unchanged at one call per chunk. Relatedly, the gate no longer reads `hits[0]` alone: `score` is intra-collection while ordering comes from `fused_score`, so the first hit is not necessarily the best candidate — it now takes the best *plausible* candidate in fused order.
- **A stale-scan cut short by its judge budget was indistinguishable from a clean one.** The `max_judge_calls` overflow notice sat *after* an early return taken when there were no findings — so a scan that burned all 30 judge calls, found nothing, and skipped the rest of the diff printed exactly what a clean scan prints: nothing. That inverts the whole point of the counter, and the feature's own design doc states the requirement ("No silent caps: `max_judge_calls` overflow is surfaced"). Worse, `scan_claude_md` never propagated `skipped_overflow` at all, so `carta claude-md check` could not report it in any circumstance — and since it joins every unpinned section into one document, a large CLAUDE.md exceeds the cap routinely, leaving `/claude-md-sync` to read a truncated scan as "in sync". Coverage caveats now print regardless of findings, are carried through the JSON, and the skill is told to treat them like `judge_errors`: a `0 findings` result alongside one is not a clean bill of health. (The gate fix above is what makes this branch common — it widens what reaches the judge.)
- **Note on #84.** Its precision validation was measured with this loss in place, and `eval_supersession.py` calls the judge directly with hand-written excerpts — it never exercises `run_search` or the gate. So that result speaks to curated candidates, not to the weaker single-lane candidates the corrected gate admits. The floors on both surfaces remain **uncalibrated**; `max_judge_calls` is the real cost bound.
- **`carta search --trace` blamed ingestion for ranking losses.** The trace advertised that it distinguishes the stages a result can be lost at, but `format_trace` was handed only the **final** list — every intermediate pool inside `run_search` is a local that dies with the call. So a document that was retrieved, embedded, fused and merely out-ranked was byte-for-byte indistinguishable from one that is not in the corpus, and the tool printed `never entered retrieval: check ingestion, not ranking.` — sending the operator to the embed pipeline for a **ranking** problem. A confidently wrong diagnosis is worse than none, and this is the exact failure class the trace was built to remove. `run_search` now takes a keyword-only `trace_stages` out-param recording a snapshot at each narrowing it actually performs; the trace names the stage that dropped the document and shows the ranks proving it was there. Two corrections to the original report while fixing it: **dedup is not a loss stage** for tracing (it keys on `source`, the same field the needle matches, so a collapsed duplicate always leaves a twin that still prints — it changes rank, never removes a traceable document), and the **dominant** loss is plain `top_n` truncation, which the report omitted entirely — with shipped defaults most of a 30-deep pool exits there. Rerank truncation is a sixth stage named in neither the docstring nor the design spec. Stages that did not run are omitted rather than recorded empty, so a loss is never attributed to a narrowing that never executed. **Without stage data the trace no longer asserts a cause it cannot establish.** Two narrowings needed care because a snapshot of their *output* cannot say why a document is missing from it: `_apply_visual_cap` enforces the visual quota **and** hard-truncates to `top_n`, so treating it as a stage made every plain rank loss print as "dropped by the visual cap" — the wrong knob; it now reports exactly the hits the quota rejected, and that membership overrides the stage verdict. Likewise a document beyond `rerank.candidate_pool` is never scored by the cross-encoder at all, so it is now reported as cut by the `candidate_pool` slice rather than blamed on reranker quality.
- **The `--trace` collections line named collections that were never searched.** It was recomputed from config after the fact, so a collection that 404'd, or a visual collection skipped as not-ready, was still reported as queried. It now reports the collections that actually returned a lane.
- **`carta hook check` could not see its own blind spot.** `stale_scan` calls `run_search` with no depth override, so it only ever sees `top_n` (default 5) fused results — a superseding document ranked below that never reaches the judge **at any threshold**, and a missed warning is invisible by construction. The scan now counts candidates that were retrieved and fused but cut before the gate, and reports the count. This is measurement only: #121 owns lifting the ceiling.
- **`carta_search` (MCP) buried every text hit under page images.** The tool merged all collections with one score-descending sort, but its two producers stamp `score` from incomparable metrics: text hits carry dense **cosine** (~0.4–0.8) and visual hits carry ColPali **MaxSim**, a sum over query tokens (~10–40). One comparator over both means every visual page outranks every text chunk, so on any project with a populated `_visual` collection `carta_search` returned nothing but page images regardless of the query. This is the same defect `run_search` fixed for the CLI in 0.12.0 (#36) — the MCP server has an independent merge path and never received it. It stayed invisible until now because the collections it would have buried were themselves returning `[]` (the `using=` bug above): **fixing that search bug is what exposed this ranking one**, and until now the MCP repair was not observably delivered on any corpus with visual pages. MCP now fuses through the same `_rrf_merge_collections` the CLI uses — rank, never magnitude — with text lanes passed first so ties break toward text. Two consequences worth stating plainly: **cross-collection ordering on the MCP path is now rank-based for text-vs-text too** (a rank-0 hit in `_notes` no longer beats a rank-0 hit in `_doc` on cosine alone), matching the CLI's eval-validated behaviour on a surface no eval currently covers; and the visual **cap** now applies to MCP, borrowed from `search.fusion.visual_max_ratio`. That 0.2 was swept against `run_search`'s 30-deep, deduped, hybrid pool — the MCP path is dense-only and undeduped, so on this surface it is a **borrowed** number, not a calibrated one. `carta_search` does **not** adopt `_dedupe_by_source`; that is a separate, separately-evaluated behaviour change.
- **A shallow `carta_search` could return no page image at all.** The visual cap is `round(visual_max_ratio * limit)`, a fraction of the *requested* depth — and on the MCP path that depth is chosen by the calling agent, not by config. At 0.2 the cap rounds to **0** for `top_k` 1–2, suppressing the visual lane outright on exactly the narrow questions where one page image is the whole answer. The cap now keeps a floor of one slot when the visual lane has hits (`visual_floor`, new and defaulted to 0, so the CLI's swept behaviour is untouched).
- **`carta_search` (MCP) returned nothing on every hybrid collection.** Named-vector collections — the schema every current `carta init` creates — require `using=` on `query_points`; without it Qdrant answers **400**. The 400 was caught as a bare `RuntimeError` and skipped as "this collection is missing", so the tool reported *no results* rather than an error, for every query, in every project embedded since hybrid landed. Two failure modes were being conflated under one exception type; they are now distinct (`CollectionMissing` → skip, the next collection may still answer; `QdrantQueryError` → surface, since a query failure is identical for every collection). Relatedly, a genuine 404 is now classified on the HTTP **status code** rather than by matching `"not found"` in the message — an unrelated 500 or a proxy error page whose body happens to contain that phrase was being silently swallowed as a missing collection.
- **The proactive-recall hook thresholded a score that was never a similarity.** With hybrid on, `run_search` returns **RRF** scores whose scale depends on `rrf_k` and lane count — at k=2 the ceiling is `1/2 + 1/2 = 1.0` — but the hook compared them against `high_threshold` 0.85 / `low_threshold` 0.60, calibrated for **cosine**. Most real hits scored below 0.60 and were dropped in silence, and the fast path fired only at exactly 1.0 (a hit ranked first in *both* lanes). The gate now reads two different signals for two different questions: **lane rank for agreement, the dense lane's raw cosine for relevance.** Measurably-low dense cosine (`< low_threshold`) → silent; else top-`agree_rank` in both lanes → inject; else the small Ollama judge. The asymmetry is deliberate — a top hit with no dense score (BM25-only) is never silenced, only judged, because dropping it is the exact bug being fixed. Non-hybrid collections still return a plain cosine and keep the legacy thresholds unchanged.
- **Hook traces are written outside the repo.** An earlier build on this branch wrote them to `<repo>/.carta/traces/`, and the record's `query` is the prompt **verbatim** for prompts ≤500 chars. `.carta/` is a tracked directory in carta projects, `_update_gitignore` runs only at `carta init` (never on update), and the hook shim execs the *globally installed* `carta-hook` — so a `pipx upgrade` would have started dropping prompt text into a directory existing projects' `.gitignore` had never heard of. They now live at **`~/.carta/traces/<project>/hook-YYYY-MM.jsonl`**, machine-level state alongside `~/.carta/registry.json`, where no repo can commit them.

### Added

- **`carta search --trace <substring>`** — per-stage ranks for every result whose path matches: BM25 rank, dense rank, the dense lane's raw cosine, intra-collection RRF score, cross-collection `fused_rank`/`fused_score`, and the final output position. The three score-shaped numbers are labelled as three different things, because they are. A retrieval miss can happen at five stages (never retrieved, one lane only, demoted by fusion, collapsed by dedup, dropped by the visual cap) and they are indistinguishable from the outside; this says which one. A document that was never retrieved at all reports so explicitly — that is an ingestion problem, not a ranking one.
- **Hook calibration traces** — one JSONL record per invocation (query, collections, hit count, the top hit's lane ranks, `dense_score`, `score` and `fused_score`, zone, judge verdict, latency) at `~/.carta/traces/<project>/`. This is the data the gate's thresholds should be tuned against rather than by feel (#118), so the record includes `dense_score` — the number `low_threshold` actually gates on. Without it a record could not explain its own `zone`. Rotates monthly by the record's own timestamp. Fail-open: any error in emission is swallowed, and the hook still exits 0.
- **`proactive_recall.trace`** (default `true`) — switch trace emission off. A config predating the key still traces.
- **`search.hybrid.rrf_k`** (default `2`) — the RRF damping constant is no longer hardcoded. `2` is what Qdrant's server-side fusion used, so the default is behaviour-identical; the literature more often uses 60. **Changing it shifts ordering — do it against an eval, not by feel.**
- **Per-lane ranks and scores on every hybrid hit** (`lane_ranks`, `dense_score`, plus `fused_score`/`fused_rank` from cross-collection fusion). These make `--trace`, the trace record and the new gate possible. Both visual branches and the MCP text path build their hit dicts inline and carry none of these fields, so every consumer reads them with `.get()`.

### Notes

- **Retrieval ordering is unchanged.** Dense+sparse fusion moved client-side (Qdrant's server-side `FusionQuery` cannot report per-lane ranks) but reproduces the server's RRF at k=2 exactly; verified against the previous implementation over 20,000 randomised lane configurations — zero differences in order or score. The recorded fields are additive.
- The old gate's "silent" zone was **structurally unreachable**: `hits[0]` is the fusion argmax, and a hit deep in both lanes (`1/5 + 1/5 = 0.4`) can never outscore a dense rank-0-only hit (`1/2`). Over 20,000 randomised fusions the deepest "best lane rank" ever seen at `hits[0]` was 2. All three zones are now reachable, and there are tests driving real fusion output through the real gate that prove it.

## [0.16.1] — 2026-07-30

### Fixed
- **`carta-hook` no longer imports torch on every prompt.** The hook loads `run_search` from `carta.embed.pipeline` on *every* prompt and blocks submission. A module-level `from carta.embed.colpali import is_colpali_available` pulled in torch + transformers transitively — **purely to read a boolean** — whether or not ColPali was enabled. The hook explicitly forces ColPali off and still paid it. Measured on a torch-capable interpreter: `import carta.embed.pipeline` **4.29 s → 1.22 s**, modules loaded 3207 → 1111. **~3.1 s saved per prompt, in every project.** Same class as the 0.7.1 fix one layer lower: 0.7.1 stopped ColPali *loading a model* per prompt; it never stopped the module being *imported*. Every other colpali import in `pipeline.py` was already function-local — line 41 was the lone holdout.
- **Four drainer tests were asserting nothing.** They patched `pipeline.is_colpali_available` with `raising=False`; once that import became function-local the attribute vanished from `pipeline`, and `raising=False` silently made the patch a no-op, so the tests exercised the real function and `run_visual_embed` bailed early. Repointed to `carta.embed.colpali` (the module that defines the name) with `raising=False` dropped, so a stale target fails loudly.
- **`CLAUDE.md` misdocumented `CARTA_QDRANT_URL` / `CARTA_OLLAMA_URL`** as general overrides. They are **seed values**, read only by `bootstrap.py` at `carta init` and by `preflight.py`; `load_config` never consults them. Setting one at runtime does not redirect `carta search`, the MCP tools, or the hook — those follow `.carta/config.yaml`.

### Added
- **A guard for the silent-no-op monkeypatch class.** `test_no_monkeypatch_targets_a_missing_module_attribute` scans every test module for `raising=False` setattrs whose attribute is absent from the target. This defect had hit `test_visual_drainer.py` twice; it now reports the exact `file:line` instead of surfacing as an unrelated assertion failure three layers downstream.
- The lazy-import invariant is pinned by a **static (AST)** test rather than a `sys.modules` probe. A runtime check passes vacuously wherever torch is absent — including CI and any environment without the `[visual]` extra — i.e. it would have guarded nothing exactly where the regression is cheapest to reintroduce.

## [0.16.0] — 2026-07-30

Demand-driven deep scanning: a document can now be marked high-priority mid-session and get treatment a one-size pipeline cannot justify for every page.

**The incident that motivated it.** A vector-CAD supplier schematic sat in a corpus as `status: embedded` with **one chunk** — its title block — and `visual_pages: 0`. Its labels are outline text, so `page.get_text()` returned almost nothing and a text-layer search concluded, wrongly, that a component drawn plainly on the sheet did not exist. Three causes stacked: the file's last sidecar generations came from paths that never queued visual pages, the project's visual backlog was never drained, and even a completed OCR pass answers "what labels are on this sheet" rather than "what connects to what".

### Added

- **`carta flag <path> --reason "…"`** — marks a source high-priority for deep scanning. Writes `priority`, `deep_scan`, `deep_scan_reason`, `deep_scan_requested_at` to the sidecar; `carta flag` alone lists flagged docs, `--clear` removes the mark. Flagging a PDF **force-queues every page** (`visual_done` reset, `visual_pending` = all pages), because a deep scan is a redo and must not inherit a past misclassification. Paths are validated to resolve inside `docs_root` (`..` traversal included).
- **Flagged-first drain ordering** — `carta embed --visual` now processes flagged files first (oldest request first), then files under the new **`embed.visual_triage_paths`** prefixes, then everything else in discovery order. `deep_scan` flips to `done` when a flagged file drains cleanly.
- **Deep extraction tier** — flagged pages (and auto-detected vector drawings) render at **`embed.deep_scan.dpi`** (default 300) and are **tiled** (`tile_px` 1280, `tile_overlap` 0.15) with two prompts per tile: the existing transcription prompt plus a **structure prompt** that asks what the drawing shows, what connects to what, and what sits between which elements. Chunks carry `tile` and `extraction` (`transcription`|`structure`). A failed render or prompt on one tile warns and continues — it never aborts the page.
- **`PageClass.VECTOR_DRAWING`** — pages with no raster images, dense vector paths (`deep_scan.vector_min_paths`, default 50) and little extractable text (`vector_text_max_chars`, default 1000) now classify as vector drawings and route to the deep tier. This fires *before* the text-length test, so a title block can no longer push a CAD sheet into the text lane.
- **Enrichment documents** — a human- or model-authored structured extraction of a visual source (`schematic.pdf.extraction.md`). Location is per project via **`embed.enrichment.repo_visible`**: a committed sibling of the source, or `.carta/companions/` (default). Its chunks carry an `enriches` payload pointing at the source; the source's sidecar records `enrichment_path` and `enrichment_source_hash`, so **`carta status` and `carta doctor` report an enrichment as stale once the source changes** — and as **orphaned** when the source is gone or renamed.
- **`embed.vision_render_dpi`** (default 150) — the standard vision render DPI is no longer a hardcoded literal.

### Fixed

- **`colpali_scoped_paths` no longer gates OCR/vision coverage.** It silently gated both pass-1 queueing and the entire `--visual` drain, so an out-of-scope PDF got **zero** visual coverage rather than "no ColPali vectors" — a cost knob acting as a correctness switch. It now scopes only the ColPali embed step; OCR and the deep tier cover every file.
- **The fail-closed classification path says what it cost.** When page classification raises, the file still falls back to text-only extraction, but the warning now states that visual queueing was skipped and the file has no visual coverage until it is flagged or re-embedded.
- **A re-embed can no longer shrink a pending deep scan.** A text re-embed or `--repair` between flagging and draining replaced `visual_pending` with just the image-heavy pages, silently dropping exactly the pages a force-queue exists to keep. Pending pages are now unioned while `deep_scan` is `requested`.
- **Enrichment staleness cannot be stamped blind.** Recording an enrichment against a source with no computed hash (a flag-created stub, or no sidecar yet) stored an empty hash, which made the source permanently un-stale. The hash is computed from disk when missing; an unreadable source warns and stamps nothing. Relatedly, the stamp is now written only after the embed's final success accounting, so a failed upsert no longer marks an enrichment as ingested.
- **`tile_rects` cannot hang the drain.** An `embed.deep_scan.tile_overlap` of `15` (meaning 15%) or a non-positive `tile_px` produced a non-advancing step and an infinite loop — which, unlike an exception, no per-page guard can absorb. Values are clamped at the call site and rejected outright by `tile_rects`.
- **`mcp` is pinned below 2.0.** `mcp 2.0.0` (2026-07-28) removed the `mcp.server.fastmcp` module `carta/mcp/server.py` imports, and the dependency carried no upper bound — so a fresh install began failing at import with nothing in this repo having changed. The ceiling is `mcp>=1.7.1,<2`; lifting it means porting the server to the 2.x API.
- **`carta doctor` no longer suggests `--repair` for problems repair cannot fix.** Stale enrichments need the extraction re-verified against the changed source; orphaned ones need the source relocated or the doc re-pointed.

### Notes

- Existing projects are unaffected until they opt in: every new config key defaults to today's behaviour, no sidecar field is required, and non-flagged non-vector pages take the same path as before.
- The deep tier is deliberately expensive — two model calls per tile — which is why it is demand-driven rather than the default. A large sheet can be many tiles; budget an overnight drain accordingly.

## [0.15.0] — 2026-07-28

### Fixed
- **The proactive-recall hook can no longer stall prompt submission against an unreachable backend.** The hook always failed open — every path exits 0 and the prompt proceeds — so this was never a correctness bug; it was a **duration** bug. Two timeouts sat on its path: a 60 s Ollama query embed and a 10 s Qdrant client applied *per collection*, giving a worst case of `60 + 10 × n_collections` ≈ **80 s on every prompt**. That ceiling never bound in practice because the backend was on localhost, where a dead service returns `ECONNREFUSED` instantly. Pointing `qdrant_url` at a **remote host** changes the failure mode without changing a line of code: a peer that is down drops packets with no RST, so `requests` waits out the full connect timeout. The hook now runs under a wall-clock budget and stays silent when it expires. This is the prerequisite for running Carta's vector store on another machine (#106).

### Added
- **`proactive_recall.search_timeout_s`** (default `3`) — wall-clock budget covering the hook's query embed *and* its Qdrant queries together.
- **`run_search(..., timeout_s=None)`** — optional budget. Implemented as a single deadline rather than a per-call timeout, because a per-call value is not a bound: the same 3 s across one embed and N collections is 3 s × (1+N). The query embed and the Qdrant client are each clamped to the time remaining, and once the budget is spent the loop stops querying further collections and returns the results it has rather than raising — the hook's noise gate already exits silently on an empty set, so an outage degrades to silence instead of a stderr line on every prompt.
- **`get_embedding(..., timeout=60)`** — explicit per-request timeout. The 60 s default is unchanged and still suits the ingest path.

### Notes
- **No behaviour change for any caller but the hook.** `timeout_s=None` is byte-identical to previous behaviour, so `carta search`, the MCP tools and `carta eval` keep their existing timeouts — a slow explicit search over a wide candidate pool is legitimate, while a slow prompt is not. A global search timeout was considered and rejected for that reason. Pinned by `test_run_search_without_budget_keeps_legacy_timeouts`, which asserts the exact legacy values and passed *before* the implementation existed.
- An outer `ThreadPoolExecutor` wrapper is **not** a valid fix here and was not used: `__exit__` waits for the abandoned thread, so it cannot free a blocked inner call — the same reasoning already documented in `_call_ollama_judge`.

## [0.14.0] — 2026-06-20

### Added
- **OCR trust handling — diagram-OCR is marked doubted.** Every search result now carries a read-time `text_source` trust tier — `text_layer` (real PDF text), `ocr_table` (glm-ocr transcription of structured/scanned text — trusted), `ocr_visual` (llava diagram description — **doubted**) — derived from chunk payload that already exists, so it applies *retroactively* to embedded OCR chunks with no re-embed. Broad search (`carta search` CLI / `carta_search` MCP) flags `ocr_visual` hits with a caveat, and `carta focus` attaches the rendered page image to them so an agent verifies against the page rather than trusting hallucination-prone diagram prose. Trusted text-layer and table-OCR hits are unmarked. Additive metadata only — no ranking change.

### Changed
- **The diagram-OCR prompt now transcribes instead of interprets.** `LLAVA_PROMPT` (the vision-model prompt for image/diagram pages) was rewritten to transcribe visible labels, values, pin names, and reference designators exactly as printed and to *not* infer functions, designators, or values that aren't legible — eliminating fabricated facts (e.g. inventing a component's function) while preserving the findable labels (`32M Hz`, pin names, etc.). Applies to newly embedded image pages; the table-OCR path (`GLM_OCR_PROMPT`) is unchanged.

## [0.13.0] — 2026-06-20

### Added
- **`carta focus` (CLI) and `carta_focus` (MCP) — file-scoped deep retrieval.** The two-step partner to `carta search`: locate a file, then go *deep* in it. Deep mode returns up to 15 page-anchored passages from a single file (dedup off, visual cap off) so multi-part answers and register tables aren't collapsed away; an empty query returns the file's section/page outline — a synthetic table of contents straight from the payloads, no embedding. Table/figure pages come back as images: the MCP tool returns base64 inline, the CLI writes the PNG to `.carta/cache/focus/` and prints the path — rendered on demand via PyMuPDF with the ColPali page cache as a fast path. The engine reuses the existing hybrid/RRF/rerank query path with a `file_path` payload filter on every lane; read-path only, no re-embed and no change to broad-search ranking.
- **Page and section anchors on every search result.** `carta search` (CLI) now prints ` p.N §heading` when present (omitted for page-less hits), and `carta_search` (MCP) returns `page` + `section_heading`. The data was already stamped into the Qdrant payload at chunk time; search now surfaces it, so even broad results point at "≈ p.47, §6.3" instead of just naming the file.

## [0.12.4] — 2026-06-18

### Fixed
- **`carta search` returned duplicate-chunk results, burying distinct docs.** `run_search` truncated the fused candidate pool to `top_n` without de-duplicating, so several high-ranked chunks of the same document — or the same visual page repeated — could fill the shown results (e.g. 3 of the top-5 being one spec doc), even when a relevant document sat just below at the 5th *distinct* position. `run_search` now fetches a deeper candidate pool, de-duplicates by source, and applies the visual-share cap (#36) against the final `top_n`. On the proj-a eval, recall@5 **0.952 → 0.984** / MRR 0.855 → 0.875 with **zero regressions** — it recovered both the connector-harness and FSM-design docs that duplicate chunks had been crowding out (the lone remaining miss is a scanned PDF not yet OCR'd into the index). Provably non-decreasing at the doc level. Gated by `search.dedupe_results` (default on).

## [0.12.3] — 2026-06-17

### Fixed
Three follow-ups surfaced during the 0.12.2 proj-a closeout.
- **Two-pass visual *queueing* ignored `colpali_scoped_paths`.** 0.12.2 fixed the `--visual` *drain* to skip out-of-scope sources, but pass-1 queueing still marked their image-heavy pages `visual_pending` — so out-of-scope docs (e.g. patents) re-queued on every `carta embed` and inflated the "N pages await visual" count with pages the drain would never process. Queueing now honors `colpali_scoped_paths` (the same check the inline ColPali path already applied), so out-of-scope files get pass-1 text only, no phantom pending pages. The zero-extractable-text OCR-rescue path stays ungated, preserving scanned docs' only route to any indexed text.
- **Scanner emitted phantom `sidecar_path_drift` for nested junk sidecar copies.** `_iter_sidecar_files` walked every `*.embed-meta.yaml` under `.carta/sidecars/`, including stray sidecar trees replicated into `.carta/sidecars/.worktrees/<wt>/.carta/sidecars/…` by worktree checkouts or imports; each copy's `current_path` was resolved against the real repo, producing false `sidecar_path_drift` / `sidecar_broken_related` findings for sources it didn't own. The walk now skips non-canonical copies (a sidecar's location under `sidecars/` must equal where its `current_path` maps), mirroring `induct.iter_canonical_sidecars`. Removes the dead `_SIDECAR_SKIP_DIRS` constant this supersedes.
- **`carta embed` auto-induction missed uppercase `.PDF`.** New-file discovery globbed `*.pdf` / `*.md` case-sensitively, so an uppercase-extension file was perpetually flagged `embed_induction_needed` by the scanner (which lowercases suffixes) yet never auto-inducted — embeddable only via an explicit `carta embed <file>`. Discovery now matches supported extensions case-insensitively.

## [0.12.2] — 2026-06-17

### Fixed
- **Visual drain ignored `colpali_scoped_paths`.** Only the inline ColPali path enforced scope; the two-pass `--visual` drain processed every queued page, so out-of-scope docs (e.g. patents) got ColPali-embedded anyway — on proj-a ~2126 of 2252 pages, burning the slow OCR+ColPali pass on excluded docs and polluting the `_visual` collection with low-value figures. `run_visual_embed` now skips out-of-scope sources.
- **Hook judge inner timeout exceeded its outer budget.** `_call_ollama_judge` hardcoded a 4s Ollama timeout while the worker-thread budget is the configured `judge_timeout_s` (default 3s); since the executor waits for the thread on exit, the hook could block ~4s despite a 3s budget. The inner now tracks the outer budget.
- **`carta doctor --json` / `audit --json` output was corrupted** when a newer version was available: the update-available notice printed to stdout. It now goes to stderr, keeping machine-readable stdout clean.

### Changed — performance
- **MPS productionized.** `colpali_device` now defaults to `"auto"` (MPS > CUDA > CPU); `CARTA_COLPALI_DEVICE` overrides at run time; a load-time guard falls back to CPU if the GPU device can't run the model instead of failing every page. ColPali no longer runs on CPU-by-default on Apple Silicon.
- **Ollama `keep_alive`** is now set on every request (embed, rerank, hook judge, query extraction), configurable via `CARTA_OLLAMA_KEEP_ALIVE` (default `"10m"`; `"-1"` keeps models resident). Stops models reloading across idle gaps — chiefly the prompt-submit hook.

## [0.12.1] — 2026-06-16

### Fixed — scanner false positives
Follow-up to the 0.12.0 audit, cutting `carta scan` noise so the real doc-hygiene signal isn't buried. On the proj-a corpus these two fixes removed 19 false findings (`homeless_doc` 34→18, `orphaned_doc` 6→3) with no real finding lost.
- **Exclude vendored / virtualenv / scratch dirs.** `_ALWAYS_EXCLUDED_DIRS` covered only `.claude/worktrees/`, `build/`, `temp/`, so commonly-gitignored machine dirs were still walked and reported — e.g. 15 `tmp/` scratch docs and a `.pixi/.../site-packages/` vendored file flagged as `homeless_doc`. Added `tmp/`, `dist/`, `node_modules/`, `.venv/`, `venv/`, `.pixi/`, `site-packages/`, `.tox/` (matched as a path substring, so envs nested under a subproject are caught too). These live in `_ALWAYS_EXCLUDED_DIRS` rather than `DEFAULTS["excluded_paths"]` because an existing `config.yaml` replaces `excluded_paths` wholesale, so defaults never reach installed repos.
- **Exempt READMEs from the `orphaned_doc` check.** A directory README is a navigational index discoverable by structure, not islanded knowledge — so having no inbound `related:` links is expected, not a problem (mirrors the existing homeless-check README skip). Sole-README section indexes are no longer false-flagged as orphans.

## [0.12.0] — 2026-06-16

### Fixed — pre-proj-a reliability & correctness audit (CA-1..CA-27)
A 40-agent audit before a full corpus re-embed surfaced 27 high/critical issues; the blocker set is fixed here. Full report + disposition: `docs/audits/2026-06-16-pre-reembed-code-audit.md`.
- **Honest embed success accounting (CA-1/4/6/7).** The pipeline marked a file `embedded` from reaching the end of the run, not from confirming its vectors persisted — so a transient Ollama/Qdrant blip silently zeroed out whole files (or dropped 32-chunk batches) with a green summary and never retried. Files that don't fully persist now get a re-pickable `embed_failed`/`partial` status (re-discovered and retried on the next run, counted separately, non-zero CLI exit); transient batch upserts retry instead of dropping on first error; the write-path Qdrant client timeout is raised 5s→30s; and a non-768-dim embedding model fails loudly (`EmbedDimError`) instead of silently upserting nothing.
- **Encoding robustness (CA-13/22).** A UTF-8 BOM or a single non-UTF8 byte no longer silently drops a markdown file from the index or crashes the whole `carta scan` / graph build — markdown is read with `utf-8-sig` + `errors="replace"`.
- **`carta init` builds the hybrid schema (CA-10/27).** Init created unnamed-dense collections over raw HTTP while the embed path expects named dense+bm25; because existing collections are skipped, an init-before-embed project was permanently stuck on dense-only retrieval (BM25+RRF hybrid silently off). Init now routes through `ensure_collection` (single source of truth) and warns on a pre-existing legacy collection instead of rubber-stamping it.
- **Integrity scan & cleanup (CA-14/15).** `carta doctor` no longer reports every embedded `_notes` document as a false `sidecar N vs qdrant 0` count-mismatch (it now scrolls `_notes` and routes each sidecar's count to the collection its doc_type lands in); stale-generation cleanup (`delete_other_points`) retries transient errors and warns loudly on final failure.
- **Trustworthy verification tooling (CA-17/20/23/26).** `carta audit` scrolls **all** points via the Qdrant cursor (was silently capped at the first 1000 on real corpora); `carta eval` warns on a partial reranker fail-open and rejects blank/empty expectations that silently skewed recall; graph-aware search now uses the real repo root (it was globbing the empty `.carta` dir — a silent no-op).
- **`--timeout 0` / `file_timeout_s: 0` means unbounded (CA-3)**, matching `visual_timeout_s` — not a literal `join(0)` that instantly timed out every file and still exited 0.
- **Single-writer embed lock (CA-2/5/12).** `--repair`, `--visual`, targeted `--files`, and the MCP `carta_embed` tool now share one `.carta/embed.lock` with the full pipeline (new `carta/embed/lock.py`), so concurrent writers can't delete each other's just-written points; MCP returns a `busy` error instead of racing.

### Fixed
- **Visual pool dilution (#36).** Cross-collection RRF fusion interleaved text and visual
  hits ~1:1 by rank, so once a `_visual` collection had content ~half of every query's
  candidate pool was visual — including pure-text questions — halving effective text depth.
  A new `search.fusion.visual_max_ratio` knob caps the visual lane's share of the fused pool
  (default `0.2`; cap = round(ratio × pool size); freed slots backfill with deeper text).
  `1.0` restores the old behaviour, and pure-text corpora are unaffected. The cap lives in
  the cross-collection merge, so it lifts both the hybrid-alone results and the rerank pool.
  Measured on the 62-query proj-a eval: hybrid-alone recall@5 **0.839 → 0.887** (3 misses
  recovered, none regressed), the 14-query visual eval held flat at 0.857, and the reranked
  path unchanged at 0.935.

### Fixed
- **Point-ID collision (data loss).** Point IDs were hashed from the filename stem only, so
  two files with the same stem (e.g. multiple `README.md` in different subdirectories) silently
  overwrote each other's Qdrant points on every embed. IDs now hash the repo-relative file path;
  visual page IDs fixed identically.
- **Stale-generation cleanup.** Re-embeds stamped old points `stale` but left them searchable
  forever. Old-generation points are now deleted after a **complete** upsert; partial upserts
  keep the previous generation and print a warning. Pass-2 OCR chunks carry the file's
  generation; `visual_done` resets on content change so affected pages re-queue.
- **Empty-chunk guard.** PDF extraction failures produced points with identical
  embedding-of-empty-string vectors (1,400+ observed in a real corpus). Empty chunks are dropped
  at upsert; files yielding zero usable text are flagged `extraction_failed` with a loud warning
  and counted separately in the embed summary.
- **Sidecar status bookkeeping.** A successful re-embed now ends with `status: embedded`
  instead of permanently `stale` (169/971 sidecars stuck in a real corpus). `carta embed FILE`
  (force) now truly re-embeds even when the file hash is unchanged.

### Added
- **`carta doctor` corpus-integrity section.** Detects slug collisions, empty-text points,
  sidecar/Qdrant chunk-count mismatches, and stuck-stale sidecars; findings merged into
  doctor's JSON output alongside the existing environment checks.
- **`carta embed --repair`.** Purges and force re-embeds files with integrity issues; fixes
  stuck-stale sidecars in place. Summary distinguishes: repaired / purged / flagged
  `extraction_failed` / queued-for-visual / failed.

## [0.10.0] — 2026-06-11

### Added
- **Note capture — the write side of session memory.** `carta_remember` (MCP tool) and
  `carta remember` (CLI) save curated project knowledge as plain markdown files with
  `doc_type` frontmatter — `quirk` → `docs/quirks/`, `bug-note`/`helpful-note` →
  `docs/notes/` (paths configurable via `memory.quirks_dir`/`memory.notes_dir`) — and embed
  them into `{project}_notes` through the standard pipeline. Notes are git-shareable repo
  docs: they show up in `carta scan`/audit, export with `carta export`, and survive
  re-embeds. Search results and proactive-recall injections label them (`[quirk] …`).
- **Frontmatter `doc_type` override.** A `doc_type:` key in markdown frontmatter now wins
  over parent-directory inference, and `quirks/` / `notes/` directories map to note types —
  hand-written notes route correctly on (re-)embed.

### Fixed
- **`collection_for_doc_type` was dead code — note types never reached `_notes`.**
  `upsert_chunks` hardcoded the `_doc` collection; it now routes by the batch's doc_type.
  `carta init` creates `{project}_notes` (instead of the never-used `_quirk`); existing
  projects need no migration — the collection is auto-created on first capture.

## [0.9.1] — 2026-06-10

### Fixed
- **The proactive-recall hook never pays reranker latency.** The hook forced ColPali off but
  passed `search.rerank` through untouched, so enabling the LLM reranker (10s+/call with a strong
  model) made every prompt submission block on a rerank call. The hook now forces
  `search.rerank.enabled` off in its search config (mirroring the colpali-off override) — you can
  enable `search.rerank` for explicit `carta search` without slowing every prompt.
- **`carta eval` can no longer mistake a silently broken reranker for a result.** Both reranker
  backends stamp `rerank_score` only when they actually ran; `run_search` now exposes that signal
  via an optional `stats` out-param, and `carta eval` prints `rerank: applied on N/M queries` and
  **exits 1** when rerank was requested but applied on zero queries. (The 0.8.0 reranker shipped
  fully fail-open and the eval reported its numbers as a win — this class of failure is now a hard
  error.) Verified live on a 62-query technical-docs eval: hybrid 0.790 recall@5 / 0.641 MRR →
  with `qwen3.5:9b` rerank 0.871 / 0.778, reported as `rerank: applied on 61/62 queries`.

### Changed
- CI workflows bumped to Node 24 action releases (`actions/checkout@v5`,
  `actions/setup-python@v6`) ahead of GitHub's 2026-06-16 forced migration.

## [0.9.0] — 2026-06-10

### Fixed
- **LLM reranker now works with reasoning models.** `search.rerank backend: llm` sends
  `think: false`, so a reasoning model (e.g. the default `qwen3.5:0.8b`) returns its answer in
  `message.content` instead of the `thinking` stream — previously `content` was empty (or the
  model thought to the context limit and timed out), so the reranker silently failed open on
  **every** query for anyone on the default config.
- **LLM reranker parser tolerates noisy replies.** A valid JSON array followed by trailing tokens,
  or wrapped in leading prose, now parses (leading-value `raw_decode` + regex fallback) instead of
  failing open. With both fixes, a strong reranker (`qwen3.5:9b`) measured recall@5 **0.750 → 0.900**
  / MRR 0.539 → 0.699 on a technical-docs corpus. The small default `qwen3.5:0.8b` is fast but can
  *degrade* ranking on harder corpora — pick the model to fit your latency/quality budget.

### Added
- **`related:` entry resolver** — search-time normalization mapping any entry style (exact path,
  missing-`docs/`-prefix, bare id/slug, `.embed-meta.yaml` drift) to a canonical repo-root path,
  with `..`-escape guarding. Builds an undirected adjacency (forward ∪ backlinks), memoized by max
  doc mtime.
- **`carta scan` `noncanonical_related` check** — flags `related:` entries that resolve only via a
  fallback tier (with the suggested canonical path) or don't resolve at all, feeding link-graph
  cleanup. `check_broken_related` is now resolver-aware so the two checks partition cleanly (one
  finding per entry, not two).
- **Graph-aware retrieval (`search.graph`, opt-in / off by default).** Undirected 1-hop `related:`
  expansion that promotes graph-adjacent deep docs into the rerank candidate pool (fail-open). The
  mechanism is verified — it pulls a rank-33 doc to rank-12, into the pool — but measured **neutral**
  on a corpus where a strong reranker already floats in-pool docs (it rescores independent of input
  order). Shipped off by default; most likely to help corpora with a rich `related:` graph and
  relevant docs that rank deep. Knobs: `enabled`, `hops`, `seed_count`, `candidate_depth`.

## [0.8.0] — 2026-06-09

### Added
- **LLM reranker backend** for `search.rerank` (`backend: llm`). A single listwise Ollama call
  reorders the candidate pool (`llm_model`, default `qwen3.5:0.8b`; `llm_timeout_s`). Opt-in — the
  default `cross-encoder` (fastembed `bge-reranker-base`) path is unchanged. **Fail-open:** any
  Ollama error/timeout/parse failure returns the fused order, so search is never worse than today.
  Measured on a technical-docs corpus: recall@5 0.700 → **0.750**, MRR 0.546 → **0.589** with
  `qwen3.5:0.8b` (a 9b model gave no recall gain — small model is the default).

## [0.7.1] — 2026-06-08

### Fixed
- **ColPali no longer segfaults on macOS.** torch-CPU dispatched ColPali matmuls to Apple's *multithreaded* Accelerate `cblas_sgemm`, which intermittently SIGSEGV'd (exit 139, "Python crashed") during `carta embed --visual`. Carta now pins BLAS to a single thread on Darwin (`carta._compat`, applied at import before torch loads) plus `torch.set_num_threads(1)` in the visual drain. Slower per page, but stable.
- **Status-line tracks the visual pass.** `run_visual_embed` (`carta embed --visual`) now drives `StatusWriter`, so the status-line widget shows live progress during the drain instead of freezing on pass-1's final state.

## [0.7.0] — 2026-06-08

### Added
- **`carta export` / `carta import`** — share a project's embeddings between machines via a portable archive (safe tar extraction, snapshot cleanup).

## [0.6.0] — 2026-06-08

### Added
- **Two-pass visual embedding.** `carta embed` extracts text fast and queues image-heavy PDF pages (`visual_pending`) instead of blocking on inline vision; `carta embed --visual` is a slow, resumable drain that runs glm-ocr (→ hybrid text index) + ColPali (→ `_visual` collection) per page. No more datasheet timeouts. (#20)
- **Status-line embed-progress widget** + `carta statusline` subcommand (segment + idempotent install/uninstall); `carta init` offers to wire it. Live `.carta/embed-status.json` written during `carta embed`. (#23)

### Changed
- **Visual search is on by default (auto).** `embed.colpali_enabled` is now tri-state: `null`/unset = **auto** (search the `_visual` collection when it exists and is non-empty), `true` = force on, `false` = hard opt-out. The readiness check runs *before* loading ColPali, so projects with no visual content pay nothing. Two-pass output is now visible to search without a separate flag. (#27)

### Fixed
- **Cross-collection result fusion.** `run_search` now fuses text (cosine/RRF, ~0–1) and visual (ColPali MaxSim, ~10–40) hits by **rank** (Reciprocal Rank Fusion) instead of incomparable raw scores. Previously visual hits crowded out every text hit when the visual collection was enabled (recall collapsed to 0); now text and visual interleave. (#21)
- **`[visual]` extra now installs `accelerate`** — transformers ≥5 routes `from_pretrained(device_map=…)` through it, so `carta embed --visual` failed to load ColPali without it. (#22)
- **Reranker over-fetch.** Fetch `candidate_pool` candidates before reranking, then truncate to `top_n`, so the cross-encoder can rescue lower-ranked relevant docs instead of only reordering the top-`n`. (#18)
- **Proactive-recall hook is text-only** — it no longer loads ColPali (~9 s) on every prompt now that visual search auto-enables. (#28)
- **Visual-drainer tests no longer require the torch `[visual]` extra**, fixing a CI failure red on `main` since #20. (#25)

### Docs
- README: measured retrieval-quality tables (hybrid 0.550→0.700; two-pass visual 0.500→0.857 on a datasheet eval) + pointers to public benchmarks (ViDoRe, BEIR/MTEB/RTEB, FreshStack). (#26)

## [0.5.0] — 2026-06-06

### Added
- **Hybrid retrieval**: BM25 sparse + dense vectors fused via Qdrant Reciprocal Rank Fusion (`search.hybrid`). Sparse encoding via fastembed (`Qdrant/bm25`). New `[hybrid]` extra. (#14)
- **Local cross-encoder reranker** second stage (`search.rerank`, opt-in) via fastembed `TextCrossEncoder` (`BAAI/bge-reranker-base`). (#14)
- **Retrieval eval harness** + `carta eval` CLI — recall@k / MRR against a query→expected-doc YAML set. (#14)
- **ColPali directory scoping** (`embed.colpali_scoped_paths`) — restrict visual embedding to globbed paths instead of all PDFs. (#17)
- **Live `vision_routing` modes** (`auto`/`ocr`/`vision`/`off`) — previously a no-op key. (#17)
- **Configurable vision/OCR call timeout** (`embed.vision_call_timeout_s`, default 300; was hardcoded 120). (#17)
- README/AGENTS guidance on relegating heavy visual models to specific directories. (#17)

### Changed
- Default vision model `qwen2.5vl:7b` → `qwen3-vl:8b` (requires Ollama ≥0.12.7). (#16)

### Fixed
- Schema-coherent hybrid upsert — never silently drops a batch into a schema-mismatched collection; `collection_is_hybrid` narrowed to 404-only. (#14)
- Sparse tests skip cleanly when the `[hybrid]` extra is absent (`pytest.importorskip`); base CI green. (#15)

> Note: 0.4.x was tagged without changelog entries; 0.5.0 consolidates the retrieval-quality + routing-control work merged since 0.4.7.

## [0.3.2] — 2026-04-05

### Fixed
- Synced `plugin.json` and `marketplace.json` versions to match package version (were stuck at `0.3.0`).
- Replaced `${user_config.*}` template variables in dev `.mcp.json` with hardcoded localhost defaults (substitution syntax only works in plugin manifests, not hand-written project `.mcp.json` files).
- Removed stale `UserPromptSubmit`/`Stop` hook registrations from `.claude/settings.json` that pointed to missing `.carta/hooks/` scripts; plugin-native `hooks/hooks.json` handles these.

### Changed
- README: removed Superpowers dependency from plugin install instructions; replaced with direct marketplace install (`extraKnownMarketplaces` → `Ian-q/Carta`).
- README: reorganised install section — plugin path is primary, pip/uvx/curl unified under "CLI install".
- README: fixed curl URL (`carta-cc/carta-cc` → `Ian-q/Carta`).
- `skills/carta-init/SKILL.md`: corrected Step 3 verification — `carta init` copies hook scripts to `.carta/hooks/` but does not write `.claude/settings.json` (plugin-native handles Claude Code hook registration).

## [0.3.1] — 2026-04-04

### Fixed
- Fixed PyPI publish failure caused by version mismatch (tag v0.3.1 vs package 0.3.0).
- Fixed CI workflow `claude plugin validate` command with correct path argument.
- Fixed `plugin.json` schema to include required `type` and `title` fields for userConfig.

## [0.3.0] — 2026-04-04

### Added
- **Native Claude Plugin Architecture** 
  - Integrated `.mcp.json` support.
  - Added auto-registration hooks in `hooks/hooks.json`.
  - Removed legacy cache and shifted to canonical `.claude-plugin/plugin.json`.
- **Multimodal Visual Search**
  - Added Visual Embeddings (ColPali / ColQwen2) using native transformers API.
  - Expanded search scope to include visual collections directly from Qdrant.
  - Implemented structured PDF chunking with dual-extraction and table preservation.
- **Bootstrapping Enhancements**
  - Added graceful degradation when Qdrant is unreachable during `carta init`.
  - Added auto-creation of `AGENTS.md` and default slash commands.

### Changed
- Reorganized test suite (moved `conftest.py` out of `carta/` to repo root).
- Migrated away from deprecated `colpali-engine` API.

## [0.2.0] — 2026-04-01

### Added
- **Collection scoping module** (`carta/search/scoped.py`) for multi-project search
  - `get_search_collections(cfg, scope)` with `repo`/`shared`/`global` scope levels
  - `discover_collections(qdrant_url)` - discovers Carta collections from Qdrant
  - `filter_by_permission()` - project filtering with `include`/`exclude`/`all` modes
  - Global collections support (`carta_global_*` collections)
- **Multi-platform MCP support**
  - `.mcp.json` for Claude Code MCP registration
  - `.opencode.json` for OpenCode MCP registration
  - Both created automatically during `carta init`
- **Scoped search in MCP tool**
  - `carta_search(query, top_k, scope)` with default `scope="repo"`
  - Searches across multiple collections and merges results
  - Secure default: only current project collections
- **Lifecycle tracking in sidecars**
  - `current_path` field for hash-based drift detection
  - `file_hash` and `file_mtime` fields
  - Generation tracking for stale document detection
  - `status` field: `embedded` | `stale` | `orphaned`
- **Vision model pipeline for PDFs**
  - PyMuPDF-based image extraction from PDF pages
  - Ollama vision model integration (LLaVA/moondream2)
  - Automatic image description generation and embedding
  - Sidecar tracking with `image_chunks` and `vision_status`
- **Document lifecycle management**
  - `mark_stale()` - marks documents as stale when content changes
  - `cleanup_orphans()` - removes orphaned chunks from deleted documents
  - Healed sidecars automatically during embed operations
- **Smart hook v0.2** (Phase 3)
  - Automatic context injection on UserPromptSubmit
  - Three-zone score routing (high >0.85, gray 0.60-0.85, low <0.60)
  - Ollama judge for gray-zone queries (3s timeout, fail-open)

### Changed
- **MCP-first architecture** - `.mcp.json` is sole registration point
  - Removed v0.1.x plugin cache system
  - Added automatic cleanup of old plugin cache on `carta init`
- **Bootstrap hardened**
  - Post-deletion assertion for plugin cache cleanup
  - Parent-glob aware .gitignore updates
  - Portable `exec` quoting for hooks
- **Updated command structure**
  - `carta-hook` registered as console script
  - Shell stubs use exec delegation pattern

### Removed
- **Plugin cache system** (v0.1.x compatibility)
  - `~/.claude/plugins/carta/` directory no longer used
  - `~/.claude/plugins/cache/carta-cc/` directory no longer used
  - Automatic cleanup on `carta init`

### Fixed
- **stdout pollution in MCP server** - all logging now goes to stderr
- **sys.exit in MCP server** - returns structured errors instead
- **Hook fail-open logic** - returns True (inject) on timeout, not False
- **Collection naming** - consistent `{project}_{type}` namespacing
- **PDF embedding** - batch upserts with per-file timeout

[0.2.0]: https://github.com/Ian-q/Carta/compare/v0.1.11...v0.2.0

## [0.1.11] — 2026-03-24

### Added

- **`docs/install.md`** — single source for pipx, venv `PATH`, `--pip-args` syntax, PlatformIO conflicts, and post-install smoke checks.
- **Embed concurrency lock** (`.carta/embed.lock`) with atomic create and stale-PID cleanup.
- **Qdrant preflight** and **per-file progress** for `carta embed`; clearer **`carta search`** messages (empty index vs Qdrant/query errors).
- **Homeless-doc** defaults: root-file whitelist (e.g. `CHANGELOG.md`, `AGENTS.md`) and anchor path basename matching.
- **Skill cache**: warnings when replacing stale plugin metadata or removing old version directories; **PlatformIO** PATH note when another `carta` exists on `PATH`.

### Fixed

- **`carta scan`** now passes `.carta/scan-results.json` into the scanner so **`changed_since_last_audit`** baselines match the file the CLI uses.
- **`run_embed`** returns structured errors on Qdrant failure (no `sys.exit` inside the pipeline).
- **`upsert_chunks`** uses a bounded Qdrant client timeout when no client is passed in.

### Docs

- **README** links to `docs/install.md`.
- **Install test guide** defers install details to `docs/install.md` and updates first-run / baseline notes.

[0.1.11]: https://github.com/Ian-q/Carta/compare/v0.1.10...v0.1.11
