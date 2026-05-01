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
from datetime import datetime
from pathlib import Path
from typing import Iterable

import asyncio

import httpx
from sqlalchemy.orm import Session

from . import config
from .db import Task, Note, get_session
from .mcp_client import McpHub

LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

API_BASE = os.environ.get("AGENT_KANBAN_API_BASE", "http://127.0.0.1:8765")

log = logging.getLogger("agent-kanban.agents")


SUBTASK_BLOCK_RE = re.compile(
    r"```(?:subtasks-json|json-subtasks)\s*(.+?)\s*```",
    re.DOTALL | re.IGNORECASE,
)


def _free_tier_agents() -> list[str]:
    return [n for n, a in config.agent_registry().items()
            if a.get("tier") == "free" and a.get("type") != "human"]


def build_prompt(task: Task) -> str:
    free_agents = _free_tier_agents()
    return f"""You are an autonomous agent picking up a task from a kanban board.

# Your task (id={task.id})
Title: {task.title}

Description:
{task.description or '(no description)'}

# How to record your work
You have shell/HTTP access. Our local API is at {API_BASE}.

When you finish, you MUST do one of the following:
  1. Print your final report to stdout. It will be saved as a note on the task.
  2. (Optional) POST your report as a note:
       curl -X POST {API_BASE}/api/tasks/{task.id}/notes \\
            -H 'Content-Type: application/json' \\
            -d '{{"author":"<your-agent-name>","body":"<report>"}}'

# Creating follow-up subtasks
If, while working, you identify follow-up work, you may create subtasks.
For cost-safety, agent-created subtasks may ONLY be assigned to one of these
free-tier agents: {", ".join(free_agents) or "(none configured)"}

Two ways to create a subtask:
  A) HTTP:
       curl -X POST {API_BASE}/api/tasks \\
            -H 'Content-Type: application/json' \\
            -d '{{"title":"...","description":"...","assignee":"qwen-local","created_by":"<your-agent-name>","parent_task_id":{task.id}}}'

  B) Print a fenced JSON block at the end of your output:
       ```subtasks-json
       [{{"title":"...","description":"...","assignee":"qwen-local"}}]
       ```

Now do the task. Be concise in your final report.
"""


# ---------- Subprocess CLI agent ----------

def _run_cli(agent_cfg: dict, prompt: str, task: Task) -> tuple[int, str, str]:
    argv_template: list[str] = agent_cfg["argv"]
    argv = [
        a.replace("{{PROMPT}}", prompt)
         .replace("{{TASK_ID}}", str(task.id))
         .replace("{{API_BASE}}", API_BASE)
        for a in argv_template
    ]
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
        return result.returncode, result.stdout, result.stderr
    except FileNotFoundError as e:
        return 127, "", f"Agent binary not found: {e}"
    except subprocess.TimeoutExpired as e:
        return 124, e.stdout or "", f"Agent timed out after {timeout}s"


# ---------- OpenAI-compatible chat agent (e.g. ollama, vLLM, hosted gateways) ----------

MAX_TOOL_ITERATIONS = 8


def _run_openai_compat(agent_name: str, agent_cfg: dict, prompt: str, task: Task) -> tuple[int, str, str]:
    api_base = agent_cfg.get("api_base", "").rstrip("/")
    model = agent_cfg.get("model", "")
    if not api_base or not model:
        return 2, "", f"Agent {agent_name} missing api_base or model"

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
    use_mcp = bool(agent_cfg.get("use_mcp"))

    log_path = LOG_DIR / f"task-{task.id}-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}.log"
    transcript: list[str] = [f"# url: {url}\n# model: {model}\n# use_mcp: {use_mcp}\n"]

    try:
        if use_mcp:
            content = asyncio.run(_chat_loop_with_mcp(
                url, headers, model, prompt, timeout, transcript))
        else:
            content = _chat_once(url, headers, model,
                                 [{"role": "user", "content": prompt}],
                                 None, timeout, transcript)
        log_path.write_text("\n".join(transcript))
        return 0, content, ""
    except _OpenAICompatError as e:
        log_path.write_text("\n".join(transcript) + f"\n## error\n{e}\n")
        return e.code, "", str(e)
    except Exception as e:
        log_path.write_text("\n".join(transcript) + f"\n## crash\n{e}\n")
        return 1, "", f"OpenAI-compat error: {e}"


