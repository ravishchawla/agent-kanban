"""Agent dispatch: take a task, run the assigned agent, capture output, and
update the task with notes / subtasks / final status.

Each agent receives a prompt that explains the task and tells it how to
call back into our local API for adding notes and creating subtasks.
After the subprocess exits, we ALSO parse stdout for a fenced JSON block
of subtasks, as a fallback for agents that did not call the API directly.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable

import asyncio

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session


# Default per-token rates used when an openai_compat agent doesn't declare its
# own. Picked to be roughly small-model rates so costs don't underestimate
# wildly. Users can override per-agent in agents.yml.
DEFAULT_INPUT_RATE = 0.0000005    # $0.50 / 1M tokens
DEFAULT_OUTPUT_RATE = 0.0000015   # $1.50 / 1M tokens


@dataclass
class RunResult:
    rc: int
    stdout: str
    stderr: str
    cost_usd: float | None = None
    usage: dict = field(default_factory=dict)

from . import config
from .db import Task, Note, get_session
from .mcp_client import (
    McpHub, ServerConfig, RemoteServerConfig,
    load_static_mcp_configs, remote_config_from_db,
)

LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

API_BASE = os.environ.get("AGENT_KANBAN_API_BASE", "http://127.0.0.1:8765")

log = logging.getLogger("agent-kanban.agents")


SUBTASK_BLOCK_RE = re.compile(
    r"```(?:subtasks-json|json-subtasks)\s*(.+?)\s*```",
    re.DOTALL | re.IGNORECASE,
)


def _available_mcp_servers_summary() -> list[dict]:
    """Snapshot enabled MCP servers as a small dict the prompt can render."""
    from .db import MCPServer, get_session
    with get_session() as s:
        rows = s.query(MCPServer).filter(MCPServer.enabled == True).all()  # noqa: E712
        return [{"id": m.id, "name": m.name, "transport": m.transport,
                 "url": m.url} for m in rows]


def _native_tools_for(agent_names: list[str]) -> dict[str, list[dict]]:
    registry = config.agent_registry()
    out: dict[str, list[dict]] = {}
    for name in agent_names:
        cfg = registry.get(name) or {}
        if cfg.get("type") == "human":
            continue
        nt = cfg.get("native_tools") or []
        if nt:
            out[name] = nt
    return out


def build_prompt(task: Task) -> str:
    allowed_assignees = config.allowed_spawn_targets(task.assignee)
    mcp_servers = _available_mcp_servers_summary()
    native_per_agent = _native_tools_for(allowed_assignees)
    assignee_cfg = config.agent_registry().get(task.assignee, {})
    agent_type = assignee_cfg.get("type", "")
    has_shell = agent_type == "cli"

    mcp_lines = "\n".join(
        f"  - id={m['id']} name=\"{m['name']}\" ({m['transport']}, {m['url']})"
        for m in mcp_servers
    ) or "  (none configured)"

    native_lines = ""
    if native_per_agent:
        for agent_name, tools in native_per_agent.items():
            tool_ids = ", ".join(t.get("id", "") for t in tools)
            native_lines += f"  - {agent_name}: {tool_ids}\n"
    else:
        native_lines = "  (no allowed assignees have native tools)\n"

    # Epics dispatch in two phases:
    #   1. decompose — no children yet → break the work down.
    #   2. summarize — children all finished → synthesize a final report.
    if (task.kind or "task") == "epic":
        children = _epic_children_snapshot(task.id)
        terminal = {"done", "failed", "archived"}
        all_done = bool(children) and all(c["status"] in terminal for c in children)
        if all_done:
            return _build_epic_summarize_prompt(task, children)
        return _build_epic_prompt(task, allowed_assignees, mcp_lines, native_lines)

    # Sub-tasks of an epic get the epic's wiki page (or fields) prepended for context.
    epic_context = _epic_context_for_subtask(task)

    capabilities_block = (
        f"""# Your capabilities
You have shell access. Our local API is at {API_BASE}. You can use `curl`
or any other shell command.
"""
        if has_shell
        else """# Your capabilities
You can ONLY use the tools listed in the `tools` array of this request — i.e.
whatever MCP tools the user attached to this task. You CANNOT run shell
commands, fetch URLs directly, or make HTTP requests outside those tools.
If your task needs a capability that isn't in the tool list, do NOT pretend
to call `bash`, `curl`, `http`, or any other tool — they don't exist for you.
Instead, end your work with a fenced subtasks-json block creating a single
follow-up task assigned to `human` describing what's needed.
"""
    )

    record_block = (
        f"""# How to record your work
When you finish, you MUST do one of the following:
  1. Print your final report to stdout. It will be saved as a note on the task.
  2. (Optional) POST your report as a note:
       curl -X POST {API_BASE}/api/tasks/{task.id}/notes \\
            -H 'Content-Type: application/json' \\
            -d '{{"author":"<your-agent-name>","body":"<report>"}}'"""
        if has_shell
        else """# How to record your work
Print your final report as the assistant `content` of your last message.
That message is saved as the note on this task. (You don't have shell or
HTTP access, so just write the report; the system stores it.)"""
    )

    example_assignee = allowed_assignees[0] if allowed_assignees else "human"
    body = f"""You are an autonomous agent picking up a task from a kanban board.

