# Split-host deployment

Carta's slow work is all on the ingest side: OCR runs at roughly a minute and a half per page on
a laptop CPU, and vision descriptions and a large judge model are not much better. A spare
machine with a GPU does that work in seconds. The search path is different. The recall hook runs
on every prompt and blocks it, so it needs a host that answers in milliseconds and is always
reachable.

A split-host setup puts each kind of work on the machine that suits it:

| Work | Where | Config key |
|---|---|---|
| Vector store | GPU host, or any always-on box | `qdrant_url` |
| Document embeds, OCR, vision (`carta embed`) | GPU host | `embed.ingest_ollama_url` |
| Query embed, HyDE, long-prompt shortening in the recall hook, the recall-hook judge when `judge_backend: ollama` | this machine | `embed.ollama_url` |
| LLM rerank (`search.rerank.backend: llm`) | either | `search.rerank.llm_ollama_url`, else `embed.ollama_url` |
| Stale-scan and `claude-md` judge (a 9b model, run before a push) | GPU host | `hooks.stale_scan.ollama_url`, else `embed.ollama_url` |

The recall hook's default judge is a cross-encoder that runs inside the hook process (fastembed),
so it uses no Ollama host at all. The hostnames below are placeholders.

## Configure

```yaml
# .carta/config.yaml
qdrant_url: http://gpu-box.example:6333

embed:
  ollama_url: http://localhost:11434               # query path: keep it local
  ingest_ollama_url: http://gpu-box.example:11434  # ingest path: the GPU host
  ollama_model: nomic-embed-text:latest            # must be the same build on both hosts

proactive_recall:
  connect_timeout_s: 1.0   # TCP probe of remote backends before each prompt
  search_timeout_s: 3      # wall-clock budget for the recall search
  down_cache_s: 60         # after a failed probe, skip recall this long without probing again

hooks:
  stale_scan:
    ollama_url: http://gpu-box.example:11434       # optional: the large judge on the GPU host
```

If you leave `ingest_ollama_url` out, both paths use `ollama_url`, exactly as before this setting
existed. Single-host projects need no change.

Pull the models each host uses:

```bash
# this machine (query path)
ollama pull nomic-embed-text
# gpu-box (ingest path)
ollama pull nomic-embed-text
ollama pull glm-ocr
ollama pull qwen3-vl:8b
```

The embedding model has to be the same build on both machines. Documents are embedded on the
GPU host and queries on this machine. Two different builds put their vectors in different
spaces, and search quality drops with no error message. `carta doctor` compares the two digests.

Ollama on the GPU host has to listen on the network (`OLLAMA_HOST=0.0.0.0`), and Qdrant's port
has to be reachable from this machine. Neither service has authentication by default. Keep them
on a private network or a VPN, and do not expose either one to the internet.

## Trusted servers

The first time a command you type needs a server on another machine, Carta shows what it is for and
asks:

```
This project's config sends data to servers this machine does not trust yet:

  http://gpu-box.example:11434  Ollama: receives document text
  http://gpu-box.example:6333   Qdrant: stores your document text and answers searches

Trust them on this machine, for every project? [y/N]
```

The answer is stored in `~/.carta/trust.json` (`$CARTA_HOME`), readable only by you, never in a
repository. The rules:

- **Trust belongs to one exact `scheme://host:port`.** `localhost` and loopback addresses such as
  `127.0.0.1` need no answer. Names are not looked up, so `box.localhost` is asked about.
- **All or nothing per config.** Until every server a config names is trusted, Carta contacts none
  of them. Text read from your Qdrant can then never reach a server you did not approve.
- **Some projects need their own approval** even on trusted servers: one whose `project_name`
  already belongs to another checkout on this machine, one that would use a key you saved, and one
  with `cross_project_recall` on. A later change of server or name in such a project asks again.
- **A name belongs to the first checkout allowed to use it.** Git worktrees share it, also those of
  a bare repository. Names that differ only in letter case or Unicode form count as the same name.
  If you move or delete that checkout, the next one with the name is asked about once, because Carta
  cannot tell your moved project from somebody's clone. If the wrong
  checkout has the name, run `carta trust --revoke` in it, then `carta trust` in yours.
- **`carta import` checks the name too**, also with `--qdrant-url`: restoring under another
  checkout's project name needs a yes, or `--replace-project NAME`.
- **Hooks, MCP tools, the git stale-scan hook and `carta embed --if-due` never ask.** They skip
  their work. Claude Code shows one line per session, and `carta doctor` and `carta status` say why.
- **Redirects are never followed.** If a server redirects, put its final address in the config.
- A server URL may have a plain path (`https://host.example/qdrant`), but no query, `user@` or
  escapes. Keys and session approval still need a bare origin.

`carta sessions approve`, `carta auth set`, `carta import` and the `CARTA_QDRANT_URL` /
`CARTA_OLLAMA_URL` you give `carta init` count as the answer for the servers they name.

```bash
carta trust                                   # review the current project
carta trust http://gpu-box.example:6333       # trust a server (the port is required)
carta trust --list
carta trust --revoke http://gpu-box.example:6333
carta trust --revoke                          # withdraw this project's own approval
```

**CI and scripts.** Without a terminal, a command that needs an untrusted server fails and sends
nothing. Name the servers in the job's environment:

```bash
export CARTA_TRUSTED_ORIGINS="https://qdrant.example:6333 http://gpu-box.example:11434"
```

There is no wildcard, and only commands you type read it: hooks and MCP tools do not. If the job
also uses a key or `cross_project_recall`, run `carta trust --yes` in the checkout instead, after
checking the config. `--yes` accepts whatever servers the config names, so do not use it on a
repository you have not read.

