---
name: doc-search
description: Search the Carta knowledge graph with a natural language query and present results with source citations.
---

# /doc-search Skill

Search the Carta knowledge graph with a natural language query and present results with source citations.

---

## Step 1: Accept the query

The user invokes this skill with a natural language query, e.g.:

> `/doc-search decoupling requirements for power rails`

Extract the query string. If the user invoked the skill with no query text, ask:

> "What would you like to search for?"

---

## Step 2: Run the Carta search command

First write a **hypothetical answer**: 2–5 sentences phrased the way this project's own docs,
datasheets or plans would state the answer — your best guess, with plausible specifics. It does
**not** need to be correct; it steers the semantic match toward documents shaped like the answer
(HyDE), which finds passages worded differently from the question. Use project context you already
have (e.g. CLAUDE.md) to make it sound like the project. Skip it only for exact-identifier lookups.

Run:

```bash
carta search "<query>" --hypothetical "<your hypothetical answer>"
```

> Uses the installed `carta` CLI. If it isn't on your PATH, run `python -m carta search "<query>"` instead (from the repo root).

Replace `<query>` with the user's query string and `<your hypothetical answer>` with your passage, both properly quoted.

Wait for the command to complete. Capture stdout and stderr.

---

## Step 3: Parse and present results

`carta search` prints one result per file, best first:

```
[<score>] <path> p.<page> §<section> — <excerpt>
    ↳ p.<page> §<section> — <excerpt>
```

The first line is the file's best chunk. The indented `↳` lines are its `passages`: up to two more
chunks of the same file (`search.passages_per_result`), since the best chunk is not always the one
that answers. `<score>` is the fused rank score, comparable only within one search.

Present results in this format:

```
## Search Results for "<query>"

### 1. <document title or filename>
**Path:** `<path/to/doc>`
**Score:** <score>
**Excerpt:** <relevant excerpt, plus any passage that answers better>

### 2. ...
```

Show the top 5 results. If the result set is empty, say "No results found for that query."

To go deep on one result, run `carta focus --source <path> "<query>"` (MCP: `carta_focus`): it
returns page-anchored passages from that file only, and table or figure pages as images. Omit the
query for an outline of the file.

If the question is about earlier work rather than the docs ("what did we do about X last week?"),
use `carta recall "<words>"` (MCP: `carta_recall`) instead: it searches past Claude Code sessions,
which are indexed only when session memory is turned on.

---

## Step 4: Fallback — grep if Qdrant unreachable

If the `carta search` command exits with an error indicating Qdrant is unreachable (look for "connection refused", "collection not found", or "unreachable" in stderr):

1. Notify the user: "Qdrant is unreachable — falling back to text search."
2. Run a grep-based fallback. Split the query into keywords and search:

```bash
grep -r --include="*.md" --include="*.txt" --include="*.yaml" -l "<keyword>" .
```

Run once per significant keyword (skip stop words). Combine the file lists (union). For each matched file, show the file path and the matching line with context (`grep -n -C 2`).

Present fallback results with a note that these are keyword matches, not semantic matches.

---

## Step 5: Offer follow-up

After presenting results, offer:

> "Would you like to open any of these documents, run `/doc-audit` to check for issues, or refine the search?"