# Your task (id={task.id})
Title: {task.title}

Description:
{task.description or '(no description)'}

# Tool-call protocol (read carefully)
Each turn, you produce EITHER a `tool_calls` field OR a final answer in
`content` — never both as your only signal of progress.

  - If you need to call a tool: populate the `tool_calls` field. Do NOT write
    sentences like "Let me search for X" or "Now I'll fetch Y" in `content`
    instead of calling the tool. Such sentences have NO effect — the tool
    runs only when `tool_calls` is set. If you say you'll do something, you
    must actually emit the tool call in the same turn.
  - Do NOT serialize a fake JSON tool-call into `content`. The runtime only
    reads the structured `tool_calls` field; pretend-calls in `content` are
    silently dropped.
  - If you have your final answer: write it in `content` with no `tool_calls`.
    The conversation ends there and `content` is saved as your report.

{capabilities_block.rstrip()}

{record_block}

# Creating follow-up subtasks
If, while working, you identify follow-up work, you may create subtasks.
Allowed assignees:
  - agents: {", ".join(allowed_assignees) or "(none configured)"}
  - the special assignee `human` — use this when a step requires manual action
    (write code, run a command, talk to a person). Human-assigned tasks land
    on the board for someone to pick up; they are NOT auto-dispatched.

You may (optionally) attach tools the subagent should have access to. Pick
ONLY tools relevant to the subtask — leave out tools that aren't needed.

Available MCP servers (refer to by `id`):
{mcp_lines}

Native tools available to each allowed assignee (refer to by `id`):
{native_lines.rstrip()}

Two ways to create a subtask:
  A) HTTP:
       curl -X POST {API_BASE}/api/tasks \\
            -H 'Content-Type: application/json' \\
            -d '{{"title":"...","description":"...","assignee":"{example_assignee}","created_by":"<your-agent-name>","parent_task_id":{task.id},"mcp_server_ids":[1],"native_tools":[]}}'

  B) Print a fenced JSON block at the end of your output. `mcp_server_ids`,
     `native_tools`, and `category` are all OPTIONAL — omit them or pass empty
     arrays if no tools are needed.
       ```subtasks-json
       [{{"title":"...","description":"...","assignee":"{example_assignee}","mcp_server_ids":[1],"native_tools":[]}}]
       ```

Now do the task. Be concise in your final report.
"""
    return epic_context + body


def _epic_context_for_subtask(task: Task) -> str:
    """If this task is a sub-story of an epic, prepend the epic's wiki page
    (or its title + description as a fallback) so the sub-agent has the
    bigger picture."""
    if not task.parent_task_id:
        return ""
    s = get_session()
    try:
        parent = s.get(Task, task.parent_task_id)
        if not parent or (parent.kind or "task") != "epic":
            return ""
        # Prefer the rendered wiki page if it exists — it includes the
        # decomposition reasoning + sibling sub-stories.
        epic_body = ""
        if parent.wiki_path:
            from .wiki import WIKI_DIR
            page = WIKI_DIR / parent.wiki_path
            if page.is_file():
                try:
                    epic_body = page.read_text(encoding="utf-8")
                except Exception:
                    epic_body = ""
        if not epic_body:
            epic_body = (
                f"# {parent.title}\n\n"
                f"{parent.description or '(no description)'}\n"
            )
        return (
            "# Parent epic context\n\n"
            "You are working on a sub-story of a larger epic. The full epic "
            "page is reproduced below for context — read it before starting "
            "so your work fits with the rest of the breakdown.\n\n"
            "---\n"
            f"{epic_body}\n"
            "---\n\n"
        )
    finally:
        s.close()


def _epic_children_snapshot(epic_id: int) -> list[dict]:
    """Return a list of dicts {id, title, status, last_note} for an epic's children."""
    s = get_session()
    try:
        from sqlalchemy import select as _select
        rows = list(s.execute(
            _select(Task).where(Task.parent_task_id == epic_id)
            .order_by(Task.id)
        ).scalars().all())
        out = []
        for c in rows:
            last = c.notes[-1].body if c.notes else ""
            out.append({
                "id": c.id,
                "title": c.title,
                "status": c.status,
                "assignee": c.assignee,
                "last_note": last,
            })
        return out
    finally:
        s.close()


def _build_epic_summarize_prompt(task: Task, children: list[dict]) -> str:
    sections: list[str] = []
    for c in children:
        marker = {
            "done": "✓",
            "failed": "✕",
            "archived": "·",
        }.get(c["status"], "?")
        body = (c["last_note"] or "(no report)").strip()
        sections.append(
            f"### {marker} #{c['id']} — {c['title']}\n"
            f"**Status:** {c['status']} · **Agent:** {c['assignee']}\n\n"
            f"{body}\n"
        )
    bundle = "\n".join(sections)
    return f"""You are an autonomous agent finishing an EPIC on a kanban board.

# Your epic (id={task.id})
Title: {task.title}

Description:
{task.description or '(no description)'}

# What's already happened
You broke this epic into {len(children)} sub-stor{"y" if len(children) == 1 else "ies"}.
They have all run. Their final reports are below.

{bundle}

# Your job now
Write a single concise final report for the epic, synthesizing what was done
across all the sub-stories. Highlight outcomes, notable findings, and any
sub-story that failed and why. This report becomes the epic's wiki page.

Print the report to stdout. Do NOT emit a subtasks-json block — the epic is
finished after this.
"""


