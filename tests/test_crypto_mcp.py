import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.crypto_mcp import CryptoMCPBridge, MCPProtocolError, MCPStdioClient

_FAKE_MCP_SERVER = r"""
import json
import sys

tools = [
    "fetchHourCandleHistory",
    "fetchLongTermSignals",
    "get_indicators",
    "get_Multitimeframe",
]

for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    if method == "initialize":
        result = {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fake-market-data", "version": "1"},
        }
    elif method == "tools/list":
        result = {"tools": [{"name": name} for name in tools]}
    elif method == "tools/call":
        name = request["params"]["name"]
        arguments = request["params"]["arguments"]
        if name == "fetchHourCandleHistory":
            value = {"symbol": arguments["symbol"], "candles": [
                {"open": "68000", "high": "68200", "low": "67900",
                 "close": "68100", "volume": "12.5"}
            ]}
        elif name == "get_indicators":
            value = {"results": [
                {"ticker": ticker, "technical": {"rsi": {"rsi14": 54.2},
                 "macd": {"value": 112.4}}}
                for ticker in arguments["tickers"]
            ]}
        else:
            value = {"tool": name, "arguments": arguments}
        result = {"content": [{"type": "text", "text": json.dumps(value)}]}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                      "result": result}), flush=True)
"""


def _write_config(path: Path, command: list[str]) -> Path:
    config = {
        "servers": {
            "trading-signals-mcp": {
                "enabled": True,
                "transport": "stdio",
                "command": command[0],
                "args": command[1:],
                "allowed_tools": [
                    "fetchHourCandleHistory",
                    "fetchLongTermSignals",
                ],
            },
            "mcp-technical-analysis": {
                "enabled": True,
                "transport": "stdio",
                "command": command[0],
                "args": command[1:],
                "allowed_tools": ["get_indicators", "get_Multitimeframe"],
            },
        }
    }
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def test_configured_servers_dispatch_candles_and_indicator_calls(tmp_path):
    config_path = _write_config(
        tmp_path / "mcp_servers.json",
        [sys.executable, "-u", "-c", _FAKE_MCP_SERVER],
    )
    bridge = CryptoMCPBridge(config_path)
    try:
        declarations = bridge.get_tool_declarations()
        names = {declaration["name"] for declaration in declarations}
        assert {
            "get_crypto_candles",
            "get_crypto_indicators",
            "crypto_hourly_candles",
            "crypto_indicators",
        } <= names

        signals = json.loads(bridge.call(
            "crypto_long_term_signals",
            {"symbol": "BTCUSDT"},
        ))
        indicators = json.loads(bridge.call(
            "crypto_multi_timeframe",
            {"tickers": ["BTC"]},
        ))

        assert signals["tool"] == "fetchLongTermSignals"
        assert signals["arguments"]["symbol"] == "BTCUSDT"
        assert indicators["tool"] == "get_Multitimeframe"
        assert indicators["arguments"]["tickers"] == ["BTC"]
    finally:
        bridge.close()


def test_declared_tools_exclude_trading_wallet_and_transfer_actions(tmp_path):
    bridge = CryptoMCPBridge(_write_config(
        tmp_path / "mcp_servers.json",
        [sys.executable, "-u", "-c", _FAKE_MCP_SERVER],
    ))
    try:
        exposed_names = {
            declaration["name"] for declaration in bridge.get_tool_declarations()
        }
        assert all(
            word not in name
            for name in exposed_names
            for word in ("trade", "wallet", "transfer", "bridge")
        )
    finally:
        bridge.close()


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("crypto_hourly_candles", {"symbol": "../BTC"}),
        ("crypto_indicators", {"tickers": ["BTC", "bad ticker"]}),
        ("crypto_indicators", {"tickers": ["BTC"] * 11}),
    ],
)
def test_market_tool_arguments_are_validated_before_server_start(
    tmp_path, name, arguments,
):
    bridge = CryptoMCPBridge(_write_config(
        tmp_path / "mcp_servers.json",
        [sys.executable, "-u", "-c", _FAKE_MCP_SERVER],
    ))
    try:
        with pytest.raises(ValueError):
            bridge.call(name, arguments)
        assert not bridge._clients
    finally:
        bridge.close()


def test_disabled_server_does_not_expose_its_tool_declarations(tmp_path):
    config_path = _write_config(
        tmp_path / "mcp_servers.json",
        [sys.executable, "-u", "-c", _FAKE_MCP_SERVER],
    )
    data = json.loads(config_path.read_text(encoding="utf-8"))
    data["servers"]["mcp-technical-analysis"]["enabled"] = False
    config_path.write_text(json.dumps(data), encoding="utf-8")

    bridge = CryptoMCPBridge(config_path)
    try:
        assert "crypto_multi_timeframe" not in bridge.names()
        assert "crypto_indicators" in bridge.names()
    finally:
        bridge.close()


