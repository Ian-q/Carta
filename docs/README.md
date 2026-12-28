# Carta docs

Map of this documentation tree for humans and coding agents. Start here, then jump to the right doc.

- Project overview + quickstart: repo-root **[README.md](../README.md)**
- Agent surface (CLI · MCP tools · hook · module map): **[CLAUDE.md](../CLAUDE.md)**, the one maintained reference; [AGENTS.md](../AGENTS.md) points there

## I want to… (routing)

| Goal | Go to |
|------|-------|
| Install / set up Qdrant + Ollama + models | [install.md](install.md), then `carta doctor` |
| Run Qdrant/Ollama on another machine (GPU box for ingest, local for queries) | [split-host.md](split-host.md) |
| Keep an index fresh on a schedule (launchd, systemd, cron) | [scheduled-embed.md](scheduled-embed.md) |
| Find **structural** doc issues (stale/broken `related:`, homeless/orphaned docs, paths that no longer exist) | `carta scan` (no LLM) or the `/doc-audit` skill → `docs/AUDIT_REPORT.md` |
| Find the docs that describe files you changed | `carta impact <path>...` / `carta impact --diff` |
| Find what an earlier session did | `carta recall "<words>"` / `carta_recall` |
| Check **embedded-data integrity** (orphaned sidecars, damaged/duplicate points) | `carta audit` / `carta doctor` |
| Diagnose a **retrieval-quality** problem (recall/ranking) | `carta eval` / `carta eval recall` against an eval set, `carta search --trace` for one document (see [../README.md](../README.md) "Retrieval quality") |
| Embed visually-rich PDFs (datasheets, diagrams) | two-pass: `carta embed`, then `carta embed --visual`; `carta flag` for a deep re-scan (README "Visual Embedding") |
| Capture a durable project note | `carta remember` / `carta_remember` → lands in `quirks/` or `notes/` |
| Understand a shipped feature's design | its spec in [archive/superpowers/specs/](archive/superpowers/specs/) (+ the matching plan in `archive/superpowers/plans/`); [ROADMAP.md](ROADMAP.md) holds the why |
| See what is open or in flight | the [GitHub board](https://github.com/users/Ian-q/projects/4) and [HANDOFF.md](HANDOFF.md) |
| Verify an install end-to-end | [testing/install-test-guide.md](testing/install-test-guide.md) |

(The overlapping "audit" commands are disambiguated in [../README.md](../README.md) "Which audit command?" and in [../CLAUDE.md](../CLAUDE.md) "Which command?".)

## Docs map

- **[install.md](install.md)** — setup walkthrough (Qdrant, Ollama, embedding/vision/OCR models; using Carta without the plugin).
- **[split-host.md](split-host.md)** — remote Qdrant + a GPU host for ingest, local query path, API keys; how the recall hook fails open.
- **[scheduled-embed.md](scheduled-embed.md)** — `carta embed --if-due` and launchd, systemd and cron recipes.
- **[HANDOFF.md](HANDOFF.md)** — current state, settled decisions and release mechanics, for whoever picks the work up next.
- **[ROADMAP.md](ROADMAP.md)** — how the subsystems relate and why approaches were taken or abandoned (no per-issue status).
- **[field-notes.md](field-notes.md)** — operating notes for agents (unreleased builds, the eval loop, `doctor → embed --repair`).
- **[quirks/](quirks/)** — captured quirk notes (surprising system/hardware behavior).
- **notes/** — captured bug-notes / helpful-notes (created on demand by `carta remember`).
- **[testing/](testing/)** — install/verification guide and historical field-test write-ups.
- **[audits/](audits/)** — dated one-off audits (historical).
- **[archive/superpowers/](archive/superpowers/)** — specs and plans for shipped or abandoned work (see below).
- **`AUDIT_REPORT.md`, `BACKLOG/TRIAGE.md`** — written by the `/doc-audit` skill (rolling `AUDIT-NNN` findings and `DOC-NNN` triage items). They are committed, and were reset when the 2026-06 audit findings went stale; open work is tracked on the [GitHub board](https://github.com/users/Ian-q/projects/4), not here.

## MCP tools

The seven `carta-mcp` tools (`carta_search`, `carta_focus`, `carta_embed`, `carta_scan`,
`carta_remember`, `carta_impact`, `carta_recall`) and their arguments are listed in
[CLAUDE.md](../CLAUDE.md#carta-surface--authoritative-reference), next to the CLI table; the
docstrings in `carta/mcp/server.py` are the source.

## archive/superpowers/ — specs and plans

Per the development flow in [../CLAUDE.md](../CLAUDE.md) ("Development Workflow"): a **spec** captures an approved design; the matching **plan** is its phased implementation. New ones are written to `docs/superpowers/specs/` and `docs/superpowers/plans/`; once the work ships (or is abandoned) they move to `archive/superpowers/`. A spec and its plan share a date-slug, e.g.
`specs/2026-06-14-contextual-chunk-headers-design.md` ↔ `plans/2026-06-14-contextual-chunk-headers.md`.

Archived docs are records, not maintained references: the code, CLAUDE.md and the CHANGELOG win where they disagree. Some carry YAML frontmatter (`status`, `id`, `related`); most later ones note their status in the body, if at all.