class _OpenAICompatError(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code = code


def _chat_once(url: str, headers: dict, model: str, messages: list[dict],
               tools: list[dict] | None, timeout: int, transcript: list[str]) -> str:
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
    choices = data.get("choices") or []
    if not choices:
        raise _OpenAICompatError(1, f"no choices: {r.text[:1000]}")
    return choices[0].get("message", {}).get("content", "") or ""


async def _chat_loop_with_mcp(url: str, headers: dict, model: str, prompt: str,
                              timeout: int, transcript: list[str]) -> str:
    """Tool-using loop: spawn MCP servers, register their tools, let the model
    iterate tool calls, return the final assistant text."""
    async with McpHub() as hub:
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
                choices = data.get("choices") or []
                if not choices:
                    raise _OpenAICompatError(1, f"no choices: {r.text[:1000]}")
                msg = choices[0].get("message", {}) or {}

                tool_calls = msg.get("tool_calls") or []
                content = msg.get("content") or ""

                if not tool_calls:
                    return content

                # The assistant message itself must be appended verbatim.
                messages.append({
                    "role": "assistant",
                    "content": content,
                    "tool_calls": tool_calls,
                })

                # Execute each tool call and append its result.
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
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.get("id", ""),
                        "name": fn_name,
                        "content": result[:32000],
                    })

            raise _OpenAICompatError(1, f"hit MAX_TOOL_ITERATIONS={MAX_TOOL_ITERATIONS}")


# ---------- Webhook agent ----------

def _run_webhook(agent_name: str, agent_cfg: dict, prompt: str, task: Task) -> tuple[int, str, str]:
    url_env = agent_cfg.get("url_env")
    if not url_env:
        return 2, "", f"Agent {agent_name} has no url_env configured"
    url = os.environ.get(url_env)
    if not url:
        return 2, "", f"Env var {url_env} is unset; can't dispatch to {agent_name}"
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
        return 0, r.text, ""
    except Exception as e:
        return 1, "", f"Webhook error: {e}"


# ---------- Output parsing ----------

def _parse_subtasks(stdout: str) -> list[dict]:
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
            rc, stdout, stderr = _run_cli(agent_cfg, prompt, task)
        elif agent_cfg["type"] == "webhook":
            rc, stdout, stderr = _run_webhook(agent_name, agent_cfg, prompt, task)
        elif agent_cfg["type"] == "openai_compat":
            rc, stdout, stderr = _run_openai_compat(agent_name, agent_cfg, prompt, task)
        else:
            _fail(s, task, agent_name, f"Unsupported agent type: {agent_cfg['type']}")
            return

        # Re-fetch (the agent may have called the API and mutated the row).
        s.refresh(task)

        # Save stdout as a note (if non-empty)
        report = (stdout or "").strip()
        if report:
            s.add(Note(task_id=task.id, author=agent_name, body=report))
        if stderr and rc != 0:
            s.add(Note(task_id=task.id, author=f"{agent_name}:stderr",
                       body=stderr.strip()[:5000]))

        # Parse subtasks (fallback for agents that didn't POST them directly)
        for sub in _parse_subtasks(stdout):
            assignee = sub.get("assignee", "")
            if not config.agent_exists(assignee):
                s.add(Note(task_id=task.id, author="system",
                           body=f"Skipped subtask '{sub.get('title')}': "
                                f"unknown assignee '{assignee}'"))
                continue
            if not config.is_free_tier(assignee):
                s.add(Note(task_id=task.id, author="system",
                           body=f"Blocked subtask '{sub.get('title')}': "
                                f"assignee '{assignee}' is not free-tier "
                                f"(agents may only spawn free-tier work)"))
                continue
            s.add(Task(
                title=sub["title"][:500],
                description=sub.get("description", ""),
                assignee=assignee,
                created_by=agent_name,
                parent_task_id=task.id,
            ))

        # Final status
        if rc == 0:
            if task.status == "in_progress":
                task.status = "done"
                task.completed_at = datetime.utcnow()
        else:
            task.status = "failed"
            task.completed_at = datetime.utcnow()

        s.commit()
        log.info("Task %s finished with rc=%s status=%s", task_id, rc, task.status)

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


def _fail(s: Session, task: Task, agent_name: str, reason: str) -> None:
    log.error("Task %s failed: %s", task.id, reason)
    s.add(Note(task_id=task.id, author=f"{agent_name or 'system'}", body=reason))
    task.status = "failed"
    task.completed_at = datetime.utcnow()
    s.commit()


# ---------- Pickup helper for the scheduler ----------

def claim_pending_tasks() -> list[int]:
    """Move all eligible todo-tasks to in_progress and return their ids."""
    claimed: list[int] = []
    with get_session() as s:
        rows = s.query(Task).filter(Task.status == "todo").all()
        for t in rows:
            agent_cfg = config.agent_registry().get(t.assignee)
            if not agent_cfg:
                continue
            if agent_cfg.get("type") == "human":
                continue
            t.status = "in_progress"
            t.started_at = datetime.utcnow()
            claimed.append(t.id)
        s.commit()
    return claimed
