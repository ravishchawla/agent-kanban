"""MCP client glue: read .mcp.json, spawn each server as a subprocess over stdio,
expose tools to OpenAI-style chat completions, and dispatch tool calls back.

Lifecycle is per-task: an `McpHub` async-context-manager starts all servers,
the agent runs, then servers are torn down on exit.
"""

from __future__ import annotations

import json
import logging
import os
import re
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

log = logging.getLogger("agent-kanban.mcp")

MCP_CONFIG = Path(__file__).resolve().parent.parent / ".mcp.json"
ENV_VAR_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")


def _expand_env(value: str) -> str:
    return ENV_VAR_RE.sub(lambda m: os.environ.get(m.group(1), ""), value)


def load_mcp_servers() -> dict[str, dict]:
    if not MCP_CONFIG.exists():
        return {}
    try:
        return json.loads(MCP_CONFIG.read_text()).get("mcpServers", {}) or {}
    except json.JSONDecodeError as e:
        log.error("Bad .mcp.json: %s", e)
        return {}


def _sanitize_name(name: str) -> str:
    """OpenAI tool names must match ^[a-zA-Z0-9_-]{1,64}$."""
    return re.sub(r"[^a-zA-Z0-9_-]", "_", name)[:64]


class McpHub:
    """Spawn all MCP servers from .mcp.json and expose them as a tool surface."""

    def __init__(self) -> None:
        self.sessions: dict[str, ClientSession] = {}
        # tool_id -> (server_name, real_tool_name)
        self.tool_owner: dict[str, tuple[str, str]] = {}
        self._stack: AsyncExitStack | None = None

    async def __aenter__(self) -> "McpHub":
        self._stack = AsyncExitStack()
        await self._stack.__aenter__()

        for name, cfg in load_mcp_servers().items():
            try:
                env_overrides = {k: _expand_env(v) for k, v in (cfg.get("env") or {}).items()}
                # Bail early if a referenced key is empty — saves spawning a doomed npx.
                missing = [k for k, v in env_overrides.items() if not v]
                if missing:
                    log.warning("MCP server '%s' missing env: %s — skipping", name, missing)
                    continue

                params = StdioServerParameters(
                    command=cfg["command"],
                    args=cfg.get("args", []),
                    env={**os.environ, **env_overrides},
                )
                read, write = await self._stack.enter_async_context(stdio_client(params))
                session = await self._stack.enter_async_context(ClientSession(read, write))
                await session.initialize()
                self.sessions[name] = session
                log.info("MCP server '%s' started", name)
            except Exception as e:
                log.warning("Failed to start MCP server '%s': %s", name, e)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        assert self._stack is not None
        await self._stack.__aexit__(exc_type, exc, tb)

    async def list_openai_tools(self) -> list[dict]:
        """Build the `tools` array for an OpenAI-style chat completion call."""
        tools: list[dict] = []
        self.tool_owner.clear()
        for server_name, session in self.sessions.items():
            try:
                result = await session.list_tools()
            except Exception as e:
                log.warning("list_tools failed for %s: %s", server_name, e)
                continue
            for t in result.tools:
                tool_id = _sanitize_name(f"{server_name}__{t.name}")
                self.tool_owner[tool_id] = (server_name, t.name)
                tools.append({
                    "type": "function",
                    "function": {
                        "name": tool_id,
                        "description": (t.description or "")[:1024],
                        "parameters": t.inputSchema or {"type": "object", "properties": {}},
                    },
                })
        return tools

    async def call_tool(self, tool_id: str, arguments: dict[str, Any]) -> str:
        if tool_id not in self.tool_owner:
            return f"[error] unknown tool: {tool_id}"
        server_name, real_name = self.tool_owner[tool_id]
        session = self.sessions[server_name]
        try:
            result = await session.call_tool(real_name, arguments)
        except Exception as e:
            return f"[tool error] {e}"

        chunks: list[str] = []
        for c in (result.content or []):
            text = getattr(c, "text", None)
            if text is not None:
                chunks.append(text)
            else:
                chunks.append(str(c))
        out = "\n".join(chunks).strip()
        if result.isError:
            out = f"[tool reported error]\n{out}"
        return out or "(empty)"