def test_project_mcp_config_registers_both_requested_servers():
    project_root = Path(__file__).resolve().parents[1]
    config = json.loads(
        (project_root / "config" / "mcp_servers.json").read_text(
            encoding="utf-8"
        )
    )["servers"]

    assert config["trading-signals-mcp"]["command"] == "cmd"
    assert config["trading-signals-mcp"]["args"] == [
        "/c", "npx", "-y", "trading-signals-mcp",
    ]
    assert "mcp-technical-analysis" not in config
    assert all(
        "mcp-technical-analysis" not in str(value)
        for value in config.values()
    )
    assert not any(
        any(blocked in tool.casefold() for blocked in (
            "trade", "account", "wallet", "transfer", "memory", "bridge",
        ))
        for server in config.values()
        for tool in server.get("allowed_tools", [])
    )


def test_client_ignores_startup_stdout_noise_without_corrupting_protocol(tmp_path):
    noisy_server = "print('starting crypto server', flush=True)\n" + _FAKE_MCP_SERVER
    config_path = _write_config(
        tmp_path / "mcp_servers.json",
        [sys.executable, "-u", "-c", noisy_server],
    )
    bridge = CryptoMCPBridge(config_path)
    try:
        result = json.loads(bridge.call(
            "crypto_long_term_signals",
            {"symbol": "BTCUSDT"},
        ))
        assert result["tool"] == "fetchLongTermSignals"
    finally:
        bridge.close()


def test_client_restarts_exited_server_after_failed_health_probe(tmp_path):
    config_path = _write_config(
        tmp_path / "mcp_servers.json",
        [sys.executable, "-u", "-c", _FAKE_MCP_SERVER],
    )
    bridge = CryptoMCPBridge(config_path)
    try:
        original_pid = bridge._client("trading-signals-mcp")._process.pid
        bridge._client("trading-signals-mcp")._process.terminate()
        bridge._client("trading-signals-mcp")._process.wait(timeout=3)

        result = json.loads(bridge.call(
            "crypto_long_term_signals",
            {"symbol": "BTCUSDT"},
        ))
        assert result["tool"] == "fetchLongTermSignals"
        assert bridge._client("trading-signals-mcp")._process.pid != original_pid
    finally:
        bridge.close()


@pytest.mark.parametrize("cwd_kind", ["missing", "file"])
def test_mcp_client_omits_invalid_working_directory(tmp_path, cwd_kind):
    invalid_cwd = tmp_path / "not-a-directory"
    if cwd_kind == "file":
        invalid_cwd.write_text("not a directory", encoding="utf-8")

    client = MCPStdioClient(
        [sys.executable, "-u", "-c", _FAKE_MCP_SERVER],
        cwd=str(invalid_cwd),
    )
    try:
        assert client._cwd is None
        result = json.loads(client.call_tool(
            "fetchHourCandleHistory",
            {"symbol": "BTCUSDT"},
        ))
        assert result["candles"][0]["close"] == "68100"
    finally:
        client.close()


def test_verbose_client_logs_raw_json_rpc_frames_and_child_stderr(caplog):
    noisy_error_server = r"""
import json
import sys
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {},
                  "serverInfo": {"name": "diagnostic", "version": "1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [{"name": "get_indicators"}]}
    elif method == "tools/call":
        print("diagnostic traceback: simulated Node failure", file=sys.stderr, flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                          "error": {"code": -32000, "message": "connection closed"}}),
              flush=True)
        sys.exit(7)
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}),
          flush=True)
"""
    client = MCPStdioClient(
        [sys.executable, "-u", "-c", noisy_error_server],
        verbose=True,
    )
    try:
        with pytest.raises(MCPProtocolError, match="-32000"):
            client.call_tool("get_indicators", {"tickers": ["BTC"]})
        client._process.wait(timeout=3)
        diagnostics = client.diagnostics()
        assert diagnostics["exit_code"] == 7
        assert any(
            "diagnostic traceback: simulated Node failure" in line
            for line in diagnostics["stderr_tail"]
        )
        log_text = caplog.text
        assert '"method": "initialize"' in log_text
        assert '"method": "tools/call"' in log_text
        assert '"code": -32000' in log_text
        assert "diagnostic traceback: simulated Node failure" in log_text
    finally:
        client.close()


