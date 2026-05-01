#!/usr/bin/env bash
# Boots the agent-kanban server.
# First run will create a venv at .venv/ and install requirements.

set -euo pipefail
cd "$(dirname "$0")"

# Load .env (BRAVE_API_KEY, FIRECRAWL_API_KEY, etc) so spawned agents inherit them.
if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

PORT="${PORT:-8770}"

if [ ! -d .venv ]; then
  echo ">> creating venv"
  python3 -m venv .venv
  .venv/bin/pip install --upgrade pip >/dev/null
  .venv/bin/pip install -r requirements.txt
fi

# Make the API base available to subprocess agents that read it from env.
export AGENT_KANBAN_API_BASE="http://127.0.0.1:${PORT}"

echo ">> agent-kanban listening on http://127.0.0.1:${PORT}"
exec .venv/bin/uvicorn backend.main:app --host 127.0.0.1 --port "$PORT"
