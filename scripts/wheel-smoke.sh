#!/usr/bin/env bash
# Install a built carta-cc wheel into a clean venv and smoke-test it offline (#185).
#
#   scripts/wheel-smoke.sh dist/carta_cc-*.whl
#
# Runs from a temp project with a minimal config and a throwaway HOME, so it never
# touches the real ~/.carta or ~/.claude. Qdrant/Ollama point at a closed port and
# Docker is made unreachable, so doctor reports them down instead of starting them.
set -euo pipefail

wheel="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

python3 -m venv "$work/venv"
"$work/venv/bin/python" -m pip install -q "$wheel"
bin="$work/venv/bin"

mkdir -p "$work/home" "$work/proj/.carta"
cd "$work/proj"
git init -q
cat > .carta/config.yaml <<'YAML'
project_name: wheel-smoke
qdrant_url: http://127.0.0.1:9
embed:
  ollama_url: http://127.0.0.1:9
YAML

export HOME="$work/home"
export DOCKER_HOST="unix://$work/no-docker.sock"

echo "== carta --help"
"$bin/carta" --help > /dev/null

echo "== carta doctor --no-probe --json"
# Non-zero exit is expected (backends are down); stdout must be one JSON document.
"$bin/carta" doctor --no-probe --json < /dev/null > "$work/doctor.json" || true
"$bin/python" - "$work/doctor.json" <<'PY'
import json, sys
doc = json.load(open(sys.argv[1]))
checks = {c["name"]: c["status"] for c in doc["checks"]}
assert checks.get("python_version") == "pass", checks
print(f"doctor: {len(checks)} checks, python_version pass")
PY

echo "== imports and packaged data"
"$bin/python" -I - <<'PY'
from pathlib import Path
import carta, carta.mcp.server, carta.hook.hook
from carta.hook.eval import eval_supersession
root = Path(carta.__file__).parent
for rel in ["hooks/carta-prompt-hook.sh", "skills/doc-search/SKILL.md",
            "eval/datasets/example.yaml"]:
    assert (root / rel).is_file(), rel
assert eval_supersession.CASES_PATH.is_file(), eval_supersession.CASES_PATH
print("imports and package data OK")
PY

echo "wheel smoke: OK"
