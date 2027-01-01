import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QLabel, QPushButton

from core.crypto_mcp import CryptoMCPBridge
from core.mcp_manager import (
    MCPManager,
    MCPManagerError,
    WEB_BUILDER_MCP_PRESETS,
)
from core import mcp_manager as mcp_manager_module
from ui import MCPManagerOverlay, MainWindow


@pytest.fixture
def qt_app():
    return QApplication.instance() or QApplication([])


def test_add_list_and_remove_server_persists_without_losing_legacy_entries(tmp_path):
    config_path = tmp_path / "mcp_servers.json"
    legacy = {
        "servers": {
            "legacy-crypto": {
                "enabled": True,
                "transport": "stdio",
                "command": "node",
                "args": ["legacy.js"],
                "allowed_tools": ["read_market"],
            }
        },
        "other_setting": "preserved",
    }
    config_path.write_text(json.dumps(legacy), encoding="utf-8")
    manager = MCPManager(config_path)

    created = manager.add_server(
        name="Local tools",
        transport="stdio",
        command="python",
        args=["server.py"],
    )
    listed = manager.list_servers()
    assert any(server["id"] == created["id"] for server in listed)
    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert saved["other_setting"] == "preserved"
    assert saved["servers"]["legacy-crypto"]["allowed_tools"] == ["read_market"]
    assert saved["servers"][created["id"]]["args"] == ["server.py"]

    manager.remove_server(created["id"])
    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert created["id"] not in saved["servers"]
    assert "legacy-crypto" in saved["servers"]


def test_http_server_validation_and_removal_by_legacy_id(tmp_path):
    path = tmp_path / "mcp_servers.json"
    path.write_text(
        json.dumps({"servers": {"old-id": {
            "name": "Old server", "transport": "http", "url": "https://example.test"
        }}}),
        encoding="utf-8",
    )
    manager = MCPManager(path)
    with pytest.raises(ValueError, match="http"):
        manager.add_server(name="Bad", transport="http", url="file:///tmp/server")
    assert manager.list_servers()[0]["id"] == "old-id"

    manager.remove_server("old-id")
    assert manager.list_servers() == []


def test_web_builder_presets_seed_once_and_preserve_existing_settings(tmp_path):
    path = tmp_path / "mcp_servers.json"
    custom_playwright = {
        "id": "playwright-mcp",
        "name": "Playwright MCP",
        "transport": "stdio",
        "command": "custom-npx",
        "args": ["custom-playwright"],
        "enabled": False,
    }
    path.write_text(
        json.dumps({"servers": {"playwright-mcp": custom_playwright}}),
        encoding="utf-8",
    )
    manager = MCPManager(path)

    added = manager.seed_web_builder_mcp_presets()
    expected_ids = {preset["id"] for preset in WEB_BUILDER_MCP_PRESETS}
    listed = manager.list_servers()
    assert {server["id"] for server in listed} == expected_ids
    assert set(added) == expected_ids
    expected_cdp_arg = "--cdp-endpoint=http://127.0.0.1:9222"
    assert next(
        server for server in listed if server["id"] == "playwright-mcp"
    ) == {
        **custom_playwright,
        "args": ["custom-playwright", expected_cdp_arg],
    }
    assert manager.seed_web_builder_mcp_presets() == []

    by_id = {server["id"]: server for server in listed}
    assert by_id["github-mcp"]["enabled"] is False
    assert by_id["supabase-mcp"]["enabled"] is False
    assert by_id["vercel-mcp"]["enabled"] is False
    assert by_id["cloudflare-mcp"]["enabled"] is False
    assert expected_cdp_arg in next(
        preset["args"]
        for preset in WEB_BUILDER_MCP_PRESETS
        if preset["id"] == "playwright-mcp"
    )
    assert by_id["github-mcp"]["headers"]["Authorization"] == (
        "Bearer ${GITHUB_PERSONAL_ACCESS_TOKEN}"
    )
    assert all(
        "token" not in json.dumps(server).casefold()
        or "${" in json.dumps(server)
        for server in listed
    )


def test_seed_presets_creates_config_when_missing(tmp_path):
    path = tmp_path / "new-config" / "mcp_servers.json"
    manager = MCPManager(path)
    added = manager.seed_web_builder_mcp_presets()

    assert path.is_file()
    assert set(added) == {preset["id"] for preset in WEB_BUILDER_MCP_PRESETS}
    assert len(manager.list_servers()) == 7