**When something is damaged.** If `trust.json` cannot be read or other users can access it, Carta
contacts no server for any project and says how to fix the file. You may also delete it: Carta
notices, forgets every server, and asks once for each project whose name it no longer knows.
`registry.json` (the list behind `carta status`) matters only until the names have been copied
from it, right after the upgrade. If it is damaged or deleted before that, each project is asked
about once.

**Upgrade notes.** Besides the question about servers:

- A Qdrant address without `http://`, such as `localhost:6333`, still works. An Ollama address
  needs `http://` or `https://`, as before; the message now says so.
- A `project_name` with a character Qdrant refuses (such as `org/repo`), a `#`, a `%` escape, or a
  space at either end can no longer be used with a server. Commands that contact none, such as
  `carta impact`, still work. Change the name in `.carta/config.yaml`, then run
  `carta embed --repair`.
- Two checkouts that share a name, or a name that a since-deleted checkout also had, are listed in
  the first question. Until you answer, recall is off in them, on a local server too.
  That includes a deleted git worktree outside the usual folders (`.worktrees/`, `worktrees/`,
  `.claude/worktrees/` in the checkout): Carta cannot tell it from a project that moved.
- A server that answers with a redirect is refused; put its final address in the config.

What this does not cover: a trusted server can be used by any project under a name no other
checkout here has. On a Qdrant shared with other people, that includes their projects.

## Authentication

Carta can send an API key to Qdrant (the `api-key` header, for a server started with
`QDRANT__SERVICE__API_KEY`) and a bearer token to Ollama. Ollama does not check tokens itself, so
that one is for a reverse proxy in front of it.

```bash
carta auth set qdrant --url https://gpu-box.example:6333    # asks for the key; or pipe it on stdin
carta auth set ollama --url https://gpu-box.example:11434
carta auth list                                             # origins only, never keys
carta auth remove qdrant --url https://gpu-box.example:6333
```

Keys never go in `.carta/config.yaml`. That file is usually committed, and in a cloned repository
someone else wrote it. They are stored in `~/.carta/credentials.json` (`$CARTA_HOME`), readable only
by you, and these rules apply:

- **A key belongs to one origin.** It is sent only when the configured URL is exactly the
  `scheme://host:port` you saved it for. A config that points elsewhere gets no key. The URL must be
  a bare origin: one with a path, a query or `user@` never gets a key.
- **No plain http to another host** unless you save the key with `--allow-http`, for example
  because the network is a VPN. `https://` and this machine (`localhost`, `127.0.0.1`, `::1`) need
  no flag.
- **Each project that uses a key needs your approval once** (see [Trusted servers](#trusted-servers)).
- If other users can read the file, Carta ignores it and says how to fix it.

For CI or containers, `CARTA_QDRANT_AUTH` and `CARTA_OLLAMA_AUTH` hold the origin and the key in one
value, and win over the file for that origin:

```bash
export CARTA_QDRANT_AUTH="https://gpu-box.example:6333 $QDRANT_KEY"
export CARTA_OLLAMA_AUTH="http://gpu-box.example:11434 $OLLAMA_TOKEN allow-http"
```

`carta doctor` says whether a saved key is sent and accepted, and reports a server that asks for a
key when none is saved.

## Verify

```bash
carta doctor
```

Phase 5 reports each endpoint as local or remote, with its round-trip time, and then checks:

- that Qdrant is reachable. A remote Qdrant is never "fixed" by starting a local Docker one.
- that the query host has the embedding model. Without it, search fails.
- that the ingest host has the embedding model (an error if missing), plus the OCR and vision
  models (a warning if missing). An unreachable ingest host is only a warning, because search
  keeps working without it.
- that the embedding model is the same build on both hosts.
- for a remote endpoint, whether one round trip uses more than a third of
  `proactive_recall.search_timeout_s` (a warning).

`carta hook explain "some prompt"` shows what the hook would do for one prompt, including any
backend it could not reach.

## When the remote host is away

Before doing any work, the recall hook opens one TCP connection to each **non-local** backend
(Qdrant and the query Ollama), in parallel, under `proactive_recall.connect_timeout_s`. If one
does not answer, for example because the VPN is down or the host is asleep, the hook prints one
line to stderr and lets the prompt through without recall:

```
carta-hook: Qdrant at http://gpu-box.example:6333 unreachable (connect timed out after 1s) — skipping recall (fail-open)
```

That costs at most `connect_timeout_s`, whatever the network does. A hung DNS lookup
is covered too. Local endpoints are not probed, because a local service that is down refuses the
connection at once. Set `connect_timeout_s: 0` to turn the probe off.

After a failed probe, the hook remembers that origin for `proactive_recall.down_cache_s` (default 60
seconds, at most 300, `0` = off) and skips recall at once, so only about one prompt a minute pays
for the probe. The memory is shared by every project on the machine, except that a project
with a longer `connect_timeout_s` than the probe that failed still probes for itself. It clears as
soon as the backend answers a later probe or another Carta command such as `carta search` or
`carta doctor`, so after reconnecting a VPN either of those brings recall back immediately.

The whole hook also has a hard ceiling. By default it is the sum of its budgets (connect, search,
judge, plus 4 s to shorten prompts over 500 characters) plus 1 s. Set
`proactive_recall.hook_timeout_s` to override it. If any step overruns its own timeout, the hook
still exits at that ceiling.

`carta embed` against an unreachable ingest host fails the same way it does when a local Ollama
is stopped. Run it again once the host is back.