def test_jarvis_live_dispatches_registered_mcp_tools_without_blocking_event_loop(
    tmp_path,
    monkeypatch,
):
    import asyncio
    import math

    import core.market_data_client as market_data_client
    import main

    class FakeMarketDataClient:
        def fetch_ohlcv(self, symbol, *, timeframe, limit):
            rows = []
            price = 100.0
            for index in range(120):
                price += 0.2 + math.sin(index / 4) * 0.1
                rows.append([
                    1_700_000_000_000 + index * 60_000,
                    price - 0.1, price + 0.5, price - 0.5, price, 10.0,
                ])
            return rows

        def close(self):
            pass

    monkeypatch.setattr(market_data_client, "MarketDataClient", FakeMarketDataClient)
    bridge = CryptoMCPBridge(_write_config(
        tmp_path / "mcp_servers.json",
        [sys.executable, "-u", "-c", _FAKE_MCP_SERVER],
    ))
    live = object.__new__(main.JarvisLive)
    live._crypto_mcp = bridge
    live.ui = SimpleNamespace(set_state=lambda _state: None, muted=True)
    live._action_registry = SimpleNamespace(scheduling=lambda _name: None)
    live._plugin_registry = SimpleNamespace(scheduling=lambda _name: None)
    function_call = SimpleNamespace(
        id="test-call",
        name="crypto_hourly_candles",
        args={"symbol": "BTCUSDT"},
    )
    try:
        response = asyncio.run(live._execute_tool(function_call))
        payload = json.loads(response.response["result"])
        assert payload["symbol"] == "BTC/USDT"
        assert payload["candles"][0][4] > 100
    finally:
        bridge.close()


def test_crypto_pair_request_dispatches_raw_candles_through_agent_tool_call(
    tmp_path,
    monkeypatch,
):
    import asyncio

    import core.market_data_client as market_data_client
    import main

    class FakeMarketDataClient:
        def fetch_ohlcv(self, symbol, *, timeframe, limit):
            return [[i, 1, 2, 0.5, 1.5, 10] for i in range(60)]

        def close(self):
            pass

    monkeypatch.setattr(market_data_client, "MarketDataClient", FakeMarketDataClient)
    bridge = CryptoMCPBridge(_write_config(
        tmp_path / "mcp_servers.json",
        [sys.executable, "-u", "-c", _FAKE_MCP_SERVER],
    ))
    live = object.__new__(main.JarvisLive)
    live._crypto_mcp = bridge
    live.ui = SimpleNamespace(set_state=lambda _state: None, muted=True)
    live._action_registry = SimpleNamespace(scheduling=lambda _name: None)
    live._plugin_registry = SimpleNamespace(scheduling=lambda _name: None)
    call = SimpleNamespace(
        id="crypto-pair-analysis",
        name="get_crypto_candles",
        args={"symbol": "BTCUSDT"},
    )
    try:
        response = asyncio.run(live._execute_tool(call))
        payload = json.loads(response.response["result"])
        assert payload["symbol"] == "BTC/USDT"
        assert payload["timeframe"] == "1h"
        assert payload["candles"][-1] == [59, 1, 2, 0.5, 1.5, 10]
    finally:
        bridge.close()


def test_crypto_indicators_use_native_engine_without_spawning_mcp(
    tmp_path,
    monkeypatch,
):
    import math

    import core.market_data_client as market_data_client

    class FakeMarketDataClient:
        def __init__(self):
            self.calls = []
            self.closed = False

        def fetch_ohlcv(self, symbol, *, timeframe, limit):
            self.calls.append((symbol, timeframe, limit))
            rows = []
            price = 100.0
            for index in range(120):
                price += 0.25 + math.sin(index / 4) * 0.1
                rows.append([
                    1_700_000_000_000 + index * 60_000,
                    price - 0.1, price + 0.5, price - 0.5, price, 10.0,
                ])
            return rows

        def close(self):
            self.closed = True

    fake_client = FakeMarketDataClient()
    monkeypatch.setattr(
        market_data_client,
        "MarketDataClient",
        lambda: fake_client,
    )
    bridge = CryptoMCPBridge(_write_config(
        tmp_path / "mcp_servers.json",
        [sys.executable, "-u", "-c", _FAKE_MCP_SERVER],
    ))
    try:
        report = json.loads(bridge.call(
            "get_crypto_indicators",
            {"tickers": ["BTCUSDT"]},
        ))

        assert bridge._clients == {}
        assert fake_client.closed
        assert fake_client.calls == [
            ("BTC/USDT", "15m", 200),
            ("BTC/USDT", "1h", 200),
        ]
        indicators = report["indicators"]["BTC/USDT"]["timeframes"]
        for timeframe in ("15m", "1h"):
            assert indicators[timeframe]["rsi_14"] is not None
            assert indicators[timeframe]["macd_histogram"] is not None
            assert indicators[timeframe]["atr_14"] > 0
            assert indicators[timeframe]["ema_20"] > indicators[timeframe]["ema_50"]
            assert indicators[timeframe]["bollinger_upper"] > indicators[timeframe]["bollinger_lower"]
    finally:
        bridge.close()


