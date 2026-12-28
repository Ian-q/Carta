# Carta Install & Setup Test — Agent Guide

**Purpose:** Validate the end-to-end Carta install flow in a real repository using the PyPI package. Note anything that breaks, feels confusing, or requires steps not covered here. Report findings back to the `carta-cc` session when done.

**Target repo:** set this to your test checkout (example: `~/projects/my-repo/`).
**Package:** `carta-cc` on PyPI (install the version you intend to validate).
**Expected time:** ~10 minutes

**Install commands and troubleshooting** live in **[docs/install.md](../install.md)** — use that as the source of truth; this guide assumes a working `carta` on `PATH`.

---

## Pre-flight checks

Run these from anywhere. Confirm each before proceeding.

```bash
# Python 3.11+
python3 --version

# pip available
python3 -m pip --version

# Docker running (for Qdrant)
docker ps

# Ollama running
curl -s http://localhost:11434 | head -c 50

# nomic-embed-text pulled
ollama list | grep nomic
```

**If Qdrant isn't running:**
```bash
docker run -d -p 6333:6333 --name qdrant qdrant/qdrant
```

**If `nomic-embed-text` isn't pulled:**
```bash
ollama pull nomic-embed-text
```

> **Embed/search are optional.** If you want to test audit-only (no Qdrant, no Ollama),
> that's fine — continue through Step 4, then set `modules.doc_embed: false` and
> `modules.doc_search: false` in `.carta/config.yaml` after init.

---

## Step 1: Install carta-cc

1. Follow **[docs/install.md](../install.md)** (pipx or venv, `pipx ensurepath`, PATH, PlatformIO, `--pip-args`, smoke checks).
2. Confirm the CLI:

```bash
which carta
carta --version
carta --help
```

Expected: `which carta` points at pipx/venv (not `.platformio` unless intentional); `carta --version` matches the package you installed; help lists the subcommands (`init`, `scan`, `embed`, `search`, `doctor`, …).

**Note any errors.** If install fails, fix using `docs/install.md` before Step 2.

---

## Step 2: Run carta init

```bash
cd /path/to/your/test/repo
carta init
```

