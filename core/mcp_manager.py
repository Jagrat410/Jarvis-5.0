"""Configuration and client access for user-managed MCP servers."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import threading
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


_LOG = logging.getLogger(__name__)
_SCHEMA_TYPES = {
    "object": "OBJECT",
    "string": "STRING",
    "number": "NUMBER",
    "integer": "INTEGER",
    "boolean": "BOOLEAN",
    "array": "ARRAY",
}
_SCHEMA_KEYS = {
    "type", "properties", "required", "items", "description", "enum",
    "format", "nullable",
}
WEB_BUILDER_MCP_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "context7",
        "name": "Context7",
        "source_repo": "upstash/context7",
        "transport": "http",
        "url": "https://mcp.context7.com/mcp",
        "headers": {"Authorization": "Bearer ${CONTEXT7_API_KEY}"},
        "enabled": False,
    },
    {
        "id": "playwright-mcp",
        "name": "Playwright MCP",
        "source_repo": "microsoft/playwright-mcp",
        "transport": "stdio",
        "command": "npx",
        "args": [
            "-y",
            "@playwright/mcp@latest",
            "--cdp-endpoint=http://127.0.0.1:9222",
        ],
        "enabled": True,
    },
    {
        "id": "chrome-devtools-mcp",
        "name": "Chrome DevTools MCP",
        "source_repo": "ChromeDevTools/chrome-devtools-mcp",
        "transport": "stdio",
        "command": "npx",
        "args": ["-y", "chrome-devtools-mcp@latest", "--no-usage-statistics"],
        "env": {"CHROME_DEVTOOLS_MCP_NO_UPDATE_CHECKS": "1"},
        "enabled": True,
    },
    {
        "id": "github-mcp",
        "name": "GitHub MCP",
        "source_repo": "github/github-mcp-server",
        "transport": "http",
        "url": "https://api.githubcopilot.com/mcp/readonly",
        "headers": {"Authorization": "Bearer ${GITHUB_PERSONAL_ACCESS_TOKEN}"},
        "enabled": False,
    },
    {
        "id": "supabase-mcp",
        "name": "Supabase MCP",
        "source_repo": "supabase/mcp",
        "transport": "http",
        "url": "https://mcp.supabase.com/mcp?read_only=true",
        "headers": {"Authorization": "Bearer ${SUPABASE_ACCESS_TOKEN}"},
        "enabled": False,
    },
    {
        "id": "vercel-mcp",
        "name": "Vercel MCP",
        "source_repo": "vercel/vercel-mcp-overview",
        "transport": "http",
        "url": "https://mcp.vercel.com",
        "headers": {"Authorization": "Bearer ${VERCEL_TOKEN}"},
        "enabled": False,
    },
    {
        "id": "cloudflare-mcp",
        "name": "Cloudflare MCP",
        "source_repo": "cloudflare/mcp",
        "transport": "http",
        "url": "https://mcp.cloudflare.com/mcp",
        "headers": {"Authorization": "Bearer ${CLOUDFLARE_API_TOKEN}"},
        "enabled": False,
    },
)
_ENV_PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _run_coro_sync(coro):
    """Run a coroutine synchronously, using a worker loop if this thread is busy."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    outcome: dict[str, Any] = {}

    def run_in_worker() -> None:
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            outcome["result"] = loop.run_until_complete(coro)
        except BaseException as exc:
            outcome["exception"] = exc
        finally:
            loop.close()
            asyncio.set_event_loop(None)

    worker = threading.Thread(
        target=run_in_worker,
        name="mcp-async-runner",
        daemon=True,
    )
    worker.start()
    worker.join()
    if "exception" in outcome:
        raise outcome["exception"]
    return outcome.get("result")


class MCPManagerError(RuntimeError):
    """Raised when an MCP tool call cannot be completed."""


