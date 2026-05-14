# agent-kanban

A self-hosted kanban board where the cards are actually executed by AI agents.
Drag a card to **In Progress** and the agent assigned to it gets dispatched
automatically — its output lands back on the card as a note.

![cols: todo / in-progress / done, with agent-assigned cards]

## What it does

- **Tasks as cards.** Standard kanban (todo → in-progress → done) with notes,
  categories, parent/child relationships, and a built-in wiki.
- **AI agents as assignees.** Each card has an assignee, which can be a
  human or an agent. Agent-assigned cards are auto-dispatched: the agent
  runs in a subprocess (CLI agents like Claude Code or Codex) or against a
  hosted endpoint (OpenAI-compatible models like a local Qwen on Ollama).
- **Epics that decompose.** A card marked `kind: epic` is sent first to a
  planner agent, which breaks it into 3–7 sub-stories on the board. When
  every sub-story finishes, a summarizer agent rolls them up into a final
  report on the epic's wiki page.
- **MCP tools per task.** Attach any MCP server (Brave, Firecrawl, Atlassian,
  Slack, your own…) to a card — the agent runs with those tools loaded.
  OAuth flows are handled in-app.
- **Cost-aware delegation.** Agents can spawn follow-up subtasks only to
  assignees listed in their `can_spawn_to:` field in `agents.yml`. Keeps a
  paid model from running up a bill by recursively delegating to itself
  (unless you want that — it's configurable).
- **Recurring tasks.** Define cron-style schedules that drop a fresh card
  onto the board on an interval.
- **Wiki built in.** Done tasks can render to markdown pages organized by
  category. Epics get a synthesis page. The wiki is itself exposed as an
  MCP server so agents can read prior work.

## Quick start

```bash
git clone <repo>
cd agent-kanban
cp .env.example .env                   # fill in any API keys you want available
cp agents.example.yml agents.yml       # then edit to match your local setup
./run.sh                               # creates .venv on first run, then starts the server
# open http://127.0.0.1:8770
```

Default port is **8770** (override with `PORT=9000 ./run.sh`).

## Configuring agents

Agents are defined in `agents.yml` at the repo root. Example:

```yaml
agents:
  claude-code:
    type: cli                    # cli | openai_compat | webhook | human
    tier: paid                   # label only — shown as a badge
    can_spawn_to: [qwen-local]   # agents this one may delegate to
    argv: ["claude", "-p", "{{PROMPT}}", "--permission-mode", "acceptEdits",
           "--output-format", "json"]
    default_model: "sonnet"
    timeout_seconds: 1800

  qwen-local:
    type: openai_compat
    tier: free
    can_spawn_to: [qwen-local]
    api_base: "https://your-ollama-host/v1"
    model: "qwen3.6:35b-192k"
    api_key_env: OLLAMA_API_KEY
```

The four agent types:

| type           | how it's invoked                                                        |
|----------------|-------------------------------------------------------------------------|
| `cli`          | subprocess; prompt passed via argv (`{{PROMPT}}` token is substituted)  |
| `openai_compat`| HTTP POST to `{api_base}/chat/completions`; supports MCP tool-calling   |
| `webhook`      | HTTP POST to a webhook URL set via env var                              |
| `human`        | not dispatched; the card just sits there for someone to work            |

`can_spawn_to` is the cost gate: an agent attempting to create a card
assigned to anything not in its list is rejected (the `human` assignee is
always allowed as an escape hatch for follow-ups needing review).

## Project layout

```
agent-kanban/
├── backend/
│   ├── main.py            FastAPI app: REST endpoints, frontend serving
│   ├── agents.py          Prompt building + per-type dispatch + subtask parser
│   ├── workers.py         Per-agent worker threads claiming in-progress tasks
│   ├── scheduler.py       APScheduler — cron jobs that spawn cards
│   ├── mcp_client.py      Spawns/calls MCP servers (stdio + remote)
│   ├── mcp_oauth.py       OAuth flow for MCP servers that need it
│   ├── wiki.py            Done-task → markdown page rendering
│   ├── wiki_mcp.py        Exposes the wiki as an MCP server
│   ├── local_tools_mcp.py Built-in MCP tools (task search, etc.)
│   ├── config.py          agents.yml loader + spawn-permission helpers
│   └── db.py              SQLite schema (Task, Note, CronJob, MCPServer)
├── frontend/              Vanilla JS SPA — no build step
│   ├── index.html
│   ├── app.js
│   └── style.css
├── data/                  SQLite DB lives here (gitignored)
├── logs/                  Per-task agent output (gitignored)
├── wiki/                  Rendered markdown pages (gitignored)
├── agents.yml             Agent registry (gitignored — local config)
└── run.sh                 Boot script
```

## How a task runs end-to-end

1. **Create a card** via the UI or `POST /api/tasks` with an `assignee`.
2. **Move it to "in progress"** (drag or PATCH the card). The status flip
   is what triggers dispatch.
3. **A worker thread** for that assignee (one per agent, count from
   `workers:` in `agents.yml`) claims the card.
4. **The dispatcher** in `backend/agents.py` builds a prompt that includes:
   the task's title/description, the agent's allowed spawn targets, the
   MCP servers/native tools attached to the task, and (for sub-stories)
   the parent epic's wiki page.
5. **The agent runs.** Its stdout / final message is saved as a note on
   the card. Any fenced ` ```subtasks-json ` block at the end is parsed
   and the listed subtasks are created (subject to the spawn allowlist).
6. **The card moves to `done`** on success, or `failed` on a non-zero
   exit / API error. Costs and token usage are recorded.

## API surface

A few highlights — full list is in `backend/main.py`:

- `GET  /api/tasks` — list cards
- `POST /api/tasks` — create card (gated by `created_by`'s `can_spawn_to`)
- `PATCH /api/tasks/{id}` — update status, assignee, model, etc.
- `POST /api/tasks/{id}/notes` — append a note
- `GET  /api/agents` — agent registry (drives UI dropdowns)
- `GET  /api/mcp-servers` / `POST` / `PATCH` — manage MCP servers
- `GET  /api/wiki/index` / `?path=…` — read the wiki
- `POST /api/crons` — schedule recurring cards

## Environment variables

Set in `.env` (sourced by `run.sh`):

```
BRAVE_API_KEY=         # for the brave-search MCP server
FIRECRAWL_API_KEY=     # for the firecrawl MCP server
OLLAMA_API_KEY=        # if your local LLM endpoint needs auth
WEBHOOK_URL=           # for the `personal` webhook agent
PORT=8770              # override server port
```

Any env var you export is also inherited by spawned CLI agents.
