# Carta Roadmap

> **This file holds no status.** What is open, what it is sized at, and what blocks what all live on
> the **[Carta Roadmap board](https://github.com/users/Ian-q/projects/4)** — issues are the source of
> truth for *what is open*, and the board for *where it sits*. This file is the durable relational
> view: how the subsystems fit together and why the project went the way it did. If a sentence here
> would become false when an issue closes, it belongs on the board instead. History — what
> shipped when — is [`CHANGELOG.md`](../CHANGELOG.md); shipped and abandoned designs are in
> [`archive/superpowers/`](archive/superpowers/).

---

## How the subsystems relate

```mermaid
flowchart TD
    subgraph retrieval["Retrieval quality"]
        DEDUP["#73 search result dedup<br/>recall 0.952→0.984"]
        PASSAGES["#153 rerank chunks before dedup<br/>+ runner-up passages per file"]
        RERANK["reranker rank-prior<br/>(abandoned — lever spent)"]
        REPAIR["#123 retrieval path repair<br/>+ per-stage --trace"]
        EVAL2["#19 84-query eval<br/>(pdf-deep, vocab-mismatch, rejects)"]
        HYDE["HyDE: caller-written<br/>hypothetical answer"]
    end
    subgraph storage["Storage integrity"]
        VIS["#78 visual doc_generation<br/>+ orphan sweep"]
        WAL["Qdrant ≥1.17.1 pin<br/>(upstream WAL-reader regression)"]
    end
    subgraph ingest["Ingestion"]
        DEEP["#111 demand-driven deep scan<br/>(flag → tile → structure prompt)"]
        SHEET["#95 spreadsheet sources"]
        RESTALE["#152 changed-file re-embed<br/>(content hash vs sidecar)"]
        SPLIT["#116 split-host Ollama<br/>(ingest host vs query host)"]
    end
    subgraph hygiene["Sidecar hygiene"]
        WALK["one sidecar walker +<br/>one exclusion rule"]
        QUAR["doctor --fix quarantines,<br/>never deletes"]
    end
    subgraph sessions["Session memory"]
        SREC["deterministic session records<br/>(no model call, turn citations)"]
        RECALL["carta recall / carta_recall<br/>+ SessionStart brief"]
        CMEM["claude-mem import<br/>(unverified leads)"]
    end
    subgraph agent["Agent retrieval + hooks"]
        FOCUS["carta focus"]
        HOOK["#10 stale-ref hook (4 slices)"]
        SYNC["claude-md-sync (#87)"]
    end
    subgraph second_arm["Graph arm (deterministic, no vector stack)"]
        MENTION["mention edges + carta impact<br/>(doc names a path)"]
        COCHANGE["co-change edges<br/>(files and docs edited together)"]
        SYMBOL["symbol resolution<br/>(identifier to defining file)"]
    end
    VIS -- "removed the storage cause<br/>#73 was masking" --> DEDUP
    DEDUP -- "saturated the eval; residual<br/>miss is an OCR data gap" --> RERANK
    REPAIR -- "made the lanes observable;<br/>fusion is now client-side" --> DEDUP
    REPAIR -- "gate reads rank + cosine,<br/>never the fused score" --> HOOK
    DEEP -- "covers what a text layer<br/>cannot answer" --> VIS
    HOOK --> SYNC
    HOOK -- "a named path is a cheaper,<br/>stronger signal than a cosine" --> MENTION
    MENTION -- "which source change<br/>invalidates which section" --> SYNC
    MENTION -- "same store,<br/>new edge kind" --> COCHANGE
    MENTION -- "stored identifiers<br/>are its input" --> SYMBOL
    FOCUS -- "deep partner to search<br/>(locate → go deep)" --> DEDUP
    RERANK -- "saturation made the next<br/>lever unmeasurable" --> EVAL2
    EVAL2 -- "re-exposed a first-stage<br/>lever: +0.24 MRR on MCP" --> HYDE
    DEDUP -- "kept one result per file;<br/>its best chunk was often a loose match" --> PASSAGES
    RESTALE -- "sidecar hash is the<br/>only staleness signal" --> WALK
    WALK -- "a reader that sees junk<br/>copies acts on them" --> QUAR
    SPLIT -- "query path stays local:<br/>the hook blocks every prompt" --> HOOK
    SREC --> RECALL
    CMEM -- "same record shape,<br/>no transcript behind it" --> SREC
    RECALL -- "same hybrid lanes<br/>as doc search" --> REPAIR
```

## Design rationale worth keeping

These outlive any individual issue, and are the things a fresh session most often needs to *not*
re-derive.

- **Score scales are not interchangeable, and Carta carries four.** A chunk can be ranked by dense
  cosine (0–1), by BM25, by *two different* RRF layers (intra-collection at `rrf_k`, then
  cross-collection fusion), and — in the visual lane — by ColPali MaxSim, a sum over query tokens
  that runs an order of magnitude higher than any cosine. Numbers from different layers look alike
  and compare meaninglessly. Every retrieval bug found so far has been a version of this: a
  threshold calibrated for cosine applied to RRF, or a merge that sorted MaxSim against cosine. When
  touching retrieval, name which scale a number is on before comparing it to anything.
- **Hence: rank for agreement, cosine for relevance.** The proactive-recall gate deliberately reads
  two different signals for two different questions. Rank is relative to the result set and says
  nothing about whether the query was answered — `hits[0]` always ranks well among the results,
  however bad they all are. The dense lane's raw cosine is the only absolute measure available. The
  asymmetry is load-bearing: a sparse-only top hit has no cosine and is *judged*, never silenced,
  because silently dropping it is the original defect.
- **The dense cosine is a floor for "nothing answers this", not a relevance score.** Calibrating
  the recall gate (#118) measured the top hit's cosine against labelled outcomes: relevant
  0.651–0.815, plausible-but-wrong 0.714–0.795 (*higher* than relevant, on median), unrelated
  0.616–0.784. They overlap almost entirely — 71% of unrelated top hits outscore the weakest
  relevant one — so no threshold separates relevant from irrelevant. What the cosine *does*
  separate is "nothing in the corpus answers this prompt" (0.600–0.659, measured with off-corpus
  prompts an eval set cannot supply) from everything else. Hence `low_threshold` 0.65: just under
  the weakest relevant hit, just above the no-answer band. Discrimination beyond that is the
  judge's job, which is why the judge got replaced before the thresholds got tuned.
- **Cheap judges change what the gate should bypass.** `agree_rank` was 3 when the judge was an
  LLM call that always timed out, so skipping it liberally was the lesser evil. With a ~10 ms
  cross-encoder the calculus inverts: at `agree_rank: 1` (rank 0 in both lanes) zero unrelated
  top hits inject unvetted, against six at 3, and everything else is simply judged. Tuning a
  gate before its judge works measures the wrong thing.
- **A judge's score must be recorded, not just its verdict.** The hook writes `judge_backend` and
  `judge_score` into each trace record: a boolean cannot be recalibrated, and the threshold is the
  only knob calibration has.
- **A gate zone that cannot be reached is worse than a missing gate.** The first version of that
  gate had a structurally unreachable "silent" branch — a hit deep in both lanes can never be the
  fusion argmax, so the branch guarding against it never ran. It read as defensive and was inert.
  Reachability of every branch is now proven by tests driving real fusion output through the real
  gate.
- **A saturated eval hides levers; the fix was harder questions, not more of them.** Across
  #35/#36/#37, contextual headers, and the #73 dedup, hybrid recall@5 climbed 0.790 → 0.984 on the
  62-query set, and the reranker rank-prior experiment
  ([abandoned spec](archive/superpowers/specs/2026-06-13-reranker-rank-prior-design.md)) found no chunking or
  embedding problem left. The rebuilt 84-query set asks what the old one did not — answers buried in
  long PDFs, questions sharing no vocabulary with their answer, design rationale, and `reject` hard
  negatives — and baseline recall@5 fell to 0.655. That headroom is what made HyDE measurable.
- **HyDE belongs to the caller, not to Carta.** Blending a *plausible* answer into the dense query
  vector is a large win when a frontier model writes it (MCP MRR +0.24), and no win when a local
  9b does — so the hypothetical is an argument, never something Carta generates. The blend keeps
  the question in the vector (`mean`, not hypothetical-only): the three Claude variants tie within
  noise, but `mean` has the fewest regressions and is the only 9b variant whose CI stays above zero —
  it degrades gracefully when the hypothetical is poor. **A wrong answer is not a usable anchor:** dense embeddings encode topic, not truth, so
  "the bus runs at 250 kbps" and "…500 kbps" embed together; subtracting a wrong answer is
  neutral-to-harmful and its opposite vector is simply off-topic (0/84 found, dense-only).
  [Spec with the full table](archive/superpowers/specs/2026-09-21-hyde-hypothetical-query-design.md).
- **Carta has a second arm, and it shares no code with the first.** The embedding arm answers
  "which passage is about this?"; it cannot answer the reverse question an agent has while editing
  code, "which docs describe the file I am changing?". A doc that names `src/parser/frame.py` has
  declared that relation more reliably than any cosine can, and reading it needs no model. So the
  graph arm (`carta/graph/`) is deterministic: extraction is a pure function of (doc path, doc
  text, the set of repo paths), the same tree always yields the same edges, and the store is a
  cache that can be deleted and rebuilt. **It imports nothing from the vector stack** (stdlib and
  PyYAML only, pinned by a subprocess test), because its whole value is being available when
  Qdrant and Ollama are not, and being cheap enough to run on every diff. One SQLite edge store
  holds every kind: mention edges today, with a schema that already fits co-change and symbol
  edges, so each later kind is a new writer, not a new subsystem.
- **The graph arm is judged by PR replay, not by the retrieval eval.** Every mainline commit that
  touched both code and docs is a free labelled example: the code it touched is the query, the
  docs it edited are the answer. Edges are extracted from the commit's *parent* tree through git
  objects, so nothing leaks. Three rules keep the number honest: state the population (commits
  scanned, eligible, and why the rest were skipped); score baselines on the identical commits
  (most-edited docs, basename grep, basename grep with the same rarity weighting, since a win over
  an unweighted baseline could be the weighting rather than the edges); and repeat every table
  without "hub" docs such as a changelog, which every method predicts correctly. A win that
  appears only with hubs included proves nothing, so when hubs exist the verdict is given on the
  no-hub table alone. Two more things belong in every report because they change the number
  without changing the history: where the settings came from (the command reads
  `.carta/config.yaml` from the work tree, and `excluded_paths` decides which docs can be gold),
  and an MRR that reads the whole ranking so it does not move with the cutoffs asked for.
- **Storage failures get root-caused before they get worked around.** The Qdrant WAL corruption
  (`wal.rs:150 Utf8Error`) looked like a bind-mount/fsync problem and was an upstream 1.17.0
  WAL-reader regression (qdrant#8455); no data was lost. Hence the `QDRANT_IMAGE` ≥ 1.17.1 pin
  rather than a storage redesign.
- **Judge model size is a per-surface decision — and the recall judge is not an LLM at all.** The
  hook blocks prompt submission, so its judge is a local cross-encoder (~10 ms warm, ~0.5 s cold,
  no Ollama): "does this passage answer this query" is exactly what a cross-encoder scores, and it
  beat every small LLM tried (AUC 0.915 vs 0.78 for a binary `qwen3.5:2b`, 0.58 for `0.8b`). The
  stale-scan / claude-md supersession judge runs pre-push, so it deliberately keeps a larger,
  higher-precision LLM — *with* thinking, which it needs for precision and can afford there.
- **Reasoning models must be told not to think on a budgeted surface.** Ollama lets one emit a
  hidden chain of thought unless the request says `"think": false`, and it is not reported in
  `eval_count` when output is format-constrained, so it hides as unexplained latency. One recall
  judge call measured ~3,100 thinking tokens / ~55 s against a 3 s budget: the judge zone was
  silent for months. Any new judge/LLM call on a latency-critical path sets `think: false`.
- **The hook is on the latency budget of every prompt.** It blocks submission, so anything it
  imports is paid per prompt by every project. A single module-level import of a ColPali helper —
  read purely for a boolean — pulled in torch and cost ~3.1 s per prompt until v0.16.1. Imports on
  that path stay function-local, and a static AST test pins the invariant, because a runtime probe
  passes vacuously wherever torch is absent.
- **Deep scanning is demand-driven because it cannot be afforded by default.** Tiling a page at
  300 dpi with two prompts per tile is not a cost every page can carry, so a document is *flagged*
  into that tier. The corollary is that a cost knob must never silently become a correctness switch
  — `colpali_scoped_paths` once gated OCR coverage as well as ColPali, so an out-of-scope PDF got
  zero visual coverage rather than merely no ColPali vectors.
- **One collapsed result per file needs more than one passage.** Deduplicating to one result per
  file (#73) fixed recall, but the file's fusion-best chunk was often a loose match while another
  chunk held the answer. So the reranker scores chunks *before* they collapse (the pool counts
  chunks and grows until it holds `top_n` files), and each result carries its runner-up chunks as
  `passages`. File order is unchanged, so doc-level recall cannot move; what moved was whether the
  shown text answers (hit@5 0.40 → 0.55 on a 20-query recall set).
- **The sidecar's content hash is the staleness signal, so every embed path must stamp it.** The
  batch path once wrote sidecars with no `file_hash`, which made every file it embedded invisible
  to change detection. Now every path re-embeds on a hash change as a new generation with the old
  one stale-flagged, and a hashless sidecar is either backfilled (mtime unchanged since embed) or
  re-embedded once — never trusted.
- **Sidecar state is walked through one iterator and excluded by one rule.** The legacy co-located
  migration once walked the whole repo and swept git worktrees' committed sidecar trees into the
  main one, and every reader that used its own `rglob` then counted, queued or re-processed the
  copies. Two rules came out of it: readers go through `iter_sidecar_files`, which skips nested and
  junk-name sidecars, and exclusion has one implementation, `is_excluded_rel`, which the scanner,
  embed induction and the graph share. Cleanup is a separate, explicit step — `carta doctor --fix`
  moves junk to `.carta/quarantine/` and deletes nothing — because a hygiene pass that deletes is
  one bug away from deleting real state. Sidecar names keep the source extension so same-stem
  files cannot collide; legacy names are renamed in place, never re-embedded.
- **Ingest and query want different machines.** OCR and vision run at minutes per page on a laptop
  and seconds on a GPU host, while the recall hook blocks every prompt and needs a host that
  always answers in milliseconds. One `ollama_url` could serve only one of them, so
  `embed.ingest_ollama_url` sends embeds, OCR and vision to the ingest host and everything on the
  query path — query embed, HyDE, rerank, both judges — stays on `ollama_url`. Unset, both paths
  are one host. The embedding model must be the same build on both, or the lanes compare vectors
  from different spaces. Details: [`split-host.md`](split-host.md).
- **Session memory is deterministic and cites its sources.** A session record is built from the
  transcript with no model call — prompts, files edited, commits, issue and PR refs, the final
  message — and every derived statement carries the turn range it came from. An outcome is kept
  as verified only if its quote is found in the cited turns. A model-written summary would be
  cheaper to read and impossible to trust; this way `carta recall` can always point back at the
  transcript (or at the record's own copy once the transcript is pruned). Records live in their
  own `<project>_sessions` collection, searched with the same hybrid lanes as documents, so the
  retrieval and eval machinery is shared rather than forked. Imported claude-mem history has no
  transcript behind it, so it is marked `verified: false` and cited by its store row: a lead, not
  a quote. The hooks that drive it are fail-open, detached and silent; there is no daemon and no
  PreToolUse hook, so a slow index can never block a tool call.
- **Session recall prefers dates and does not abstain.** A rule-based parser turns "in early
  November" into a window whose sessions rank first (a preference, because people misremember
  dates); on a private 50-query set it took MRR from 0.635 to 0.705, all of it on temporal
  queries. An empty answer for a query history cannot answer was tried and rejected: a floor on
  the raw BM25 score plus the cross-encoder caught 6 of 8 such queries on the tuning half, but 2
  of 8 on the held-out half while silencing 4 of 25 answerable ones. Reranking sessions with the
  cross-encoder did not help either.