def _build_epic_prompt(task: Task, allowed_assignees: list[str],
                        mcp_lines: str, native_lines: str) -> str:
    example_assignee = allowed_assignees[0] if allowed_assignees else "human"
    return f"""You are an autonomous PROJECT PLANNER picking up an EPIC from a kanban board.

# Your epic (id={task.id})
Title: {task.title}

Description:
{task.description or '(no description)'}

# Your job
Break this epic down into 3–7 self-contained sub-stories. Each sub-story
should be small enough that a single agent can complete it in one pass,
and together they should accomplish the epic. Order doesn't have to be
strict, but call out dependencies in the description if they exist.

Do NOT do the work yourself — your sole deliverable is the breakdown.

# How to record your breakdown
Print a brief explanation of how you split the epic, then emit a fenced
JSON block listing the sub-stories. Each item must include:
  - title: short, action-oriented title
  - description: detailed prompt for the agent who picks this up. Include
    enough context that they can succeed without asking clarifying questions.
  - assignee: must be one of: {", ".join(allowed_assignees) or "(none configured)"}

Optional fields per sub-story:
  - mcp_server_ids: list of MCP server ids the sub-story should have
  - native_tools: list of native tool ids
  - category: same form as the epic's category

Available MCP servers (refer to by `id`):
{mcp_lines}

Native tools available to each allowed assignee (refer to by `id`):
{native_lines.rstrip()}

Final output format (be precise — the parser is regex-driven):

```subtasks-json
[
  {{"title":"...","description":"...","assignee":"{example_assignee}"}},
  {{"title":"...","description":"...","assignee":"{example_assignee}","mcp_server_ids":[1]}}
]
```

Now break down the epic.
"""


# ---------- Subprocess CLI agent ----------

def _write_temp_mcp_config(task: Task) -> Path | None:
    """Write a per-task .mcp.json from the task's attached MCP servers.

    Returns the file path, or None if there are no remote servers to write.
    Format matches what `claude --mcp-config` expects (and the Claude Code
    workspace `.mcp.json`): a top-level `mcpServers` object, with each entry
    having `type` ("http"|"sse"), `url`, and optional `headers`.
    """
    if not task.mcp_servers:
        return None
    servers: dict = {}
    for m in task.mcp_servers:
        if not m.enabled:
            continue
        cfg = remote_config_from_db(m)
        servers[m.name] = {
            "type": cfg.transport,
            "url": cfg.url,
            "headers": cfg.headers,
        }
    if not servers:
        return None
    out_dir = LOG_DIR / "mcp-configs"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"task-{task.id}-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}.json"
    path.write_text(json.dumps({"mcpServers": servers}, indent=2))
    return path


def _native_tools_for_task(task: Task) -> list[str]:
    try:
        return list(json.loads(task.native_tools_json or "[]"))
    except json.JSONDecodeError:
        return []


def _run_cli(agent_cfg: dict, prompt: str, task: Task) -> RunResult:
    argv_template: list[str] = agent_cfg["argv"]
    argv = [
        a.replace("{{PROMPT}}", prompt)
         .replace("{{TASK_ID}}", str(task.id))
         .replace("{{API_BASE}}", API_BASE)
        for a in argv_template
    ]

    # If the agent supports --mcp-config (or similar) and the task has remote
    # MCP servers attached, write a temp config and append the flag.
    mcp_arg = agent_cfg.get("mcp_config_arg")
    if mcp_arg:
        cfg_path = _write_temp_mcp_config(task)
        if cfg_path:
            argv += [mcp_arg, str(cfg_path)]

    # Native tools — pass via the agent's allowed-tools flag (e.g. --allowedTools).
    native_tools = _native_tools_for_task(task)
    tools_arg = agent_cfg.get("allowed_tools_arg")
    if tools_arg and native_tools:
        argv += [tools_arg, " ".join(native_tools)]

    # Per-task model override (e.g. claude-code's haiku/sonnet/opus).
    model_arg = agent_cfg.get("model_arg")
    chosen_model = (task.model or agent_cfg.get("default_model") or "").strip()
    if model_arg and chosen_model:
        argv += [model_arg, chosen_model]

    timeout = int(agent_cfg.get("timeout_seconds", 1800))
    log.info("Dispatching task %s via CLI: %s", task.id, argv[0])

    log_path = LOG_DIR / f"task-{task.id}-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}.log"

    try:
        result = subprocess.run(
            argv,
            input=prompt,           # also pipe prompt on stdin for agents that read it there
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(Path(__file__).resolve().parent.parent),
        )
        log_path.write_text(
            f"# argv: {argv}\n# returncode: {result.returncode}\n"
            f"\n## stdout\n{result.stdout}\n\n## stderr\n{result.stderr}\n"
        )
        return _post_process_cli_output(
            agent_cfg, result.returncode, result.stdout, result.stderr,
        )
    except FileNotFoundError as e:
        return RunResult(127, "", f"Agent binary not found: {e}")
    except subprocess.TimeoutExpired as e:
        return RunResult(124, e.stdout or "", f"Agent timed out after {timeout}s")