def test_checked_in_mcp_config_contains_all_web_builder_presets():
    config_path = Path(__file__).resolve().parents[1] / "config" / "mcp_servers.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    servers = config["servers"]
    expected_ids = {preset["id"] for preset in WEB_BUILDER_MCP_PRESETS}
    assert expected_ids <= set(servers)
    assert servers["context7"]["url"] == "https://mcp.context7.com/mcp"
    assert servers["playwright-mcp"]["transport"] == "stdio"
    assert (
        "--cdp-endpoint=http://127.0.0.1:9222"
        in servers["playwright-mcp"]["args"]
    )
    assert servers["chrome-devtools-mcp"]["transport"] == "stdio"
    for server_id in ("github-mcp", "supabase-mcp", "vercel-mcp", "cloudflare-mcp"):
        assert servers[server_id]["enabled"] is False
        assert "${" in json.dumps(servers[server_id])


def test_enabling_preset_without_token_reports_missing_env_without_connecting(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("GITHUB_PERSONAL_ACCESS_TOKEN", raising=False)
    calls = []

    def sdk_runner(*args, **kwargs):
        calls.append((args, kwargs))
        return []

    manager = MCPManager(tmp_path / "mcp_servers.json", sdk_runner=sdk_runner)
    manager.seed_web_builder_mcp_presets()
    manager.set_server_enabled("github-mcp", True)

    assert manager.get_tool_declarations() == []
    assert all(call[0][0]["id"] != "github-mcp" for call in calls)
    assert "GITHUB_PERSONAL_ACCESS_TOKEN" in manager.diagnostics()["github-mcp"]


def test_removing_legacy_server_refreshes_crypto_tool_allowlist(tmp_path):
    path = tmp_path / "mcp_servers.json"
    path.write_text(json.dumps({"servers": {
        "trading-signals-mcp": {
            "enabled": True,
            "transport": "stdio",
            "command": "node",
            "args": ["server.js"],
            "allowed_tools": ["fetchLongTermSignals"],
        }
    }}), encoding="utf-8")
    bridge = CryptoMCPBridge(path)
    manager = MCPManager(path, on_change=bridge.reload_config)
    try:
        assert bridge.has_tool("crypto_long_term_signals")
        manager.remove_server("trading-signals-mcp")
        assert not bridge.has_tool("crypto_long_term_signals")
    finally:
        bridge.close()


def test_discovery_and_tool_calls_use_sdk_adapter_and_namespace_names(tmp_path):
    path = tmp_path / "mcp_servers.json"
    manager = MCPManager(path)
    server = manager.add_server(
        name="Helper Server", transport="http", url="https://example.test/mcp"
    )
    calls = []

    def sdk_runner(config, operation, **kwargs):
        calls.append((config["id"], operation, kwargs))
        if operation == "list":
            return [{
                "name": "lookup",
                "description": "Look up a record.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
            }]
        return {"content": [{"type": "text", "text": "record found"}]}

    manager._sdk_runner = sdk_runner
    declarations = manager.get_tool_declarations(reserved_names={"occupied_name"})
    assert len(declarations) == 1
    tool_name = declarations[0]["name"]
    assert tool_name.endswith("_lookup")
    assert declarations[0]["parameters"]["type"] == "OBJECT"
    assert declarations[0]["parameters"]["properties"]["query"]["type"] == "STRING"
    assert manager.has_tool(tool_name)

    assert manager.call_tool(tool_name, {"query": "abc"}) == "record found"
    assert calls[-1][0] == server["id"]
    assert calls[-1][1] == "call"
    assert calls[-1][2]["tool_name"] == "lookup"


def test_official_sdk_stdio_discovery_and_call(tmp_path):
    server_program = """
from mcp.server.fastmcp import FastMCP
server = FastMCP("test-server")
def echo(message: str) -> str:
    return message
server.add_tool(echo, name="echo", description="Return a message.")
server.run()
"""
    manager = MCPManager(tmp_path / "mcp_servers.json", timeout=5)
    manager.add_server(
        name="SDK stdio",
        transport="stdio",
        command=sys.executable,
        args=["-u", "-c", server_program],
    )
    declarations = manager.get_tool_declarations()
    assert len(declarations) == 1
    tool_name = declarations[0]["name"]
    assert tool_name.endswith("_echo")
    assert manager.call_tool(tool_name, {"message": "hello"}) == '{"result": "hello"}'


def test_official_sdk_stdio_discovery_and_call_inside_running_event_loop(tmp_path):
    server_program = """
from mcp.server.fastmcp import FastMCP
server = FastMCP("test-loop-server")
def echo(message: str) -> str:
    return message
server.add_tool(echo, name="echo", description="Return a message.")
server.run()
"""
    manager = MCPManager(tmp_path / "mcp_servers.json", timeout=5)
    manager.add_server(
        name="SDK loop",
        transport="stdio",
        command=sys.executable,
        args=["-u", "-c", server_program],
    )

    async def exercise_manager():
        declarations = manager.get_tool_declarations()
        assert len(declarations) == 1
        result = manager.call_tool(declarations[0]["name"], {"message": "inside-loop"})
        assert result == '{"result": "inside-loop"}'

    asyncio.run(exercise_manager())


def test_run_coro_sync_reraises_worker_exception_inside_active_loop():
    async def exercise():
        async def fail():
            raise ValueError("worker failure")

        with pytest.raises(ValueError, match="worker failure"):
            mcp_manager_module._run_coro_sync(fail())

    asyncio.run(exercise())


def test_windows_npx_is_invoked_with_node_and_npx_cli(tmp_path, monkeypatch):
    npx_path = tmp_path / "nodejs" / "npx.CMD"
    node_path = tmp_path / "nodejs" / "node.EXE"
    cli_path = tmp_path / "nodejs" / "node_modules" / "npm" / "bin" / "npx-cli.js"
    cli_path.parent.mkdir(parents=True)
    npx_path.touch()
    node_path.touch()
    cli_path.touch()
    monkeypatch.setattr(
        mcp_manager_module.shutil,
        "which",
        lambda command: str(npx_path) if command == "npx" else str(node_path),
    )

    command, args = MCPManager._prepare_stdio_command(
        "npx", ["-y", "@playwright/mcp@latest"], windows=True
    )
    assert command == str(node_path)
    assert args == [str(cli_path), "-y", "@playwright/mcp@latest"]


def test_official_sdk_streamable_http_discovery_and_call(tmp_path, monkeypatch):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server_program = """
import sys
from mcp.server.fastmcp import FastMCP
from starlette.responses import Response
import uvicorn
server = FastMCP("test-http-server", host="127.0.0.1", port=int(sys.argv[1]))
def echo(message: str) -> str:
    return message
server.add_tool(echo, name="echo", description="Return a message.")
app = server.streamable_http_app()
async def authenticated_app(scope, receive, send):
    headers = dict(scope.get("headers", []))
    if scope["type"] == "http" and headers.get(b"authorization") != b"Bearer test-token":
        await Response("Unauthorized", status_code=401)(scope, receive, send)
        return
    await app(scope, receive, send)
uvicorn.run(authenticated_app, host="127.0.0.1", port=int(sys.argv[1]), log_level="error")
"""
    process = subprocess.Popen(
        [sys.executable, "-u", "-c", server_program, str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if process.poll() is not None:
                pytest.fail(f"Test MCP HTTP server exited with {process.returncode}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            pytest.fail("Test MCP HTTP server did not start")

        manager = MCPManager(tmp_path / "mcp_servers.json", timeout=5)
        monkeypatch.setenv("JARVIS_TEST_MCP_TOKEN", "test-token")
        manager.add_server(
            name="SDK HTTP",
            transport="http",
            url=f"http://127.0.0.1:{port}/mcp",
            headers={"Authorization": "Bearer ${JARVIS_TEST_MCP_TOKEN}"},
        )
        persisted = manager.config_path.read_text(encoding="utf-8")
        assert "test-token" not in persisted
        assert "${JARVIS_TEST_MCP_TOKEN}" in persisted
        declarations = manager.get_tool_declarations()
        assert len(declarations) == 1
        assert manager.call_tool(
            declarations[0]["name"], {"message": "hello"}
        ) == '{"result": "hello"}'
    finally:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


def test_unreachable_server_is_reported_without_breaking_other_servers(tmp_path):
    manager = MCPManager(tmp_path / "mcp_servers.json")
    manager.add_server(name="Offline", transport="http", url="https://offline.test")

    def unavailable(*_args, **_kwargs):
        raise TimeoutError("server did not respond")

    manager._sdk_runner = unavailable
    assert manager.get_tool_declarations() == []
    assert "server did not respond" in next(iter(manager.diagnostics().values()))
    with pytest.raises(MCPManagerError, match="has not been discovered"):
        manager.call_tool("mcp_offline_tool", {})


def test_mcp_overlay_add_and_remove_buttons_persist_changes(qt_app, tmp_path):
    manager = MCPManager(tmp_path / "mcp_servers.json")
    overlay = MCPManagerOverlay(manager)
    assert overlay.findChild(type(overlay._status), "MCPEmptyState") is not None

    overlay._name_input.setText("UI test server")
    overlay._command_input.setText("python")
    overlay._args_input.setText('["server.py"]')
    overlay.findChild(QPushButton, "MCPAddServerButton").click()
    server = manager.list_servers()[0]
    remove_button = overlay.findChild(
        QPushButton, f"MCPRemove_{server['id']}"
    )
    assert remove_button is not None
    remove_button.click()
    assert manager.list_servers() == []
    assert json.loads(manager.config_path.read_text(encoding="utf-8"))["servers"] == {}
    overlay.close()


def test_seeded_presets_are_visible_toggleable_and_removable_in_mcp_overlay(
    qt_app, tmp_path
):
    manager = MCPManager(tmp_path / "mcp_servers.json")
    manager.seed_web_builder_mcp_presets()
    overlay = MCPManagerOverlay(manager)
    preset_ids = {preset["id"] for preset in WEB_BUILDER_MCP_PRESETS}

    for server_id in preset_ids:
        assert overlay.findChild(QPushButton, f"MCPToggle_{server_id}") is not None
        assert overlay.findChild(QPushButton, f"MCPRemove_{server_id}") is not None

    github_toggle = overlay.findChild(QPushButton, "MCPToggle_github-mcp")
    assert github_toggle.text() == "OFF"
    github_toggle.click()
    saved = json.loads(manager.config_path.read_text(encoding="utf-8"))
    assert saved["servers"]["github-mcp"]["enabled"] is True

    remove_context7 = overlay.findChild(QPushButton, "MCPRemove_context7")
    remove_context7.click()
    assert "context7" not in json.loads(
        manager.config_path.read_text(encoding="utf-8")
    )["servers"]
    overlay.close()


def test_refresh_connection_status_updates_overlay_on_success_and_failure(
    qt_app, tmp_path
):
    manager = MCPManager(tmp_path / "mcp_servers.json")
    server = manager.add_server(
        name="Status test", transport="http", url="https://example.test/mcp"
    )
    manager._sdk_runner = lambda *_args, **_kwargs: [{"name": "lookup"}]
    overlay = MCPManagerOverlay(manager)

    outcome = manager.refresh_server(server["id"])
    assert outcome == {
        "server_id": server["id"],
        "status": "connected",
        "tool_count": 1,
    }
    overlay._refresh_servers()
    qt_app.processEvents()
    status_labels = overlay.findChildren(QLabel, f"MCPStatus_{server['id']}")
    assert status_labels[-1].text() == "CONNECTED"

    def fail(*_args, **_kwargs):
        raise OSError("spawn failed")

    manager._sdk_runner = fail
    with pytest.raises(MCPManagerError, match="spawn failed"):
        manager.refresh_server(server["id"])
    overlay._on_refresh_completed(server["id"], False, "OSError: spawn failed")
    qt_app.processEvents()
    status_labels = overlay.findChildren(QLabel, f"MCPStatus_{server['id']}")
    assert status_labels[-1].text() == "ERROR"
    assert "spawn failed" in overlay._status.text()
    overlay.close()


def test_hud_mcp_button_opens_manager_dialog(qt_app, tmp_path, monkeypatch):
    monkeypatch.setattr(MainWindow, "_warm_wake_state", lambda self: None)
    manager = MCPManager(tmp_path / "mcp_servers.json")
    window = MainWindow("face.png")
    window.mcp_manager = manager
    window.show()
    qt_app.processEvents()
    button = window.findChild(QPushButton, "MCPManagerButton")
    assert button is not None
    button.click()
    assert isinstance(window._mcp_manager_overlay, MCPManagerOverlay)
    assert window._mcp_manager_overlay.isVisible()
    window.close()
