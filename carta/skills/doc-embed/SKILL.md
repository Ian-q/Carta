---
name: doc-embed
description: Embed documents into the Carta knowledge graph and enrich newly embedded files with spec summaries.
---

# /doc-embed Skill

Embed documents into the Carta knowledge graph and enrich newly embedded files with spec summaries in their `.embed-meta.yaml` sidecars.

---

## Step 1: Run or refresh the structural scanner

Check if `.carta/scan-results.json` exists and was written less than 1 hour ago (compare `run_at` timestamp to current time).

- If fresh: read it directly.
- If stale or missing: run the scanner first:

```bash
carta scan
```

> Uses the installed `carta` CLI. If it isn't on your PATH, run `python -m carta scan` instead (from the repo root).

Files flagged `embed_induction_needed` have no sidecar yet. You do not need to create one:
`carta embed` inducts them itself.

---

## Step 2: Induction is automatic

Do not hand-write `.embed-meta.yaml` sidecars. `carta embed` writes a sidecar for every pending
file (`generate_sidecar_stub` in `carta/embed/induct.py`) under `.carta/sidecars/`, mirroring the
source's repo-relative path with its extension kept (`docs/reference/foo.pdf` →
`.carta/sidecars/docs/reference/foo.pdf.embed-meta.yaml`). Hand-written stubs risk fields that
differ from the ones the pipeline expects.

---

## Step 3: Run the embed pipeline

Run the embed command:

```bash
carta embed
```

Wait for the command to complete. Capture stdout/stderr. The command reports which files were newly embedded, which were re-embedded because their content changed, and which were skipped (already up to date). To embed specific files right away, name them: `carta embed <file>...`. Image-heavy PDF pages are queued for a slower visual pass, which runs with `carta embed --visual`.

Parse the output to build a list of newly embedded files.

---

## Step 4: Spawn parallel agents

### Enrichment Agent

The `spec_summary` and `used_in` fields are agent-only metadata: nothing in Carta's code reads them,
and they do not affect search. Write them for the human and agent readers of the sidecar.

For each newly embedded document:

1. Read the `.embed-meta.yaml` sidecar for the file.
2. Read the source document (for PDFs use the Read tool, first 20 pages) to extract key information.
3. Produce a `spec_summary` block appropriate to the document type:
   - For datasheets/component specs: include `absolute_max`, `critical_design_rules`, `pin_assignments`, `key_sections` (all with page citations).
   - For manuals/guides: include `overview`, `key_procedures`, `warnings`, `index_sections`.
   - For general docs: include `summary`, `key_topics`, `related_docs`.
4. Write the `spec_summary` back to the `.embed-meta.yaml` sidecar.
5. For each path listed in `used_in` in the sidecar: read the referenced document and check for potential spec conflicts. If found, append a TRIAGE entry to `docs/BACKLOG/TRIAGE.md`:

```markdown
### DOC-NNN [doc-embed] <component>: <short description>
**Source:** doc-embed enrichment (embedded <date>)
**Type:** spec_conflict
**Docs:** `<source_doc_path>` → `<used_in_path>`
**Action:** <specific verification needed, with page citation>
```

---

## Step 5: Update TRIAGE.md

If any TRIAGE entries were written in Step 4, confirm the file was updated and report the count.

---

## Completion

Report a summary:

> "Embed complete. N files newly embedded, M files enriched, K spec conflicts written to TRIAGE.md."