def _post_process_cli_output(agent_cfg: dict, rc: int, stdout: str, stderr: str) -> RunResult:
    """Apply per-agent cost extraction. For Claude Code with --output-format json,
    parse the structured result, replace the report text with the assistant's
    final message, and capture cost + usage."""
    extractor = agent_cfg.get("cost_extractor")
    if extractor != "claude-code-json" or not stdout.strip():
        return RunResult(rc, stdout, stderr)
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        # Fall back to raw stdout — the user will at least see whatever the CLI emitted.
        return RunResult(rc, stdout, stderr)
    report = data.get("result") or stdout
    cost = data.get("total_cost_usd")
    usage = data.get("usage") or {}
    return RunResult(
        rc=rc, stdout=str(report), stderr=stderr,
        cost_usd=float(cost) if isinstance(cost, (int, float)) else None,
        usage=dict(usage) if isinstance(usage, dict) else {},
    )


# ---------- OpenAI-compatible chat agent (e.g. ollama, vLLM, hosted gateways) ----------

MAX_TOOL_ITERATIONS = 8


def _resolve_mcp_for_task(task: Task, agent_cfg: dict) -> list[ServerConfig]:
    """Resolve which MCP servers to expose for this task.

    Only the task's explicitly-attached MCPServer rows are used. If the user
    didn't attach any servers, the agent gets no MCP tools — by design, so a
    task can't accidentally inherit servers from a project-level config.
    """
    if not task.mcp_servers:
        return []
    # Refresh any near-expiry tokens before we copy headers off the rows.
    from .mcp_oauth import refresh_if_expired_by_id
    for m in task.mcp_servers:
        if m.enabled and m.oauth_refresh_token:
            refresh_if_expired_by_id(m.id)
    # Re-read to pick up refreshed tokens.
    from .db import get_session, MCPServer as _M
    with get_session() as s:
        ids = [m.id for m in task.mcp_servers if m.enabled]
        if not ids:
            return []
        rows = s.query(_M).filter(_M.id.in_(ids)).all()
        return [remote_config_from_db(r) for r in rows]


def _run_openai_compat(agent_name: str, agent_cfg: dict, prompt: str, task: Task) -> RunResult:
    api_base = agent_cfg.get("api_base", "").rstrip("/")
    # Per-task override > default_model > model.
    model = (task.model or agent_cfg.get("default_model")
             or agent_cfg.get("model", ""))
    if not api_base or not model:
        return RunResult(2, "", f"Agent {agent_name} missing api_base or model")

    # Strip LiteLLM-style provider prefix if present (e.g. "ollama_chat/qwen:7b" -> "qwen:7b")
    if "/" in model:
        prefix = model.split("/", 1)[0]
        if prefix in ("ollama", "ollama_chat", "openrouter"):
            model = model.split("/", 1)[1]

    headers = {"Content-Type": "application/json"}
    key_env = agent_cfg.get("api_key_env")
    if key_env:
        key = os.environ.get(key_env)
        if key:
            headers["Authorization"] = f"Bearer {key}"

    url = f"{api_base}/chat/completions"
    timeout = int(agent_cfg.get("timeout_seconds", 900))

    mcp_configs = _resolve_mcp_for_task(task, agent_cfg)

    log_path = LOG_DIR / f"task-{task.id}-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}.log"
    transcript: list[str] = [
        f"# url: {url}\n# model: {model}\n"
        f"# mcp servers: {[c.name for c in mcp_configs]}\n"
    ]
    # Aggregate token usage across all chat completions for this task.
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    try:
        if mcp_configs:
            content = asyncio.run(_chat_loop_with_mcp(
                url, headers, model, prompt, timeout, transcript, mcp_configs, usage_total))
        else:
            # No tools attached. Single-shot chat, but if the model returns a
            # premature stop (announcing intent or fake JSON tool-call), nudge
            # it once before accepting the content as final.
            messages = [{"role": "user", "content": prompt}]
            content = _chat_once(url, headers, model, messages, None,
                                 timeout, transcript, usage_total)
            if _looks_like_premature_stop(content):
                transcript.append(
                    f"\n## premature-stop (no-tools path) nudge: content={content!r}"
                )
                messages.append({"role": "assistant", "content": content})
                messages.append({
                    "role": "user",
                    "content": (
                        "You don't have any tools available for this task. "
                        "Either give your final answer directly in `content`, "
                        "or end with a fenced subtasks-json block creating a "
                        "follow-up task assigned to `human` describing what "
                        "external action is needed. Do NOT pretend to call "
                        "tools that don't exist."
                    ),
                })
                content = _chat_once(url, headers, model, messages, None,
                                     timeout, transcript, usage_total)
        log_path.write_text("\n".join(transcript))
        cost = _compute_openai_cost(agent_cfg, usage_total)
        return RunResult(0, content, "", cost_usd=cost, usage=usage_total)
    except _OpenAICompatError as e:
        log_path.write_text("\n".join(transcript) + f"\n## error\n{e}\n")
        return RunResult(e.code, "", str(e), usage=usage_total,
                         cost_usd=_compute_openai_cost(agent_cfg, usage_total))
    except Exception as e:
        log_path.write_text("\n".join(transcript) + f"\n## crash\n{e}\n")
        return RunResult(1, "", f"OpenAI-compat error: {e}", usage=usage_total,
                         cost_usd=_compute_openai_cost(agent_cfg, usage_total))


