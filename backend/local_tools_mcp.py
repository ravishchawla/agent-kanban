"""Built-in MCP server that gives any agent a sandbox of local capabilities:
bash execution and file I/O. Attach this server to a task in Settings to
opt the agent into shell + filesystem access — never on by default.

Mounted at /mcp-local on the FastAPI app. Same X-API-KEY header as the
kanban-wiki MCP. Operations are constrained to a configurable workspace
root (default: the project root).
"""

import json
import logging
import os
import subprocess
from pathlib import Path

from mcp.server.fastmcp import FastMCP

log = logging.getLogger("agent-kanban.local-tools-mcp")

# Workspace root — read/write/exec all happen relative to here. Override with
# AGENT_KANBAN_WORKSPACE if you want to restrict further.
WORKSPACE = Path(os.environ.get(
    "AGENT_KANBAN_WORKSPACE",
    str(Path(__file__).resolve().parent.parent),
)).resolve()

# Caps to keep tool replies bounded.
MAX_BASH_OUTPUT_BYTES = 32_000
MAX_READ_BYTES = 200_000
DEFAULT_BASH_TIMEOUT = 60

mcp = FastMCP("local-tools", stateless_http=True)
mcp.settings.streamable_http_path = "/"


def _safe_path(rel_or_abs: str) -> Path:
    """Resolve a path and ensure it's inside WORKSPACE. Raises if it escapes."""
    p = (WORKSPACE / rel_or_abs).resolve() if not os.path.isabs(rel_or_abs) \
        else Path(rel_or_abs).resolve()
    try:
        p.relative_to(WORKSPACE)
    except ValueError:
        raise ValueError(f"Path escapes workspace: {p}")
    return p


@mcp.tool()
def bash(command: str, timeout_seconds: int = DEFAULT_BASH_TIMEOUT) -> str:
    """Run a shell command with `bash -lc`. Returns stdout + stderr + exit code.

    Args:
        command: Shell command. Runs with cwd set to the workspace root.
        timeout_seconds: Kill after this many seconds. Default 60, max 600.
    """
    if not command.strip():
        return json.dumps({"error": "empty command"})
    timeout = max(1, min(int(timeout_seconds), 600))
    try:
        res = subprocess.run(
            ["bash", "-lc", command],
            cwd=str(WORKSPACE),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        return json.dumps({
            "error": f"timed out after {timeout}s",
            "stdout": (e.stdout or "")[:MAX_BASH_OUTPUT_BYTES],
            "stderr": (e.stderr or "")[:MAX_BASH_OUTPUT_BYTES],
        })
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}"})
    return json.dumps({
        "exit_code": res.returncode,
        "stdout": res.stdout[:MAX_BASH_OUTPUT_BYTES],
        "stderr": res.stderr[:MAX_BASH_OUTPUT_BYTES],
        "stdout_truncated": len(res.stdout) > MAX_BASH_OUTPUT_BYTES,
        "stderr_truncated": len(res.stderr) > MAX_BASH_OUTPUT_BYTES,
    }, indent=2)


@mcp.tool()
def read_file(path: str, max_bytes: int = MAX_READ_BYTES) -> str:
    """Read a file. Path is relative to the workspace root or absolute (must
    still be inside the workspace).

    Args:
        path: File path.
        max_bytes: Cap on bytes read. Default 200000.
    """
    try:
        target = _safe_path(path)
    except ValueError as e:
        return json.dumps({"error": str(e)})
    if not target.is_file():
        return json.dumps({"error": f"not a file: {path}"})
    cap = max(1, min(int(max_bytes), MAX_READ_BYTES))
    try:
        data = target.read_bytes()[:cap]
        text = data.decode("utf-8", errors="replace")
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}"})
    return json.dumps({
        "path": str(target.relative_to(WORKSPACE)),
        "bytes": len(data),
        "truncated": target.stat().st_size > cap,
        "content": text,
    }, indent=2)


@mcp.tool()
def write_file(path: str, content: str, append: bool = False) -> str:
    """Write content to a file inside the workspace. Creates parent dirs.

    Args:
        path: File path (relative or absolute, must be inside the workspace).
        content: Bytes to write (UTF-8).
        append: If true, append rather than overwrite.
    """
    try:
        target = _safe_path(path)
    except ValueError as e:
        return json.dumps({"error": str(e)})
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if append else "w"
        with open(target, mode, encoding="utf-8") as f:
            f.write(content)
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}"})
    return json.dumps({
        "path": str(target.relative_to(WORKSPACE)),
        "bytes_written": len(content.encode("utf-8")),
        "appended": append,
    }, indent=2)


@mcp.tool()
def list_dir(path: str = ".", max_entries: int = 200) -> str:
    """List the contents of a directory inside the workspace.

    Args:
        path: Directory path. Default is the workspace root.
        max_entries: Cap on entries returned.
    """
    try:
        target = _safe_path(path)
    except ValueError as e:
        return json.dumps({"error": str(e)})
    if not target.is_dir():
        return json.dumps({"error": f"not a directory: {path}"})
    cap = max(1, min(int(max_entries), 1000))
    entries = []
    for child in sorted(target.iterdir()):
        try:
            st = child.stat()
            entries.append({
                "name": child.name,
                "type": "dir" if child.is_dir() else "file",
                "size": st.st_size if child.is_file() else None,
            })
        except Exception:
            continue
        if len(entries) >= cap:
            break
    return json.dumps({
        "path": str(target.relative_to(WORKSPACE)) or ".",
        "entries": entries,
        "count": len(entries),
    }, indent=2)


# The Starlette ASGI app exposing the MCP endpoint over Streamable HTTP.
mcp_asgi_app = mcp.streamable_http_app()
