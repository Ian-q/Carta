# Handoff primer — 2026-12-24

Current state and the next moves, for a session picking this up cold. Rewritten at each
handoff; it is not a log. Durable *why* lives in [`ROADMAP.md`](ROADMAP.md), operating
lessons in [`field-notes.md`](field-notes.md), per-issue status on
[Project #4](https://github.com/users/Ian-q/projects/4), history in
[`CHANGELOG.md`](../CHANGELOG.md).

Private project names, paths and hosts are written as placeholders (`proj-a`, `~/work/…`,
`qdrant.example.ts.net`, `192.0.2.10`); the real values are in the maintainer's auto-memory.

**`main` is at 0.20.1** (released 2026-12-23) plus the `## [Unreleased]` work below, which is
heading for **0.21.0**. CI runs the full suite on Python 3.11–3.14 plus a `wheel-smoke` job.
History was rewritten on 2026-10-17 to purge private content: never push a branch or clone
made before that date.

## What shipped since 0.20.0

- **0.20.1 (#168–#172):** `carta embed` no longer moves git worktrees' committed sidecars into
  the main tree (the legacy migration is fenced and never deletes); every sidecar reader walks
  `.carta/sidecars/` through `iter_sidecar_files`, which skips nested and junk-name copies;
  `carta doctor` reports them and `--fix` quarantines them; `carta init` no longer deletes the
  installed plugin; the remaining private examples were replaced with fictional ones.
- **Sprint 1 (#195–#204):** hook-script drift test (#184), skills only from the package and no
  duplicate skills under the plugin (#176), quarantine git-ignored (#174), `carta status`
  collapses worktrees (#175), MCP `carta_search` runs the CLI's `run_search` (#179) and
  `carta_embed` keeps stdout clean (#177), fastembed is a core dependency and a missing BM25
  encoder is loud (#180), cancelled embeds stop writing and sidecar writes are atomic
  (#181/#182), the visual drain has a real timeout and skips orphans (#173/#183), packaging and
  wheel smoke (#185), a hermetic, bounded test suite (#186), Python ≥ 3.11 (#188).
- **Sprint 2 (#206–#210):** the BM25 lane indexes with the configured `bm25_model` (#159, model
  half only), eval slices and paired-bootstrap CIs (`carta eval --compare`, #157), the
  tag-driven release workflow with trusted publishing (#187), extension-preserving sidecar
  names with an in-place legacy rename (#89), dead code and unread config keys removed (#190).
- **Sprint 3 (#215, #191):** `carta/embed/pipeline.py` split by responsibility (it is now a
  re-export shim; patch names where they are looked up), search and focus moved to
  `carta/search/`, one Qdrant client factory (`carta/qdrant.py`), and `cli.build_parser()` with a
  `COMMANDS` dispatch table. This docs refresh (#189) followed.

## Decisions already settled — do not re-derive these

The reasoning and numbers are in [`ROADMAP.md`](ROADMAP.md) "Design rationale"; in one line each:

- **HyDE belongs to the caller** (MCP MRR 0.463 → 0.698 with a frontier hypothetical; a local 9b
  writer does not help). Carta never generates one; the blend is `mean`.
- **The recall judge is a cross-encoder, not an LLM** (AUC 0.915, ~10 ms warm / ~0.5 s cold).
- **Score LLM judges with logprobs, never a bare yes/no token** (`qwen3.5:2b`: 0.78 → 0.966 AUC
  on identical data from that change alone).
- **The dense cosine is a floor, not a relevance score** — hence `low_threshold: 0.65`.
- **Reasoning models must be told not to think on budgeted surfaces** (`think: false`); the
  stale-scan judge deliberately keeps thinking.
- **One sidecar walker, one exclusion rule** (`iter_sidecar_files`, `is_excluded_rel`); never
  `rglob` `.carta/sidecars/`.

## Release mechanics

Releases are cut from a tag and the workflow never writes to `main` (#187). `release.yml`
fires on a `v*` tag push and runs these jobs, each on a fresh checkout of the **tagged commit**:

- `verify` — fails unless that commit is on `main`, then runs `scripts/check_release_version.py`
  (fails unless `carta/__init__.py`, `.claude-plugin/plugin.json` and both versions in
  `.claude-plugin/marketplace.json` equal the tag, and `CHANGELOG.md` has a non-empty
  `## [X.Y.Z]` section). Installs nothing.
- `build` — installs only the hash-pinned `build` and `setuptools` from
  `.github/release-build-requirements.txt`, builds sdist + wheel with `--no-isolation` (so no
  backend is fetched unpinned), checks both filenames carry the version, records each file's
  sha256 as a job output and uploads the `dist` artifact. Its output is the only thing published.
- `test` (the suite on 3.12, dev extras) and `smoke` (`scripts/wheel-smoke.sh` on the built
  wheel in a clean venv) — run the code with dev dependencies, read `dist`, upload nothing.
- `publish` (needs all four) — downloads `dist` by artifact ID and `sha256sum -c`s it against
  `build`'s recorded hashes (code in `test`/`smoke` could upload or replace artifacts in the
  run; the hashes are fixed before any of it runs), then publishes by PyPI **trusted
  publishing** (OIDC, `release` environment, no token, `skip-existing` so a re-run after a
  partial success passes). `github-release`
  repeats those checks (and one on the release notes, hashed by `verify`) and creates the
  GitHub Release with that CHANGELOG section as its notes and the dists attached
  (`--prerelease` for an `a`/`b`/`rc` version).

Every action is pinned to a commit SHA; `.github/dependabot.yml` proposes bumps weekly.

**What actually gates a release.** The "tag must be on main" check is a mistake guard, not a
control: whoever can push a `v*` tag can also edit that check in the commit they tag. The
gates are repository settings (the lead configures them):

- a **tag ruleset** on `refs/tags/v*` restricting creation, update and deletion to admins
  (bypass list: repository admins only);
- the **`release` environment** limited to deployments from `v*` tags (Settings →
  Environments → release → Deployment branches and tags → selected, tag pattern `v*`), so the
  PyPI OIDC token can only be minted for a tag run.

So:

1. Open a release PR (as #172 did for 0.20.1): bump the version in `carta/__init__.py`,
   `.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json` (both fields), and move
   the `## [Unreleased]` entries under `## [X.Y.Z] — <date>` with a lead line.
   `carta/tests/test_check_release_version.py` fails the PR's CI if any of these disagree.
2. Optional dry run: Actions → Release → Run workflow, pick the branch, enter `X.Y.Z`. It runs
   every step except publish and release.
3. Merge the PR, then tag the merge commit on `main`:
   `git pull && git tag vX.Y.Z && git push origin vX.Y.Z`, and watch the Release workflow.
   A failed check publishes nothing: fix it in a PR, then move the tag to the new `main` commit
   (`git push --delete origin vX.Y.Z`, re-tag, push).
   Deleting a tag fires the workflow too (a `v*` push event); its `verify` job stops it on
   purpose (`github.event.deleted`), so expect one harmless failed run per deleted tag.
4. Verify the endpoints, not the badge: `https://pypi.org/pypi/carta-cc/X.Y.Z/json` (the bare
   `/pypi/carta-cc/json` lags for minutes — see `docs/quirks/`) and the GitHub Release.
   Locally, `pipx upgrade` sees the lag too: `uv pip install -p
   ~/.local/pipx/venvs/carta-cc/bin/python --no-deps carta-cc==X.Y.Z` installs past it without
   touching torch/fastembed (`pipx runpip` is blocked when pipx uses a shared pip).

PyPI must list a trusted publisher for `carta-cc` (owner `Ian-q`, repo `Carta`, workflow
`release.yml`, environment `release`); without it the publish job fails with an OIDC error.

## Open threads

Status and sizing live on the board; this is what a fresh session most likely needs.

- **Session memory follow-ups.** #193 (catch-up indexing when `SessionEnd` never fired; PR
  #214 open, it also rewrites the session-hook paragraphs in CLAUDE.md and the README) under
  the #137 umbrella; #161 validity/supersession fields for notes and session records.
- **#118 relevance feedback** — label each recall injection used / ignored / unhelpful from the
  transcript plus that session's trace lines (`judge_backend`, `judge_score` are already
  recorded). The only source of labels from *real behaviour*.
- **Ops:** #194 scheduled ingest so an index cannot silently go months stale; #138 checkup of
  the largest registered project; #192 split-host follow-ups (remote auth, per-component
  endpoints, a negative cache).
- **Retrieval experiments** (all opt-in, draft PR #167 surveys them): #158 ettin
  cross-encoders, #159 BM25 `avg_len` and whole identifiers, #160 fusion variants, #162 HyDE into
  the BM25 lane, #163 contextual lines + doc2query, #164/#165 visual and dense embedder A/Bs,
  #166 a pre-gate for prompts that are not information needs. Validate each against the 84-query
  eval with `carta eval --compare` (paired-bootstrap CIs) before changing a default.
- **Older open items:** #81/#82 claude-md-sync granularity and heading collisions, #115 deep
  scan misses its motivating schematic, #107 annotated `related:` edges, #119 agent-driven
  metadata enrichment, #85 long-horizon OCR backend, #76 table-layout recall tests.
- **The v2 eval set is not in any repo.** 84 queries at `~/work/proj-a/.carta/eval/proj-a-v2.yaml`,
  agent-built and machine-checked but not hand-verified. It belongs in proj-a's git, **never**
  in this public repo.
- Dependabot PRs for pinned actions (#212, #213) need a look before they go stale.

## Environment and gotchas that cost time

- **Qdrant is remote** at `http://qdrant.example.ts.net:6333` (homelab, tailnet). Query
  embedding stays local (this Mac holds `nomic-embed-text`); ingest, OCR and vision go to the
  homelab GPU at `192.0.2.10:11434` through `embed.ingest_ollama_url`
  ([`split-host.md`](split-host.md)). The stale-scan 9b judge is absent on this Mac.
- **fastembed is a core dependency since #180** (the `[hybrid]` extra is a no-op alias).
  It can still be missing from a `--no-deps` or broken install, so anything
  defaulting to it must degrade gracefully — that is why `judge_backend` is `auto`. Run the
  suite **both ways**: a pytest plugin that makes `find_spec("fastembed")` return None *and*
  blocks the import (a finder merely returning None is a no-op and proves nothing).
- **Tests must never touch a real model or service.** The root `conftest.py` blocks the network
  and real Qdrant/Ollama ports, isolates `HOME`, and fakes the BM25 encoder (`offline_bm25`;
  `CARTA_REAL_MODEL_TESTS=1` runs the real one). Patch `carta.search.rerank.score_pairs` for
  judge tests.
- **Patch where a name is looked up.** `carta/embed/pipeline.py` only re-exports; a test that
  patches `carta.embed.pipeline.X` no longer affects the code that runs.
- **Branch code against another project**: run from that project with
  `PYTHONPATH=<carta checkout> ~/.local/pipx/venvs/carta-cc/bin/python -m carta …`
  (that venv holds torch/fastembed; the default python does not). Needed only for unreleased
  branches.
- **Recalibration** (after changing `judge_model`, embedding model, or corpus):
  ```bash
  python -m carta.hook.eval.calibrate chunks <qdrant_url> <collection> chunks.jsonl
  python -m carta.hook.eval.calibrate judge  <eval.yaml> chunks.jsonl     # judge_threshold
  python -m carta.hook.eval.calibrate gate   <eval.yaml>                  # low_threshold, agree_rank
  ```
  `judge_threshold` is a **raw model-specific logit, not a probability**.
- `/private/tmp` scratchpads are reaped after a few days. Durable working data goes in
  `~/.carta/` (see `~/.carta/calib/`) or a repo.

## Conventions to keep

Superpowers flow for anything non-trivial (brainstorm → spec → plan → TDD → verify); new specs
and plans go in `docs/superpowers/{specs,plans}/` and move to `docs/archive/superpowers/` once
shipped or abandoned. Isolate multi-step work in a `git worktree` under `.claude/worktrees/` —
the main checkout gets concurrent branch switching. **`main` is protected by a ruleset: changes
land by PR with the required CI checks green (no approval required); ask before an `--admin`
merge.** **Always write `Closes #N`** in the PR body (and do not over-claim it — #118 was closed
wrongly once). New issues go on Project #4 with `Area` and `Size`. No proj-a content in this
public repo — aggregate numbers only.