def _compute_openai_cost(agent_cfg: dict, usage: dict) -> float | None:
    """Estimate cost from aggregated token counts using per-agent rates with
    fallback defaults. Returns None if there are no tokens at all."""
    if not usage.get("total_tokens"):
        return None
    in_rate = float(agent_cfg.get("cost_per_input_token", DEFAULT_INPUT_RATE))
    out_rate = float(agent_cfg.get("cost_per_output_token", DEFAULT_OUTPUT_RATE))
    return (usage.get("prompt_tokens", 0) * in_rate
            + usage.get("completion_tokens", 0) * out_rate)


_PREMATURE_PATTERNS = re.compile(
    r"^\s*(now\s+)?(let\s+me|let's|i\s*'ll|i\s+will|next,?\s+i)"
    r"|^\s*(i'm\s+going\s+to|going\s+to|next:)",
    re.IGNORECASE,
)


def _looks_like_premature_stop(content: str) -> bool:
    """Return True when a model emitted a content message that's clearly not
    a final answer: announces future tool use, ends mid-thought, or stuffed
    a fake JSON tool-call into content instead of using the structured
    tool_calls field."""
    if not content:
        return False
    s = content.strip()
    # Fake serialized tool-call (Qwen pattern):
    #   '{"tool_calls":[{"name":"bash","arguments":{...}}]}'
    if s.startswith("{") and '"tool_calls"' in s and "}" in s:
        return True
    if len(s) > 200:
        return False
    if s.endswith(":"):
        return True
    if _PREMATURE_PATTERNS.search(s):
        return True
    return False


def _accumulate_usage(usage_total: dict, response_usage: dict | None) -> None:
    if not response_usage:
        return
    for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
        v = response_usage.get(k)
        if isinstance(v, int):
            usage_total[k] = usage_total.get(k, 0) + v


class _OpenAICompatError(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code = code


def _chat_once(url: str, headers: dict, model: str, messages: list[dict],
               tools: list[dict] | None, timeout: int, transcript: list[str],
               usage_total: dict) -> str:
    """Single non-tool-using chat completion. Returns the assistant text."""
    payload: dict = {"model": model, "messages": messages, "stream": False}
    if tools:
        payload["tools"] = tools
    transcript.append(f"\n## request\n{json.dumps(payload, default=str)[:4000]}")
    try:
        r = httpx.post(url, json=payload, headers=headers, timeout=timeout)
    except httpx.TimeoutException:
        raise _OpenAICompatError(124, f"chat call timed out after {timeout}s")
    transcript.append(f"\n## status {r.status_code}\n{r.text[:4000]}")
    if r.status_code >= 400:
        raise _OpenAICompatError(r.status_code, f"HTTP {r.status_code}: {r.text[:2000]}")
    data = r.json()
    _accumulate_usage(usage_total, data.get("usage"))
    choices = data.get("choices") or []
    if not choices:
        raise _OpenAICompatError(1, f"no choices: {r.text[:1000]}")
    return choices[0].get("message", {}).get("content", "") or ""


async def _chat_loop_with_mcp(url: str, headers: dict, model: str, prompt: str,
                              timeout: int, transcript: list[str],
                              mcp_configs: list[ServerConfig],
                              usage_total: dict) -> str:
    """Tool-using loop: spawn MCP servers, register their tools, let the model
    iterate tool calls, return the final assistant text."""
    async with McpHub(mcp_configs) as hub:
        tools = await hub.list_openai_tools()
        transcript.append(f"\n## mcp tools registered ({len(tools)})\n"
                          + "\n".join(f"- {t['function']['name']}" for t in tools))

        messages: list[dict] = [{"role": "user", "content": prompt}]

        async with httpx.AsyncClient(timeout=timeout) as client:
            for it in range(MAX_TOOL_ITERATIONS):
                payload: dict = {"model": model, "messages": messages, "stream": False}
                if tools:
                    payload["tools"] = tools
                transcript.append(f"\n## iter {it} request\n{json.dumps(payload, default=str)[:4000]}")
                r = await client.post(url, json=payload, headers=headers)
                transcript.append(f"\n## iter {it} status {r.status_code}\n{r.text[:4000]}")
                if r.status_code >= 400:
                    raise _OpenAICompatError(r.status_code, f"HTTP {r.status_code}: {r.text[:2000]}")

                data = r.json()
                _accumulate_usage(usage_total, data.get("usage"))
                choices = data.get("choices") or []
                if not choices:
                    raise _OpenAICompatError(1, f"no choices: {r.text[:1000]}")
                msg = choices[0].get("message", {}) or {}

                tool_calls = msg.get("tool_calls") or []
                content = msg.get("content") or ""

                if not tool_calls:
                    if _looks_like_premature_stop(content):
                        # Some smaller models (notably Qwen) sometimes write
                        # "Now let me search for X" in content and stop without
                        # actually emitting the tool call. Nudge them once.
                        transcript.append(
                            f"\n## premature-stop nudge: content={content!r}"
                        )
                        messages.append({"role": "assistant", "content": content})
                        messages.append({
                            "role": "user",
                            "content": (
                                "You said you would call a tool but the "
                                "`tool_calls` field was empty, so nothing ran. "
                                "Either emit the tool call now, or give your "
                                "final answer in `content` with no tool calls. "
                                "Do not announce intent without action."
                            ),
                        })
                        continue
                    return content

                # The assistant message itself must be appended verbatim.
                messages.append({
                    "role": "assistant",
                    "content": content,
                    "tool_calls": tool_calls,
                })

                # Execute each tool call and append its result.
                any_success = False
                for tc in tool_calls:
                    fn = tc.get("function") or {}
                    fn_name = fn.get("name", "")
                    raw_args = fn.get("arguments") or "{}"
                    try:
                        args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    except json.JSONDecodeError:
                        args = {}
                    transcript.append(f"\n## tool call: {fn_name}({raw_args[:500]})")
                    result = await hub.call_tool(fn_name, args)
                    transcript.append(f"\n## tool result ({len(result)} chars)\n{result[:2000]}")
                    if not result.startswith("[error]") and not result.startswith("[tool error]"):
                        any_success = True
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.get("id", ""),
                        "name": fn_name,
                        "content": result[:32000],
                    })

                # Spinning detector: when every tool call in the turn errored
                # (typical Qwen "hallucinated tool name" loop) AND the model
                # already emitted real content, accept the content as final.
                if not any_success and content.strip():
                    transcript.append(
                        f"\n## early-return: all {len(tool_calls)} tool call(s) "
                        f"errored, content present — returning content"
                    )
                    return content

            raise _OpenAICompatError(1, f"hit MAX_TOOL_ITERATIONS={MAX_TOOL_ITERATIONS}")


