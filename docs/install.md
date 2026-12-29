# Installing Carta (carta-cc)

Carta is published on PyPI as **`carta-cc`**. The CLI command is **`carta`**.

Release history: see the repo **`CHANGELOG.md`**. After install, confirm with `carta --version`.

## Prerequisites

- **Python 3.11+**
- **pip** or **pipx** (recommended on macOS to avoid PEP 668 “externally managed environment” errors)

### Qdrant (vector store)

Carta stores embeddings in a local [Qdrant](https://qdrant.tech) vector database. Run it via Docker:

```bash
docker run -d \
  -p 6333:6333 \
  -v ~/.carta/qdrant_storage:/qdrant/storage \
  --name qdrant \
  qdrant/qdrant
```

- `-d` runs the container detached so it starts automatically with Docker.
- `-v ~/.carta/qdrant_storage:/qdrant/storage` persists your collections across container restarts and upgrades. Without this flag, all embedded documents are lost when the container stops.
- For TLS, resource limits, or upgrades, see the [Qdrant quickstart](https://qdrant.tech/documentation/quickstart/).

### Ollama (embeddings, vision, OCR)

Install Ollama from [ollama.ai/download](https://ollama.ai/download), then pull the models:

```bash
# Required — text embeddings (used by carta embed and carta search)
ollama pull nomic-embed-text

# Optional — only with proactive_recall.judge_backend: ollama.
# The recall hook's relevance judge is a local cross-encoder by default
# (Xenova/ms-marco-MiniLM-L-6-v2 through fastembed, which ships with carta-cc):
# no Ollama model needed. `carta doctor --fix` downloads and caches it.
ollama pull qwen3.5:0.8b

# Vision describer — used by carta embed for PDF pages with figures, tables, or images.
# Default is qwen3-vl:8b-instruct (requires Ollama >= 0.12.7). Override via embed.ollama_vision_model in .carta/config.yaml.
ollama pull qwen3-vl:8b-instruct

# OCR — text/table extraction from image-heavy PDF pages (default ocr_model: glm-ocr:latest).
ollama pull glm-ocr
```

### Verify

Once Qdrant and Ollama are running, confirm everything is detected:

```bash
carta doctor
```

All Phase 2 (Infrastructure) and Phase 3 (Models) checks should pass before running `carta init`.
Run inside a project after init, Phase 5 checks that project's own config: each endpoint
(local or remote, with its round trip), the recall hook and its judge, and the stale-scan judge,
on the host each model runs on.

To run Qdrant or the ingest models on another machine, see [split-host.md](split-host.md).

## Recommended: pipx

```bash
pipx install carta-cc
pipx ensurepath
```

Restart the terminal (or `source ~/.zshrc` / `source ~/.bashrc`) so `carta` is on `PATH`.

Verify:

```bash
which carta
carta --version
```

## Alternative: virtualenv

```bash
python3 -m venv ~/.venv/carta
~/.venv/carta/bin/pip install carta-cc
```

Add the venv `bin` directory to `PATH` so you can run `carta` without typing the full path every time:

```bash
# Add to ~/.zshrc or ~/.bashrc (adjust the venv path if yours differs)
export PATH="$HOME/.venv/carta/bin:$PATH"
```

Restart the shell or `source` the profile, then check `which carta`.

## pipx and extra pip options

pipx forwards arguments to pip with **`--pip-args` followed by a separate token** (not `=`):

```bash
pipx install carta-cc --pip-args "--no-cache-dir"
```

Wrong: `--pip-args=--no-cache-dir` (pipx may reject this).

## PlatformIO / wrong `carta` on PATH

Some environments ship another executable named `carta` (e.g. under **`.platformio`**). If `which carta` does not point to pipx (`~/.local/bin/carta`) or your venv, put the correct bin **first** in `PATH`:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

`carta init` prints a warning when it detects a mismatch.

## After install: smoke check

If `carta` is missing after a successful `pipx install`, try:

```bash
pipx reinstall carta-cc
which carta || echo "carta still missing — check pipx ensurepath and PATH"
```

## Using Carta without the Claude Code plugin

The `carta-cc` plugin (see the README quickstart) registers everything with Claude Code: the
skills, the `carta-mcp` server and the hooks (`hooks/hooks.json`: the recall hook on
`UserPromptSubmit`, the session-memory hooks on `Stop`, `SessionEnd` and `SessionStart`). With a
pip/pipx/uvx install alone, `carta init`:

- copies the skills into `~/.claude/skills` or the project's `.claude/skills`;
- copies the hook scripts into `.carta/hooks/` (git-ignored), but does **not** register them:
  init never writes `.claude/settings.json`;
- writes `.opencode.json` for OpenCode, but registers no MCP server with Claude Code.

To get the recall hook and the MCP tools without the plugin, register them yourself, e.g. in the
project's `.claude/settings.json`:

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {"hooks": [{"type": "command", "command": "\"$CLAUDE_PROJECT_DIR\"/.carta/hooks/carta-prompt-hook.sh"}]}
    ]
  }
}
```

and `claude mcp add carta -- carta-mcp` for the MCP server. `carta-stop-hook.sh` (on `Stop` and
`SessionEnd`) and `carta-session-start-hook.sh` (on `SessionStart`) are registered the same way if
you use session memory.

## Next step

In your project: `carta init` (see the main [README](../README.md) for behaviour and configuration).