def test_agent_dispatch_returns_native_indicator_report_without_mcp_process(
    tmp_path,
    monkeypatch,
):
    import asyncio
    import math

    import core.market_data_client as market_data_client
    import main

    class FakeMarketDataClient:
        def fetch_ohlcv(self, symbol, *, timeframe, limit):
            rows = []
            price = 100.0
            for index in range(120):
                price += 0.25 + math.sin(index / 4) * 0.1
                rows.append([
                    1_700_000_000_000 + index * 60_000,
                    price - 0.1, price + 0.5, price - 0.5, price, 10.0,
                ])
            return rows

        def close(self):
            pass

    monkeypatch.setattr(market_data_client, "MarketDataClient", FakeMarketDataClient)
    bridge = CryptoMCPBridge(_write_config(
        tmp_path / "mcp_servers.json",
        [sys.executable, "-u", "-c", _FAKE_MCP_SERVER],
    ))
    live = object.__new__(main.JarvisLive)
    live._crypto_mcp = bridge
    live.ui = SimpleNamespace(set_state=lambda _state: None, muted=True)
    live._action_registry = SimpleNamespace(scheduling=lambda _name: None)
    live._plugin_registry = SimpleNamespace(scheduling=lambda _name: None)
    call = SimpleNamespace(
        id="native-indicators",
        name="get_crypto_indicators",
        args={"tickers": ["BTCUSDT"]},
    )
    try:
        response = asyncio.run(live._execute_tool(call))
        payload = json.loads(response.response["result"])
        frame = payload["indicators"]["BTC/USDT"]["timeframes"]
        assert bridge._clients == {}
        assert frame["15m"]["rsi_14"] is not None
        assert frame["1h"]["macd"] is not None
        assert frame["1h"]["bollinger_upper"] > frame["1h"]["bollinger_lower"]
    finally:
        bridge.close()


def test_scalp_setup_tool_dispatch_suppresses_below_threshold_levels(
    tmp_path,
    monkeypatch,
):
    import asyncio
    import math

    import core.market_data_client as market_data_client
    import main

    class FakeMarketDataClient:
        def fetch_ohlcv(self, symbol, *, timeframe, limit):
            rows = []
            price = 100.0
            for index in range(120):
                price += 0.3 + math.sin(index / 4) * 0.1
                rows.append([
                    1_700_000_000_000 + index * 60_000,
                    price - 0.1, price + 0.5, price - 0.5, price, 10.0,
                ])
            return rows

        def close(self):
            pass

    monkeypatch.setattr(market_data_client, "MarketDataClient", FakeMarketDataClient)
    bridge = CryptoMCPBridge(_write_config(
        tmp_path / "mcp_servers.json",
        [sys.executable, "-u", "-c", _FAKE_MCP_SERVER],
    ))
    live = object.__new__(main.JarvisLive)
    live._crypto_mcp = bridge
    live.ui = SimpleNamespace(set_state=lambda _state: None, muted=True)
    live._action_registry = SimpleNamespace(scheduling=lambda _name: None)
    live._plugin_registry = SimpleNamespace(scheduling=lambda _name: None)
    call = SimpleNamespace(
        id="scalp-setup",
        name="get_crypto_scalp_setup",
        args={"symbol": "BTCUSD", "profit_target_usd": 15},
    )
    try:
        response = asyncio.run(live._execute_tool(call))
        payload = json.loads(response.response["result"])
        card = payload["trade_evaluation_card"]
        assert payload["status"] == "no_trade"
        assert card["symbol"] == "BTC/USDT"
        assert card["confluence_score"] < 70
        assert card["risk_parameters"] is None
        assert payload["trade_advisory_card"] is None
    finally:
        bridge.close()


def test_crypto_prompt_requires_programmatic_tools_before_unavailability_claims():
    project_root = Path(__file__).resolve().parents[1]
    prompt = (project_root / "core" / "prompt.txt").read_text(encoding="utf-8")

    assert "get_crypto_candles" in prompt
    assert "get_crypto_indicators" in prompt
    assert "Do not claim market data is unavailable" in prompt
    assert "do not depend on an external" in prompt
    assert "get_crypto_scalp_setup" in prompt
    assert "get_crypto_intraday_analysis" in prompt
    assert "get_smc_analysis" in prompt
    assert "1h and 4h" in prompt
    assert 'generic "I cannot give financial advice" refusal' in prompt