# ---------- Webhook agent ----------

def _run_webhook(agent_name: str, agent_cfg: dict, prompt: str, task: Task) -> RunResult:
    url_env = agent_cfg.get("url_env")
    if not url_env:
        return RunResult(2, "", f"Agent {agent_name} has no url_env configured")
    url = os.environ.get(url_env)
    if not url:
        return RunResult(2, "", f"Env var {url_env} is unset; can't dispatch to {agent_name}")
    timeout = int(agent_cfg.get("timeout_seconds", 600))
    payload = {
        "task_id": task.id,
        "title": task.title,
        "description": task.description,
        "prompt": prompt,
        "api_base": API_BASE,
    }
    try:
        r = httpx.post(url, json=payload, timeout=timeout)
        r.raise_for_status()
        return RunResult(0, r.text, "")
    except Exception as e:
        return RunResult(1, "", f"Webhook error: {e}")


# ---------- Output parsing ----------

def _parse_subtasks(stdout: str) -> list[dict]:
    """Pull fenced ```subtasks-json blocks out of agent stdout.

    Recognized fields per item: title, assignee (required); description,
    mcp_server_ids (list[int]), native_tools (list[str]), category (string)
    (all optional)."""
    out: list[dict] = []
    for m in SUBTASK_BLOCK_RE.finditer(stdout):
        try:
            data = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            continue
        for item in data:
            if isinstance(item, dict) and "title" in item and "assignee" in item:
                out.append(item)
    return out


# ---------- Main entry point ----------