class MCPManager:
    """Persist MCP client configuration and expose discovered external tools.

    This module connects to external servers; it does not host FastMCP or launch
    the v1 FastMCP fixtures used by some tests. The supported project dependency
    is pinned in requirements.txt as ``mcp>=1.10,<2``; an installed 2.x SDK is
    an environment mismatch, not something this client silently shims.
    """

    def __init__(
        self,
        config_path: str | Path,
        *,
        sdk_runner: Any = None,
        timeout: float = 8.0,
        on_change: Any = None,
    ) -> None:
        self.config_path = Path(config_path)
        self._sdk_runner = sdk_runner or self._run_sdk
        self._timeout = max(0.1, float(timeout))
        self._on_change = on_change
        self._lock = threading.RLock()
        self._tool_cache: dict[str, list[dict[str, Any]]] = {}
        self._tool_index: dict[str, tuple[str, str]] = {}
        self._errors: dict[str, str] = {}
        self._connected_servers: set[str] = set()

    def _read_config(self) -> dict[str, Any]:
        if not self.config_path.exists():
            return {"servers": {}}
        try:
            config = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise MCPManagerError(
                f"Could not read MCP configuration: {type(exc).__name__}: {exc}"
            ) from exc
        if not isinstance(config, dict) or not isinstance(config.get("servers"), dict):
            raise MCPManagerError("MCP configuration must contain a servers object.")
        return config

    def seed_web_builder_mcp_presets(self) -> list[str]:
        """Add missing starter servers without overwriting existing user settings."""
        with self._lock:
            config = self._read_config()
            servers = config["servers"]
            added = []
            for preset in WEB_BUILDER_MCP_PRESETS:
                server_id = preset["id"]
                if server_id in servers:
                    if server_id == "playwright-mcp":
                        existing_args = servers[server_id].get("args")
                        cdp_argument = "--cdp-endpoint=http://127.0.0.1:9222"
                        if isinstance(existing_args, list) and cdp_argument not in existing_args:
                            servers[server_id]["args"] = [*existing_args, cdp_argument]
                            added.append(server_id)
                    continue
                servers[server_id] = dict(preset)
                added.append(server_id)
            if added:
                self._write_config(config)
                self._tool_cache.clear()
                self._tool_index.clear()
        if added:
            self._notify_change()
        return added

    def _write_config(self, config: dict[str, Any]) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.config_path.with_suffix(self.config_path.suffix + ".tmp")
        try:
            temporary.write_text(
                json.dumps(config, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            temporary.replace(self.config_path)
        except OSError as exc:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise MCPManagerError(
                f"Could not save MCP configuration: {type(exc).__name__}: {exc}"
            ) from exc

    def list_servers(self) -> list[dict[str, Any]]:
        """Return normalized entries without rewriting legacy config."""
        servers = self._read_config()["servers"]
        result = []
        for key, raw in servers.items():
            if not isinstance(raw, dict):
                continue
            entry = dict(raw)
            entry.setdefault("id", str(key))
            entry.setdefault("name", str(key))
            entry.setdefault("enabled", True)
            result.append(entry)
        return result

    def add_server(
        self,
        *,
        name: str,
        transport: str,
        command: str | None = None,
        args: list[str] | None = None,
        url: str | None = None,
        env: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        enabled: bool = True,
        server_id: str | None = None,
    ) -> dict[str, Any]:
        name = str(name).strip()
        transport = str(transport).strip().lower()
        if not name:
            raise ValueError("MCP server name is required.")
        if transport not in {"stdio", "http"}:
            raise ValueError("MCP transport must be 'stdio' or 'http'.")

        entry: dict[str, Any] = {
            "id": server_id or uuid.uuid4().hex,
            "name": name,
            "transport": transport,
            "enabled": bool(enabled),
        }
        if transport == "stdio":
            command = str(command or "").strip()
            if not command:
                raise ValueError("A command is required for stdio MCP servers.")
            if args is None:
                args = []
            if not isinstance(args, list) or any(
                not isinstance(arg, str) for arg in args
            ):
                raise ValueError("MCP command arguments must be a list of strings.")
            entry.update(command=command, args=list(args))
            if env is not None:
                if not isinstance(env, dict) or any(
                    not isinstance(key, str) or not isinstance(value, str)
                    for key, value in env.items()
                ):
                    raise ValueError("MCP environment values must be string mappings.")
                entry["env"] = dict(env)
        else:
            url = str(url or "").strip()
            parsed = urlparse(url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("HTTP MCP servers require an http(s) URL.")
            entry["url"] = url
            if headers is not None:
                if not isinstance(headers, dict) or any(
                    not isinstance(key, str) or not isinstance(value, str)
                    for key, value in headers.items()
                ):
                    raise ValueError("HTTP MCP headers must be string mappings.")
                entry["headers"] = dict(headers)

        with self._lock:
            config = self._read_config()
            servers = config["servers"]
            if any(
                isinstance(existing, dict)
                and str(existing.get("name", key)).casefold() == name.casefold()
                for key, existing in servers.items()
            ):
                raise ValueError(f"An MCP server named '{name}' already exists.")
            key = entry["id"]
            if key in servers:
                raise ValueError("MCP server id already exists.")
            servers[key] = entry
            self._write_config(config)
            self._tool_cache.pop(key, None)
            self._errors.pop(key, None)
        self._notify_change()
        return dict(entry)

    def remove_server(self, server_id: str) -> None:
        """Remove by stable id or legacy config key and persist immediately."""
        server_id = str(server_id)
        with self._lock:
            config = self._read_config()
            servers = config["servers"]
            key = next(
                (
                    current_key
                    for current_key, entry in servers.items()
                    if current_key == server_id
                    or (
                        isinstance(entry, dict)
                        and str(entry.get("id", current_key)) == server_id
                    )
                ),
                None,
            )
            if key is None:
                raise KeyError(f"Unknown MCP server id: {server_id}")
            del servers[key]
            self._write_config(config)
            self._tool_cache.pop(server_id, None)
            self._errors.pop(server_id, None)
            self._tool_index = {
                name: binding for name, binding in self._tool_index.items()
                if binding[0] != server_id and binding[0] != key
            }
        self._notify_change()

    def set_server_enabled(self, server_id: str, enabled: bool) -> dict[str, Any]:
        """Persist a server's enabled state and prevent disabled calls."""
        server_id = str(server_id)
        if not isinstance(enabled, bool):
            raise ValueError("MCP enabled state must be a boolean.")
        with self._lock:
            config = self._read_config()
            servers = config["servers"]
            key = next(
                (
                    current_key
                    for current_key, entry in servers.items()
                    if current_key == server_id
                    or (
                        isinstance(entry, dict)
                        and str(entry.get("id", current_key)) == server_id
                    )
                ),
                None,
            )
            if key is None:
                raise KeyError(f"Unknown MCP server id: {server_id}")
            entry = servers[key]
            entry["enabled"] = enabled
            self._write_config(config)
            if not enabled:
                self._connected_servers.discard(str(entry.get("id", key)))
                self._tool_index = {
                    name: binding for name, binding in self._tool_index.items()
                    if binding[0] != server_id and binding[0] != key
                }
        self._notify_change()
        return dict(entry)

    def refresh_server(self, server_id: str) -> dict[str, Any]:
        """Handshake and list tools for one enabled server, recording its status."""
        server = next(
            (entry for entry in self.list_servers() if entry["id"] == str(server_id)),
            None,
        )
        if server is None:
            raise KeyError(f"Unknown MCP server id: {server_id}")
        server_id = str(server["id"])
        if server.get("enabled") is not True:
            self._connected_servers.discard(server_id)
            return {"server_id": server_id, "status": "disabled", "tool_count": 0}
        missing_env = self._missing_environment(server)
        if missing_env:
            message = "Missing environment variable(s): " + ", ".join(missing_env)
            self._errors[server_id] = message
            self._connected_servers.discard(server_id)
            raise MCPManagerError(message)
        try:
            tools = self._sdk_runner(server, "list", timeout=self._timeout)
            if not isinstance(tools, list):
                raise MCPManagerError("MCP server returned an invalid tool list.")
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            self._errors[server_id] = message
            self._connected_servers.discard(server_id)
            _LOG.warning(
                "MCP discovery failed for %s: %s",
                server.get("name", server_id),
                message,
            )
            raise MCPManagerError(message) from exc
        self._tool_cache[server_id] = tools
        self._errors.pop(server_id, None)
        self._connected_servers.add(server_id)
        return {
            "server_id": server_id,
            "status": "connected",
            "tool_count": len(tools),
        }

    def refresh_enabled_servers(self) -> list[dict[str, Any]]:
        """Refresh all enabled servers and return per-server status diagnostics."""
        results = []
        for server in self.list_servers():
            if server.get("enabled") is not True or self._legacy_crypto_server(server):
                continue
            try:
                results.append(self.refresh_server(str(server["id"])))
            except Exception as exc:
                results.append({
                    "server_id": str(server["id"]),
                    "status": "error",
                    "error": str(exc),
                })
        return results

    def connection_status(self, server_id: str) -> str:
        server_id = str(server_id)
        if server_id in self._errors:
            return "error"
        if server_id in self._connected_servers:
            return "connected"
        return "disconnected"

    def _notify_change(self) -> None:
        if self._on_change is None:
            return
        try:
            self._on_change()
        except Exception:
            _LOG.exception("MCP configuration change callback failed.")

    def set_change_callback(self, callback: Any) -> None:
        """Set a callback after dependent config consumers have initialized."""
        self._on_change = callback

    @staticmethod
    def _tool_name(server_id: str, tool_name: str) -> str:
        def slug(value: str) -> str:
            return re.sub(r"[^A-Za-z0-9_]", "_", value).strip("_").lower() or "tool"

        return f"mcp_{slug(server_id)[:20]}_{slug(tool_name)[:35]}"

    @staticmethod
    def _gemini_schema(value: Any) -> Any:
        if isinstance(value, list):
            return [MCPManager._gemini_schema(item) for item in value]
        if not isinstance(value, dict):
            return value
        converted = {}
        for key, item in value.items():
            if key not in _SCHEMA_KEYS:
                continue
            if key == "type" and isinstance(item, str):
                converted[key] = _SCHEMA_TYPES.get(item.lower(), item.upper())
            elif key == "properties" and isinstance(item, dict):
                converted[key] = {
                    str(name): MCPManager._gemini_schema(schema)
                    for name, schema in item.items()
                }
            else:
                converted[key] = MCPManager._gemini_schema(item)
        return converted

    @staticmethod
    def _legacy_crypto_server(server: dict[str, Any]) -> bool:
        # These entries are already exposed through CryptoMCPBridge's static,
        # read-only bindings; do not duplicate or bypass that allowlist.
        return isinstance(server.get("allowed_tools"), list)

    @staticmethod
    def _missing_environment(server: dict[str, Any]) -> list[str]:
        missing = set()

        def inspect(value: Any) -> None:
            if isinstance(value, str):
                missing.update(
                    variable
                    for variable in _ENV_PLACEHOLDER.findall(value)
                    if variable not in os.environ
                )
            elif isinstance(value, dict):
                for nested in value.values():
                    inspect(nested)
            elif isinstance(value, list):
                for nested in value:
                    inspect(nested)

        inspect(server.get("args", []))
        inspect(server.get("env", {}))
        inspect(server.get("headers", {}))
        inspect(server.get("url", ""))
        inspect(server.get("command", ""))
        return sorted(missing)

    def get_tool_declarations(
        self, reserved_names: set[str] | None = None
    ) -> list[dict[str, Any]]:
        """Discover eligible enabled servers and return model tool declarations."""
        reserved = set(reserved_names or ())
        declarations: list[dict[str, Any]] = []
        self._tool_index = {}
        for server in self.list_servers():
            server_id = str(server["id"])
            if server.get("enabled") is not True or self._legacy_crypto_server(server):
                continue
            missing_env = self._missing_environment(server)
            if missing_env:
                self._errors[server_id] = (
                    "Missing environment variable(s): " + ", ".join(missing_env)
                )
                continue
            tools = self._tool_cache.get(server_id)
            if tools is None:
                try:
                    self.refresh_server(server_id)
                    tools = self._tool_cache[server_id]
                except Exception as exc:
                    self._errors[server_id] = (
                        str(exc) if isinstance(exc, MCPManagerError)
                        else f"{type(exc).__name__}: {exc}"
                    )
                    _LOG.warning(
                        "MCP discovery failed for %s: %s",
                        server.get("name", server_id),
                        self._errors[server_id],
                    )
                    continue
            for tool in tools:
                if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
                    continue
                remote_name = tool["name"]
                function_name = self._tool_name(server_id, remote_name)
                if function_name in reserved or function_name in self._tool_index:
                    continue
                schema = tool.get("inputSchema")
                if not isinstance(schema, dict):
                    schema = {"type": "object", "properties": {}}
                schema = self._gemini_schema(schema)
                if schema.get("type") != "OBJECT":
                    schema = {"type": "OBJECT", "properties": {}}
                description = str(tool.get("description") or f"MCP tool {remote_name}")
                declarations.append({
                    "name": function_name,
                    "description": f"{server.get('name', server_id)} MCP tool: {description}",
                    "parameters": schema,
                })
                self._tool_index[function_name] = (server_id, remote_name)
        return declarations

    def has_tool(self, name: str) -> bool:
        return name in self._tool_index

    def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        if not isinstance(arguments, dict):
            raise ValueError("MCP tool arguments must be an object.")
        binding = self._tool_index.get(name)
        if binding is None:
            raise MCPManagerError(f"MCP tool '{name}' has not been discovered.")
        server_id, remote_name = binding
        server = next(
            (entry for entry in self.list_servers() if entry["id"] == server_id),
            None,
        )
        if server is None or server.get("enabled") is not True:
            raise MCPManagerError("MCP server is missing or disabled.")
        try:
            result = self._sdk_runner(
                server,
                "call",
                tool_name=remote_name,
                arguments=arguments,
                timeout=self._timeout,
            )
        except Exception as exc:
            self._errors[server_id] = f"{type(exc).__name__}: {exc}"
            raise MCPManagerError(
                f"MCP tool call failed for {server.get('name', server_id)}: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        self._errors.pop(server_id, None)
        if isinstance(result, str):
            return result
        if isinstance(result, dict):
            content = result.get("content")
            if isinstance(content, list):
                texts = [
                    item.get("text", "")
                    for item in content
                    if isinstance(item, dict) and item.get("type") == "text"
                ]
                if texts:
                    return "\n".join(str(text) for text in texts)
            return json.dumps(result, ensure_ascii=False, default=str)
        return str(result)

    def diagnostics(self) -> dict[str, str]:
        return dict(self._errors)

    def close(self) -> None:
        """Clear cached tool metadata; SDK sessions are scoped to each operation."""
        self._tool_cache.clear()
        self._tool_index.clear()
        self._connected_servers.clear()

    @staticmethod
    def _prepare_stdio_command(
        command: str,
        args: list[str],
        *,
        windows: bool | None = None,
    ) -> tuple[str, list[str]]:
        """Launch Windows npx through Node directly instead of a .cmd shim."""
        is_windows = os.name == "nt" if windows is None else windows
        if not is_windows or Path(command).name.casefold() not in {"npx", "npx.cmd"}:
            return command, args
        npx_path = shutil.which(command)
        node_path = shutil.which("node")
        if not npx_path or not node_path:
            raise MCPManagerError(
                "Windows npx MCP servers require both npx and node on PATH."
            )
        npx_cli = Path(npx_path).parent / "node_modules" / "npm" / "bin" / "npx-cli.js"
        if not npx_cli.is_file():
            raise MCPManagerError(
                f"Could not locate npm's npx-cli.js beside {npx_path}."
            )
        return node_path, [str(npx_cli), *args]

    @staticmethod
    def _run_sdk(
        server: dict[str, Any],
        operation: str,
        *,
        timeout: float,
        tool_name: str | None = None,
        arguments: dict[str, Any] | None = None,
    ) -> Any:
        """Use the official MCP SDK; imported lazily so absent SDK is explicit."""
        try:
            import httpx
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
            from mcp.client.streamable_http import streamable_http_client
        except ImportError as exc:
            raise MCPManagerError(
                "MCP Python SDK is unavailable; install the 'mcp' package."
            ) from exc

        def resolve_placeholders(value: str) -> str:
            missing = []

            def replace(match):
                variable = match.group(1)
                resolved = os.environ.get(variable)
                if resolved is None:
                    missing.append(variable)
                    return match.group(0)
                return resolved

            resolved = _ENV_PLACEHOLDER.sub(replace, value)
            if missing:
                raise MCPManagerError(
                    "Missing environment variable(s): "
                    + ", ".join(sorted(set(missing)))
                )
            return resolved

        async def run() -> Any:
            async def use_session(read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    if operation == "list":
                        response = await session.list_tools()
                        return [
                            {
                                "name": tool.name,
                                "description": tool.description,
                                "inputSchema": tool.inputSchema,
                            }
                            for tool in response.tools
                        ]
                    if operation == "call" and tool_name:
                        response = await session.call_tool(
                            tool_name,
                            arguments=arguments or {},
                        )
                        structured = getattr(response, "structuredContent", None)
                        if structured is not None:
                            return structured
                        return {
                            "content": [
                                {
                                    "type": getattr(item, "type", ""),
                                    "text": getattr(item, "text", ""),
                                }
                                for item in getattr(response, "content", [])
                            ]
                        }
                    raise MCPManagerError(f"Unsupported MCP operation: {operation}")

            if server.get("transport") == "stdio":
                command = server.get("command")
                args = server.get("args", [])
                if not isinstance(command, str) or not command:
                    raise MCPManagerError("stdio MCP server has no command.")
                if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
                    raise MCPManagerError("stdio MCP server arguments are invalid.")
                command, args = MCPManager._prepare_stdio_command(command, args)
                configured_env = server.get("env")
                if configured_env is not None and (
                    not isinstance(configured_env, dict)
                    or any(
                        not isinstance(key, str) or not isinstance(value, str)
                        for key, value in configured_env.items()
                    )
                ):
                    raise MCPManagerError("stdio MCP environment mapping is invalid.")
                child_env = dict(os.environ)
                if configured_env is not None:
                    child_env.update({
                        key: resolve_placeholders(value)
                        for key, value in configured_env.items()
                    })
                params = StdioServerParameters(
                    command=resolve_placeholders(command),
                    args=[resolve_placeholders(arg) for arg in args],
                    env=child_env,
                )
                async with stdio_client(params) as (read_stream, write_stream):
                    return await asyncio.wait_for(
                        use_session(read_stream, write_stream),
                        timeout=timeout,
                    )
            if server.get("transport") == "http":
                url = server.get("url")
                if not isinstance(url, str) or not url:
                    raise MCPManagerError("HTTP MCP server has no URL.")
                configured_headers = server.get("headers", {})
                if not isinstance(configured_headers, dict) or any(
                    not isinstance(key, str) or not isinstance(value, str)
                    for key, value in configured_headers.items()
                ):
                    raise MCPManagerError("HTTP MCP headers are invalid.")
                headers = {
                    key: resolve_placeholders(value)
                    for key, value in configured_headers.items()
                }
                async with httpx.AsyncClient(
                    headers=headers,
                    timeout=timeout,
                ) as http_client:
                    async with streamable_http_client(
                        url,
                        http_client=http_client,
                    ) as (read_stream, write_stream, _session_id):
                        return await asyncio.wait_for(
                            use_session(read_stream, write_stream),
                            timeout=timeout,
                        )
            raise MCPManagerError("Unsupported MCP transport.")

        return _run_coro_sync(asyncio.wait_for(run(), timeout=timeout))
