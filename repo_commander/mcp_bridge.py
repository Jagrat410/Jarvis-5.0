"""Approval-gated stdio MCP client using the official Python SDK."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from core.security_guard import validate_command_not_private
from repo_commander.sandbox import RepoSandbox, sandbox_for


def _parameters(
    sandbox: RepoSandbox,
    command: str,
    args: list[str],
    *,
    cdp_endpoint: str | None = None,
):
    try:
        from mcp import StdioServerParameters
    except ImportError as exc:
        raise RuntimeError("The official MCP Python SDK is not installed in this runtime.") from exc
    if not isinstance(command, str) or not command.strip():
        raise ValueError("MCP server command must be a non-empty executable name.")
    if not isinstance(args, list) or not all(isinstance(item, str) for item in args):
        raise ValueError("MCP server args must be a list of strings.")
    validate_command_not_private([command, *args])
    return StdioServerParameters(
        command=command,
        args=args,
        env=sandbox.isolated_environment(cdp_endpoint=cdp_endpoint),
        cwd=sandbox.output,
    )


async def _connect(
    command: str,
    args: list[str],
    sandbox: RepoSandbox,
    *,
    cdp_endpoint: str | None = None,
):
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    server = _parameters(sandbox, command, args, cdp_endpoint=cdp_endpoint)
    async with (
        stdio_client(server) as (read_stream, write_stream),
        ClientSession(read_stream, write_stream) as session,
    ):
        await session.initialize()
        yield session


async def list_tools_async(
    repo_name: str,
    command: str,
    args: list[str] | None = None,
    *,
    project_root: str | Path,
    confirmed: bool = False,
    cdp_endpoint: str | None = None,
) -> dict[str, Any]:
    if confirmed is not True:
        return {"status": "awaiting_confirmation", "confirmation_required": True}
    sandbox = sandbox_for(project_root, repo_name)
    sandbox.ensure_layout()
    async for session in _connect(
        command,
        args or [],
        sandbox,
        cdp_endpoint=cdp_endpoint,
    ):
        response = await session.list_tools()
        return {
            "status": "listed",
            "tools": [
                {
                    "name": item.name,
                    "description": item.description,
                    "inputSchema": item.inputSchema,
                }
                for item in response.tools
            ],
        }
    raise RuntimeError("MCP client session ended without returning tools.")


async def call_tool_async(
    repo_name: str,
    command: str,
    args: list[str] | None,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    project_root: str | Path,
    confirmed: bool = False,
    cdp_endpoint: str | None = None,
) -> dict[str, Any]:
    if confirmed is not True:
        return {"status": "awaiting_confirmation", "tool": tool_name, "result": None}
    if not isinstance(tool_name, str) or not tool_name.strip():
        raise ValueError("MCP tool_name must be non-empty.")
    if not isinstance(arguments, dict):
        raise TypeError("MCP tool arguments must be an object.")
    sandbox = sandbox_for(project_root, repo_name)
    sandbox.ensure_layout()
    async for session in _connect(
        command,
        args or [],
        sandbox,
        cdp_endpoint=cdp_endpoint,
    ):
        response = await session.call_tool(tool_name, arguments)
        content = []
        for item in response.content:
            if hasattr(item, "text"):
                content.append({"type": "text", "text": item.text})
            else:
                content.append({"type": type(item).__name__, "data": str(item)[:4000]})
        return {
            "status": "completed" if not response.isError else "failed",
            "tool": tool_name,
            "is_error": response.isError,
            "content": content,
        }
    raise RuntimeError("MCP client session ended without returning a tool result.")


def list_tools(*args, **kwargs) -> dict[str, Any]:
    return asyncio.run(list_tools_async(*args, **kwargs))


def call_tool(*args, **kwargs) -> dict[str, Any]:
    return asyncio.run(call_tool_async(*args, **kwargs))