def dispatch_task(task_id: int) -> None:
    """Run the assigned agent for a task. Called by the scheduler in a worker thread."""
    s = get_session()
    try:
        task = s.get(Task, task_id)
        if not task:
            log.warning("Task %s vanished before dispatch", task_id)
            return
        if task.status != "in_progress":
            log.info("Task %s no longer in_progress (status=%s); skipping",
                     task_id, task.status)
            return

        agent_name = task.assignee
        agent_cfg = config.agent_registry().get(agent_name)
        if not agent_cfg:
            _fail(s, task, agent_name, f"Unknown agent: {agent_name}")
            return
        if agent_cfg.get("type") == "human":
            log.info("Task %s is human-assigned; not auto-dispatching", task_id)
            # Roll back to todo so it doesn't sit in_progress forever.
            task.status = "todo"
            task.started_at = None
            s.commit()
            return

        prompt = build_prompt(task)

        if agent_cfg["type"] == "cli":
            run = _run_cli(agent_cfg, prompt, task)
        elif agent_cfg["type"] == "webhook":
            run = _run_webhook(agent_name, agent_cfg, prompt, task)
        elif agent_cfg["type"] == "openai_compat":
            run = _run_openai_compat(agent_name, agent_cfg, prompt, task)
        else:
            _fail(s, task, agent_name, f"Unsupported agent type: {agent_cfg['type']}")
            return

        rc, stdout, stderr = run.rc, run.stdout, run.stderr

        # Re-fetch (the agent may have called the API and mutated the row).
        s.refresh(task)

        # Persist cost & usage so the card can show them.
        if run.cost_usd is not None:
            task.cost_usd = run.cost_usd
        if run.usage:
            task.usage_json = json.dumps(run.usage)

        # Save stdout as a note (if non-empty)
        report = (stdout or "").strip()
        if report:
            s.add(Note(task_id=task.id, author=agent_name, body=report))
        if stderr and rc != 0:
            s.add(Note(task_id=task.id, author=f"{agent_name}:stderr",
                       body=stderr.strip()[:5000]))

        # Parse subtasks (fallback for agents that didn't POST them directly)
        from .db import MCPServer as _MCPServer
        for sub in _parse_subtasks(stdout):
            assignee = sub.get("assignee", "")
            if not config.agent_exists(assignee):
                s.add(Note(task_id=task.id, author="system",
                           body=f"Skipped subtask '{sub.get('title')}': "
                                f"unknown assignee '{assignee}'"))
                continue
            allowed = config.allowed_spawn_targets(agent_name)
            if assignee != "human" and assignee not in allowed:
                s.add(Note(task_id=task.id, author="system",
                           body=f"Blocked subtask '{sub.get('title')}': "
                                f"agent '{agent_name}' may not spawn to "
                                f"'{assignee}' (allowed: {', '.join(allowed) or 'none'})"))
                continue
            # Sub-stories of an epic inherit the epic's category so they sit in
            # the same wiki folder.
            sub_category = str(sub.get("category") or "").strip()
            if not sub_category and (task.kind or "task") == "epic":
                sub_category = task.category or ""
            new_t = Task(
                title=sub["title"][:500],
                description=sub.get("description", ""),
                assignee=assignee,
                created_by=agent_name,
                parent_task_id=task.id,
                category=sub_category,
            )
            # Native tools — keep only those declared by the target agent.
            requested_native = sub.get("native_tools") or []
            target_cfg = config.agent_registry().get(assignee, {})
            allowed_native_ids = {t.get("id") for t in (target_cfg.get("native_tools") or [])}
            kept_native = [t for t in requested_native
                           if isinstance(t, str) and t in allowed_native_ids]
            if kept_native:
                new_t.native_tools_json = json.dumps(kept_native)
            # MCP servers — resolve ids to enabled rows and silently drop the rest.
            requested_ids = sub.get("mcp_server_ids") or []
            if isinstance(requested_ids, list) and requested_ids:
                rows = s.query(_MCPServer).filter(
                    _MCPServer.id.in_([i for i in requested_ids if isinstance(i, int)]),
                    _MCPServer.enabled == True,  # noqa: E712
                ).all()
                if rows:
                    new_t.mcp_servers = list(rows)
            s.add(new_t)

        # Final status — epics that just decomposed stay in_progress until
        # all their children finish; a separate hook flips them back to todo
        # for the summarize pass.
        is_epic = (task.kind or "task") == "epic"
        epic_phase_decompose = False
        if rc == 0:
            if task.status == "in_progress":
                if is_epic:
                    s.flush()
                    children = list(s.execute(
                        select(Task).where(Task.parent_task_id == task.id)
                    ).scalars().all())
                    terminal = {"done", "failed", "archived"}
                    all_done = bool(children) and all(c.status in terminal for c in children)
                    if not children:
                        # Decomposition produced no children — treat as a normal task.
                        task.status = "done"
                        task.completed_at = datetime.utcnow()
                    elif all_done:
                        # We just ran the summarize phase.
                        task.status = "done"
                        task.completed_at = datetime.utcnow()
                    else:
                        # Decompose phase finished; wait on children.
                        epic_phase_decompose = True
                else:
                    task.status = "done"
                    task.completed_at = datetime.utcnow()
        else:
            task.status = "failed"
            task.completed_at = datetime.utcnow()

        s.commit()
        log.info("Task %s finished with rc=%s status=%s%s",
                 task_id, rc, task.status,
                 " (epic awaiting subtasks)" if epic_phase_decompose else "")

        # Wiki: write a markdown page only on terminal completion.
        if task.status == "done":
            try:
                from .wiki import write_task_page
                write_task_page(task_id)
            except Exception as e:
                log.warning("Wiki page write failed for task %s: %s", task_id, e)

        # If THIS task's parent is an epic that's been waiting, and THIS task's
        # completion makes all siblings terminal, unblock the epic so a worker
        # picks it up for the summarize phase.
        if task.status in ("done", "failed") and task.parent_task_id:
            _maybe_unblock_parent_epic(task.parent_task_id)

        # If THIS task failed, queue an automatic troubleshoot pass on Claude
        # Opus (skipped for tasks that themselves were spawned by this hook).
        if task.status == "failed":
            try:
                _spawn_troubleshoot_task(task_id)
            except Exception as e:
                log.warning("Could not spawn troubleshoot for %s: %s", task_id, e)

    except Exception as e:
        log.exception("Dispatch crashed for task %s", task_id)
        try:
            task = s.get(Task, task_id)
            if task:
                _fail(s, task, task.assignee, f"Dispatcher crashed: {e}")
        except Exception:
            pass
    finally:
        s.close()