Expected output (roughly): the preflight report (`carta doctor`'s phases), then

```
Initialising Carta for project: <dirname>
  Qdrant ready at http://localhost:6333
  Ollama ready at http://localhost:11434
✓ Carta skills at <location>: 5 installed     (skipped when the carta-cc plugin is active)
✅ Carta ready. Collections: <project>_doc, <project>_notes
```

After init, verify each artifact was created:

```bash
# Config file
cat .carta/config.yaml

# Hook scripts with execute permissions
ls -l .carta/hooks/

# Gitignore updated
grep "carta" .gitignore
```

**Checklist:**
- [ ] `.carta/config.yaml` exists with `project_name: <your project>` at the top
- [ ] `.carta/hooks/` contains `carta-prompt-hook.sh`, `carta-stop-hook.sh` and `carta-session-start-hook.sh`, all executable (`-rwxr-xr-x`)
- [ ] Skills: with the `carta-cc` plugin active, init copies none and says the plugin provides them (`/carta-cc:<name>`); without it, `carta-init claude-md-sync doc-audit doc-embed doc-search` are in `~/.claude/skills/` or `.claude/skills/`
- [ ] `.gitignore` includes `.carta/scan-results.json`, `.carta/hooks/`, `.carta/visual_cache/`, `.carta/graph/`, `.carta/quarantine/`
- [ ] `CLAUDE.md` carries the Carta guidance block (`<!-- carta:guidance:start -->`)
- [ ] init did **not** create or edit `.claude/settings.json`: Claude Code hooks come from the plugin's `hooks/hooks.json`. Without the plugin they are registered by hand (see [docs/install.md](../install.md#using-carta-without-the-claude-code-plugin))

> **⚠️ AGENT PAUSE — Action required before continuing:**
> Claude Code only loads skills at session start, so newly installed skills (or a newly
> installed plugin) are not available until you restart.
>
> **Tell the user:** "Please restart Claude Code now (quit and reopen, or press Cmd+Q) so
> the Carta skills load into the new session. Then reopen this repo and resume from Step 5."
>
> **Do not continue with Steps 5–8 in this session.** Steps 3 (config review) and 4
> (`carta scan`) do not require skills and can be run now.

**Note anything missing or incorrect.**

---

## Step 3: Review and adjust config

Open `.carta/config.yaml`. The most important fields to check:

```yaml
project_name: my-project     # used to namespace Qdrant collections (matches your repo)
docs_root: docs/             # confirm this directory exists
qdrant_url: http://localhost:6333
```

Check that `docs_root` points to a real directory:
```bash
ls docs/
```

If the docs directory is named differently (e.g. `documentation/`, `doc/`), update `docs_root` in the config.

Add any repo-specific excluded paths. A list you set replaces the default list, so keep the
defaults (see `carta/install/config.yaml.example`) and add to them:
```yaml
excluded_paths:
  - node_modules/
  - .venv/
  - "*.tmp"
  - .worktrees/
  - .claude/worktrees/
  - .carta/
  - generated/        # your addition
```

**Note any config fields that are confusing or seem wrong.**

---

## Step 4: Run the structural scanner

```bash
carta scan
```

Expected: `.carta/scan-results.json` written.

Inspect the results:
```bash
python3 -c "
import json
data = json.load(open('.carta/scan-results.json'))
print('Issues found:', len(data.get('issues', [])))
print('Stats:', json.dumps(data.get('stats', {}), indent=2))
print()
print('Issue types:')
from collections import Counter
counts = Counter(i['type'] for i in data.get('issues', []))
for t, n in counts.most_common():
    print(f'  {t}: {n}')
print()
print('First 5 issues:')
for i in data.get('issues', [])[:5]:
    print(f'  [{i[\"type\"]}] {i.get(\"doc\", \"?\")} — {i.get(\"detail\", \"\")}')
"
```

Common issue types on a first scan of a repo without Carta frontmatter:
- `missing_frontmatter` — docs without `related:`/`last_reviewed:` (expected and fine)
- `homeless_doc` — markdown files outside `docs_root`
- `orphaned_doc` — docs with no cross-references and no siblings

**Note what issues were found. Note any errors or unexpected output.**

---

## Step 5: Run /doc-audit in Claude Code

Open a Claude Code session in the test repo and run:

```
/doc-audit
```

Expected:
- Carta reads `.carta/scan-results.json`
- Semantic contradiction check runs on recently changed docs
- `docs/AUDIT_REPORT.md` written (or updated) with `AUDIT-NNN` issue IDs
- If issues need triage, `docs/BACKLOG/TRIAGE.md` created or updated

**Note: does the skill trigger correctly? Does it find the scan results? Does the report look sensible for this repo?**

> **First-run note:** Before any prior scan, Carta treats **all git-tracked** `.md` / `.embed-meta.yaml`
> files (minus `excluded_paths`) as “changed” so agents can prioritize work. After the first scan,
> `changed_since_last_audit` is computed from git history vs the last scan’s commit hash in
> `.carta/scan-results.json`. If you see an empty list on a true first run, ensure `carta scan`
> writes results under `.carta/scan-results.json` and that the repo is a git checkout with files
> visible to `git ls-files`.

If a skill isn't found: with the plugin, check `/plugins` shows `carta-cc` enabled for this project; without it, check the skill directories exist in `~/.claude/skills/` or `.claude/skills/`. `carta doctor` reports which it found. Then restart the Claude Code session.

---

## Step 6: Test the hooks

The hooks fire inside Claude Code sessions (not as git hooks). With the plugin they come from its
`hooks/hooks.json`: the recall hook on `UserPromptSubmit`, and the session-memory hooks on `Stop`,
`SessionEnd` and `SessionStart`. To verify:

1. Run `carta doctor` in the test repo. Phase 5 (Hooks, this project) checks the recall hook,
   its judge model and the `carta-hook` entry point against this project's config.
2. Run `carta hook explain "some question your docs answer"`: it prints what the recall hook
   would inject for that prompt, with scores, thresholds and the judge result.
3. Open Claude Code in the test repo and submit a prompt. Nothing should error; relevant doc
   excerpts may be injected.

All hooks are fail-open: on any problem they exit 0 and the prompt goes through.

**Note: any hook errors in Claude Code output?**

---

## Step 7 (optional): Run /doc-embed

Requires Qdrant and Ollama running with `nomic-embed-text`.

If there are PDFs in the repo:
```bash
find . -name "*.pdf" | head -5
```

Or drop a test PDF into `docs/reference/` and run in Claude Code:
```
/doc-embed
```

Verify the collection appeared in Qdrant:
```bash
curl -s http://localhost:6333/collections | python3 -c "
import json, sys
data = json.load(sys.stdin)
for c in data['result']['collections']:
    print(c['name'])
"
```

Expected: `<project>_doc` and `<project>_notes` (both created by init).

**Note: did embedding complete without errors? How long did it take per document?**

---

## Step 8 (optional): Run /doc-search

Requires Step 7 to have run.

In Claude Code:
```
/doc-search what does the documentation say about [pick something relevant to this repo]
```

**Note: does it return cited results? Are they relevant?**

---

## Cleanup (if desired)

To remove Carta from the test repo without leaving a mess:
```bash
# Remove runtime and config
rm -rf .carta/

# If you registered the hooks by hand (no plugin), remove those entries from .claude/settings.json

# Remove the Carta block from CLAUDE.md (between the carta:guidance markers)
# Remove AGENTS.md and .opencode.json if init created them
# Remove docs/AUDIT_REPORT.md and docs/BACKLOG/TRIAGE.md if created
# Drop the Qdrant collections: <project>_doc, <project>_notes (and _visual / _sessions if created)
```

---

## Findings to report back

After running through the above, note:

1. **Install friction** — anything that required extra steps not in the guide
2. **Errors** — exact error messages and which step they occurred at
3. **Config confusion** — any fields that weren't obvious or had wrong defaults for this repo
4. **Skill behaviour** — anything unexpected in `/doc-audit`, `/doc-embed`, `/doc-search`, `/claude-md-sync`
5. **Hook behaviour** — did they fire? any errors?
6. **Missing steps** — anything the guide should have covered but didn't
7. **What worked well** — so we don't accidentally break it

Bring this back to the `carta-cc` repo session for fixes.