TROUBLESHOOTER_AGENT = "claude-code"
TROUBLESHOOTER_MODEL = "opus"


def _spawn_troubleshoot_task(failed_task_id: int) -> None:
    """When a task fails, queue a Claude Opus task that reads the failure log
    and proposes a fix. Skips loops (won't troubleshoot a troubleshoot)."""
    s = get_session()
    try:
        ft = s.get(Task, failed_task_id)
        if not ft or ft.status != "failed":
            return
        if (ft.created_by or "") == "system:troubleshoot":
            return  # don't recursively troubleshoot the troubleshooter
        if not config.agent_exists(TROUBLESHOOTER_AGENT):
            log.info("No '%s' agent configured; skipping troubleshoot",
                     TROUBLESHOOTER_AGENT)
            return

        # Pull the latest dispatch log for the failed task (capped so the
        # description stays a manageable prompt).
        log_text = ""
        try:
            files = sorted(LOG_DIR.glob(f"task-{ft.id}-*.log"),
                           key=lambda p: p.stat().st_mtime, reverse=True)
            if files:
                raw = files[0].read_text(encoding="utf-8", errors="replace")
                log_text = raw[-30000:] if len(raw) > 30000 else raw
        except Exception as e:
            log.warning("Could not read log for failed task %s: %s", ft.id, e)

        # Last few notes (typically the agent's stderr / report).
        recent_notes = ft.notes[-6:] if ft.notes else []
        notes_block = "\n\n".join(
            f"**{n.author} · {n.created_at}**\n{n.body}"
            for n in recent_notes
        ) or "(none)"

        description = f"""# Original task that failed

- **Task id:** #{ft.id}
- **Title:** {ft.title}
- **Assignee:** `{ft.assignee}`{f" (model: `{ft.model}`)" if ft.model else ""}
- **Started:** {ft.started_at}
- **Completed (failed) at:** {ft.completed_at}

## Original prompt

{ft.description or "(no description)"}

## Recent notes on the failed task

{notes_block}

## Dispatch log (last 30 KB)

```
{log_text or "(no log captured)"}
```

# Your job

You are a debugging specialist. Read the failed task's prompt, recent notes,
and dispatch log carefully, then:

1. Diagnose the **root cause**. Be specific — distinguish between model
   reasoning errors, missing/wrong tools, prompt ambiguity, infrastructure
   issues, and bugs in this codebase.
2. Propose a **concrete fix**. If multiple options exist, pick the smallest
   one that addresses the root cause.
3. Create exactly **one** follow-up task assigned to `human` with the fix
   steps. Use the fenced subtasks-json block (assignee must be `"human"`).
   The human task's description should be a step-by-step playbook the
   reader can act on without re-deriving your reasoning.

Print your full diagnosis + fix proposal to stdout — that becomes the note
on this troubleshoot task. The human task should be a concise checklist,
not a re-statement of the analysis.
"""

        new_task = Task(
            title=f"Troubleshoot: {ft.title}"[:500],
            description=description,
            assignee=TROUBLESHOOTER_AGENT,
            model=TROUBLESHOOTER_MODEL,
            created_by="system:troubleshoot",
            parent_task_id=ft.id,
            status="todo",
            category=ft.category or "",
        )
        s.add(new_task)
        s.commit()
        log.info("Spawned troubleshoot task %s for failed task %s",
                 new_task.id, ft.id)
        try:
            from .workers import wake_all
            wake_all()
        except Exception:
            pass
    finally:
        s.close()


def _maybe_unblock_parent_epic(parent_task_id: int) -> None:
    """If parent is an epic that's been waiting (in_progress with no live worker)
    and all its children are now terminal, flip it back to todo so a worker
    picks it up for the summarize pass."""
    s = get_session()
    try:
        parent = s.get(Task, parent_task_id)
        if not parent:
            return
        if (parent.kind or "task") != "epic":
            return
        if parent.status != "in_progress":
            return
        siblings = list(s.execute(
            select(Task).where(Task.parent_task_id == parent.id)
        ).scalars().all())
        terminal = {"done", "failed", "archived"}
        if not siblings or not all(s_.status in terminal for s_ in siblings):
            return
        parent.status = "todo"
        parent.started_at = None
        s.commit()
        log.info("Epic %s unblocked: all %d sub-stor%s done — ready for summarize",
                 parent.id, len(siblings), "y" if len(siblings) == 1 else "ies")
        try:
            from .workers import wake_all
            wake_all()
        except Exception:
            pass
    finally:
        s.close()


def _fail(s: Session, task: Task, agent_name: str, reason: str) -> None:
    log.error("Task %s failed: %s", task.id, reason)
    s.add(Note(task_id=task.id, author=f"{agent_name or 'system'}", body=reason))
    task.status = "failed"
    task.completed_at = datetime.utcnow()
    tid = task.id
    s.commit()
    try:
        _spawn_troubleshoot_task(tid)
    except Exception as e:
        log.warning("Could not spawn troubleshoot for %s: %s", tid, e)


